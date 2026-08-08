"""tools/provision.py, against the simulator and against its own refusals.

The three properties this suite exists to hold down are the three the flow was
designed around, and each one has a test that fails if the design is undone:

* the run fits in :data:`~provision.BUDGET_S` (and fits *twice over* for the
  second device at a site, which is where the WiFi-entry saving shows up);
* the room assignment genuinely overlaps the device's join, rather than being
  claimed to;
* nothing in the flow waits on the cloud -- a cloud that refuses every item
  leaves an adopted, roomed, working device behind.

Plus the token semantics, because "the same code scanned twice" is a question
with three different right answers and a tool that picks one is wrong twice.
"""

from __future__ import annotations

import json

import pytest

from provision import (
    BUDGET_S,
    RESUME_WINDOW_S,
    BadSignature,
    CloudOutbox,
    DeviceMismatch,
    JoinTimeout,
    MalformedQR,
    ProvisioningError,
    ProvisioningToken,
    SimTimings,
    SimulatedSite,
    SiteProfile,
    TokenAlreadyUsed,
    TokenExpired,
    TokenLedger,
    main,
    provision_device,
)

KEY = b"test-fleet-key"
NOW = 1_770_000_000.0  # a fixed instant; nothing here reads the host clock


def make_token(
    *, device_type: str = "presence", serial: str = "VYZ-PR-2026-000101", days: float = 90
) -> ProvisioningToken:
    return ProvisioningToken.mint(
        KEY, device_type=device_type, serial=serial, lifetime_s=days * 86400.0, now=NOW
    )


def make_site(tmp_path, *, with_wifi: bool = True) -> SiteProfile:
    site = SiteProfile(path=tmp_path / "site.json", site_id="site-1")
    site.api_key = "sim-noise-key"
    if with_wifi:
        site.wifi_ssid, site.wifi_password = "HomeWiFi", "hunter2hunter2"
    return site


# ------------------------------------------------------------------ the label


def test_token_round_trips_through_the_payload():
    token = make_token()
    parsed = ProvisioningToken.parse(token.payload())
    assert parsed == token
    parsed.verify(KEY, now=NOW)


def test_a_tampered_serial_does_not_verify():
    """The serial is inside the signature, so a photographed code cannot be
    replayed against the board next to it."""
    token = make_token()
    forged = ProvisioningToken(
        device_type=token.device_type,
        serial="VYZ-PR-2026-000999",
        not_after=token.not_after,
        nonce=token.nonce,
        signature=token.signature,
    )
    with pytest.raises(BadSignature):
        forged.verify(KEY, now=NOW)


def test_a_tampered_expiry_does_not_verify():
    token = make_token()
    stretched = ProvisioningToken(
        device_type=token.device_type,
        serial=token.serial,
        not_after=token.not_after + 10 * 365 * 86400,
        nonce=token.nonce,
        signature=token.signature,
    )
    with pytest.raises(BadSignature):
        stretched.verify(KEY, now=NOW)


def test_the_wrong_fleet_key_does_not_verify():
    with pytest.raises(BadSignature):
        make_token().verify(b"some-other-key", now=NOW)


def test_an_expired_label_is_refused_however_valid_its_signature():
    token = make_token(days=30)
    token.verify(KEY, now=NOW)  # inside the window
    with pytest.raises(TokenExpired):
        token.verify(KEY, now=NOW + 31 * 86400)


def test_garbage_is_not_a_label():
    for text in ("", "hello", "VYZ1:presence:S:1:2", "VYZ9:presence:S:1:n:s"):
        with pytest.raises(MalformedQR):
            ProvisioningToken.parse(text)


def test_a_label_for_an_unknown_device_type_is_refused():
    with pytest.raises(MalformedQR):
        ProvisioningToken.parse("VYZ1:toaster:VYZ-1:9999999999:nonce:sig")
    with pytest.raises(ProvisioningError):
        ProvisioningToken.mint(KEY, device_type="toaster", serial="X", lifetime_s=100)


def test_a_label_cannot_be_minted_with_an_unbounded_window():
    with pytest.raises(ProvisioningError):
        ProvisioningToken.mint(
            KEY, device_type="presence", serial="X", lifetime_s=10 * 365 * 86400
        )


# ----------------------------------------------------------------- the ledger


def test_the_same_code_twice_in_one_run_resumes(tmp_path):
    ledger = TokenLedger(tmp_path / "ledger.json")
    token = make_token()
    assert ledger.claim(token, now=NOW).kind == "fresh"
    second = ledger.claim(token, now=NOW + 60)
    assert second.kind == "resumed"
    assert second.attempts == 2


def test_the_same_code_after_an_abandoned_run_reclaims(tmp_path):
    ledger = TokenLedger(tmp_path / "ledger.json")
    token = make_token()
    ledger.claim(token, now=NOW)
    outcome = ledger.claim(token, now=NOW + RESUME_WINDOW_S + 1)
    assert outcome.kind == "reclaimed"


def test_the_same_code_after_adoption_is_refused(tmp_path):
    """A photographed QR code is not a permanent key to somebody's house."""
    ledger = TokenLedger(tmp_path / "ledger.json")
    token = make_token()
    ledger.claim(token, now=NOW)
    ledger.burn(token, device_id="presence.x", room="bed1", now=NOW + 90)
    with pytest.raises(TokenAlreadyUsed) as excinfo:
        ledger.claim(token, now=NOW + 3600)
    # The refusal has to say what happened, or the installer's next move is to
    # start pulling the device off the wall.
    assert "bed1" in str(excinfo.value)
    assert "factory-reset" in str(excinfo.value)


def test_the_ledger_survives_a_restart(tmp_path):
    path = tmp_path / "ledger.json"
    token = make_token()
    TokenLedger(path).burn(token, device_id="d", room="bed1", now=NOW)
    assert TokenLedger(path).entry(token)["state"] == "burned"


def test_a_corrupt_ledger_stops_the_run(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text("{not json")
    with pytest.raises(ProvisioningError):
        TokenLedger(path)


# --------------------------------------------------------- the flow, in a house


def run_once(tmp_path, *, site=None, token=None, room="bed1", timings=None, ask=None):
    token = token or make_token()
    site = site if site is not None else make_site(tmp_path)
    backend = SimulatedSite(token.device_type, timings=timings)
    try:
        return (
            provision_device(
                token,
                backend,
                site,
                TokenLedger(tmp_path / "ledger.json"),
                CloudOutbox(tmp_path / "outbox.jsonl"),
                key=KEY,
                room=room,
                ask_wifi=ask,
                now=NOW,
            ),
            backend,
        )
    finally:
        backend.close()


def test_a_device_is_provisioned_inside_the_budget(tmp_path):
    result, backend = run_once(tmp_path)
    assert result.within_budget, result.report()
    assert result.total_s <= BUDGET_S
    assert result.room == "bed1"
    assert result.claim == "fresh"
    # Adoption is a real native-API connection to a real simulated node.
    assert result.entities > 0
    assert backend.device.wifi_up and not backend.device.ap_fallback_active


def test_the_first_device_at_a_site_pays_for_the_passphrase_and_still_fits(tmp_path):
    site = make_site(tmp_path, with_wifi=False)
    asked = []

    def ask():
        asked.append(True)
        return "HomeWiFi", "hunter2hunter2"

    first, _ = run_once(tmp_path, site=site, ask=ask)
    assert asked, "the first device must ask for the passphrase"
    assert first.within_budget, first.report()

    # ... and the second device does not ask again, which is where a
    # seven-device house gets its afternoon back.
    site = SiteProfile.load(tmp_path / "site.json")
    assert site.has_wifi
    second, _ = run_once(
        tmp_path,
        site=site,
        token=make_token(serial="VYZ-PR-2026-000102"),
        room="bed2",
        ask=None,
    )
    assert second.total_s < first.total_s
    entry = [s for s in first.stages if s.name == "wifi"][0]
    assert second.total_s == pytest.approx(first.total_s - entry.seconds, abs=0.01)


def test_the_room_is_assigned_while_the_device_is_still_joining(tmp_path):
    """The overlap, measured. Undo it and this test says so."""
    result, _ = run_once(tmp_path)
    room = [s for s in result.stages if s.name == "room"][0]
    join = [s for s in result.stages if s.name == "join"][0]
    assert room.start >= join.start, "the room stage cannot start before the join does"
    assert room.start < join.end, "the room assignment is supposed to overlap the join"
    assert room.end <= join.end + 1e-6

    # And the saving is real: serialising them would cost the whole room stage.
    serial_total = result.total_s + room.seconds
    assert serial_total > result.total_s
    assert result.installer_s < result.total_s + room.seconds


def test_nothing_in_the_flow_waits_on_the_cloud(tmp_path):
    """A cloud that refuses everything still leaves a working device behind."""
    result, backend = run_once(tmp_path)
    outbox = CloudOutbox(tmp_path / "outbox.jsonl")
    assert result.cloud_queued == 1
    assert backend.adopted, "the hub adopted the device with no cloud involved"

    def always_fails(item):
        raise RuntimeError("no internet at this site, which is the normal case")

    sent, left = outbox.flush(always_fails)
    assert (sent, left) == (0, 1)
    # The queue is intact and the device is still adopted and roomed.
    assert json.loads((tmp_path / "site.json").read_text())["devices"]
    delivered = []
    sent, left = outbox.flush(delivered.append)
    assert (sent, left) == (1, 0)
    assert delivered[0]["kind"] == "device.provisioned"
    assert delivered[0]["payload"]["room"] == "bed1"


def test_a_label_on_the_wrong_enclosure_is_caught_at_adoption(tmp_path):
    """The board reports its own type; the label does not get the last word."""
    token = make_token(device_type="presence")
    backend = SimulatedSite("switch4")  # the box actually contains a switch module
    try:
        with pytest.raises(DeviceMismatch):
            provision_device(
                token,
                backend,
                make_site(tmp_path),
                TokenLedger(tmp_path / "ledger.json"),
                CloudOutbox(tmp_path / "outbox.jsonl"),
                key=KEY,
                room="bed1",
                now=NOW,
            )
    finally:
        backend.close()
    # Nothing was roomed and the label was not burned: the run can be retried
    # with the right board.
    assert not SiteProfile.load(tmp_path / "site.json").devices
    assert TokenLedger(tmp_path / "ledger.json").entry(token)["state"] == "claimed"


def test_a_device_that_never_joins_fails_loudly(tmp_path):
    timings = SimTimings(device_join=10_000.0)
    with pytest.raises(JoinTimeout) as excinfo:
        run_once(tmp_path, timings=timings)
    assert "RSSI" in str(excinfo.value)


def test_a_board_that_is_already_provisioned_is_refused(tmp_path):
    """No AP means somebody else's site already owns this device."""
    token = make_token()
    backend = SimulatedSite(token.device_type)
    backend.device.wifi_restore()  # out of AP fallback: already commissioned
    try:
        with pytest.raises(ProvisioningError) as excinfo:
            provision_device(
                token,
                backend,
                make_site(tmp_path),
                TokenLedger(tmp_path / "ledger.json"),
                CloudOutbox(tmp_path / "outbox.jsonl"),
                key=KEY,
                room="bed1",
                now=NOW,
            )
    finally:
        backend.close()
    assert "factory-reset" in str(excinfo.value).lower()


def test_every_device_type_in_the_reference_house_provisions(tmp_path):
    site = make_site(tmp_path)
    for index, device_type in enumerate(("switch4", "db_module", "presence", "utility")):
        token = make_token(device_type=device_type, serial=f"VYZ-XX-2026-{index:06d}")
        result, _ = run_once(tmp_path, site=site, token=token, room="living")
        assert result.within_budget, result.report()
        assert result.device_type == device_type


# -------------------------------------------------------------------- the CLI


def test_the_cli_provisions_then_refuses_the_same_label(tmp_path, capsys):
    state = ["--state-dir", str(tmp_path)]
    assert (
        main(
            [
                "mint",
                "--type",
                "presence",
                "--serial",
                "VYZ-PR-2026-000900",
                "--days",
                "30",
                "--simulator",
            ]
        )
        == 0
    )
    payload = capsys.readouterr().out.strip()
    assert payload.startswith("VYZ1:")

    argv = [
        "provision",
        "--qr",
        payload,
        "--room",
        "bed1",
        "--simulator",
        "--ssid",
        "HomeWiFi",
        "--psk",
        "hunter2hunter2",
        "--api-key",
        "sim-noise-key",
        *state,
    ]
    assert main(argv) == 0
    report = capsys.readouterr().out
    assert "of 120s budget" in report and "OK" in report

    assert main(argv) == 2
    assert "already used" in capsys.readouterr().err

    assert main(["ledger", *state]) == 0
    assert "burned" in capsys.readouterr().out

    assert main(["cloud-flush", "--simulator", *state]) == 0
    assert "delivered 1" in capsys.readouterr().out


def test_the_cli_refuses_a_live_run_rather_than_pretending(tmp_path, capsys):
    token = make_token()
    assert (
        main(["provision", "--qr", token.payload(), "--room", "bed1", "--key", KEY.decode(),
              "--state-dir", str(tmp_path)])
        == 2
    )
    assert "only --simulator is implemented" in capsys.readouterr().err
