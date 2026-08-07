"""The backup, and -- the part that matters -- the restore.

``test_backup_restores_to_a_replacement_hub`` is the test this file exists for,
and it is written as the day it happens rather than as a unit test: a hub dies,
somebody plugs a different box into the same house, and one command has to put
that house back. An untested backup is not a backup; it is a table that fills up.

The other tests here guard the ways a restore fails *quietly*, which is the only
way it ever fails:

* the config restores and the box cannot join the WiFi, because the PSK was
  redacted on the way in and nobody said so
  (``test_the_restore_says_which_secrets_must_be_re_entered``);
* the devices come back but the ones that were removed come back too, so the
  console shows nodes that are not on the wall
  (``test_a_restore_deactivates_devices_the_backup_does_not_mention``);
* a hub that never backed up at all looks identical to one whose config has not
  changed (``test_a_hub_that_has_never_backed_up_is_reported``);
* the credential the replacement needs ends up in a log aggregator
  (``test_the_restore_endpoint_never_returns_a_credential``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from cloud import db as db_module
from cloud.api import auth as auth_module
from cloud.api import backup as backup_module
from cloud.api import ingest as ingest_module
from cloud.api.auth import AuthSettings, configure_auth, issue_token
from cloud.api.backup import (
    REDACTION_MARKER,
    RestoreError,
    capture_backup,
    list_backups,
    main,
    prune_backups,
    redact,
    restore_hub_config,
    stale_backups,
)
from cloud.models import Role, RoleAssignment, ScopeType, User
from cloud.tests.conftest import SeededTenant, TwoTenants  # noqa: F401  (typing)

T0 = datetime(2026, 5, 1, 2, 30, tzinfo=timezone.utc)

BACKUP_TABLES: Tuple[str, ...] = ("hub_config_backups", "hub_restores")

#: A hub's config as its nightly job would render it: the house's own settings,
#: its device inventory, and -- the part this module refuses to keep -- the
#: credentials it needs to talk to its own network.
HOUSE_CONFIG: Dict[str, Any] = {
    "schema": 3,
    "site": {"timezone": "Asia/Kolkata", "name": "Nandanam"},
    "network": {
        "wifi": {"ssid": "Nandanam-2G", "password": "the-actual-psk"},
        "static_ip": "192.168.1.40",
    },
    "mqtt": {"host": "127.0.0.1", "username": "hub", "password": "mqtt-secret"},
    "assurance": {"heartbeat_interval_s": 600},
    "devices": [
        {"node_id": "utility-01", "kind": "utility", "name": "Utility Node"},
        {"node_id": "presence-01", "kind": "presence", "name": "Living Room Presence"},
        {"node_id": "db-01", "kind": "db_module", "name": "Distribution Board"},
    ],
    "automations": [
        {"id": "geyser-morning", "trigger": "06:15", "note": "kept verbatim"}
    ],
}


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def auth_settings() -> Iterator[AuthSettings]:
    previous = auth_module.current_auth_settings()
    settings = configure_auth(
        AuthSettings(secret=uuid.uuid4().bytes * 2, token_ttl_s=3600, pbkdf2_iterations=1000)
    )
    try:
        yield settings
    finally:
        configure_auth(previous)


@pytest.fixture()
def api(auth_settings: AuthSettings) -> FastAPI:
    application = FastAPI(title="veyviz-cloud-backup")
    application.include_router(auth_module.router)
    application.include_router(backup_module.router)
    return application


@pytest.fixture()
def client(api: FastAPI) -> Iterator[TestClient]:
    with TestClient(api) as test_client:
        yield test_client


@pytest.fixture()
def tenant_admin(auth_settings: AuthSettings) -> Callable[..., str]:
    """``tenant_admin(tenant)`` -> a real signed token for a real TenantAdmin."""

    def _token(tenant: "SeededTenant", *, role: Role = Role.TENANT_ADMIN) -> str:
        with db_module.platform_session() as session:
            user = User(
                tenant_id=tenant.tenant_id,
                email=f"{role.value}-{uuid.uuid4().hex[:6]}@{tenant.slug}.example",
                display_name=f"{tenant.name} {role.value}",
            )
            session.add(user)
            session.flush()
            session.add(
                RoleAssignment(
                    tenant_id=tenant.tenant_id,
                    user_id=user.id,
                    role=role,
                    scope_type=ScopeType.TENANT,
                )
            )
            session.flush()
            user_id = user.id
        return issue_token(
            tenant_id=tenant.tenant_id,
            user_id=user_id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    return _token


@pytest.fixture()
def enrol() -> Callable[..., str]:
    def _enrol(tenant: "SeededTenant", hub_id: uuid.UUID) -> str:
        with db_module.tenant_session(tenant.tenant_id) as session:
            return ingest_module.mint_hub_credential(session, hub_id, now=T0)

    return _enrol


@pytest.fixture()
def a_backed_up_house(tenants: "TwoTenants") -> Callable[..., Any]:
    """The state of the world the night before a hub dies.

    The hub's declared cadence is moved off the seeded default first, so that
    "the replacement got its cadence back" is an assertion about the restore
    rather than about both boxes happening to be on 300 seconds.
    """

    def _build(
        *, config: Optional[Dict[str, Any]] = None, at: datetime = T0
    ) -> Any:
        alpha = tenants.alpha
        with db_module.platform_session() as session:
            session.execute(
                text(
                    "UPDATE hubs SET heartbeat_interval_s = 600, "
                    "firmware_version = '4.2.0', name = 'Nandanam Hub' WHERE id = :id"
                ),
                {"id": alpha.hub_id},
            )
        with db_module.tenant_session(alpha.tenant_id) as session:
            return capture_backup(
                session,
                hub_id=alpha.hub_id,
                config=config if config is not None else HOUSE_CONFIG,
                taken_at=at,
            )

    return _build


def _kill_the_hub(hub_id: uuid.UUID) -> None:
    """The box is dead. Its row stays -- it owns a year of events and a backup."""
    with db_module.platform_session() as session:
        session.execute(
            text("UPDATE hubs SET is_active = false WHERE id = :id"), {"id": hub_id}
        )


# ================================================== THE TEST THIS FILE IS FOR


def test_backup_restores_to_a_replacement_hub(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
    enrol: Callable[..., str],
    client: TestClient,
) -> None:
    """A hub died. A different box, with a different serial, becomes that house.

    Written as the incident rather than as a unit test, because that is the only
    form in which the gaps show up. The assertions below are, in order, every
    question the person in the hallway will be asked:

    * is the new box on the *right house*?
    * has it got the name and the cadence the old one had?
    * are the nodes back -- all of them, active, with their kinds?
    * can it actually authenticate and collect its own configuration?
    * is there a record of what was done, from which backup, that somebody can
      read in a year?
    * and what does the installer still have to type in by hand?
    """
    alpha = tenants.alpha
    backup = a_backed_up_house()
    assert backup.device_count == 3
    _kill_the_hub(alpha.hub_id)

    with db_module.tenant_session(alpha.tenant_id) as session:
        result = restore_hub_config(
            session,
            source_hub_id=alpha.hub_id,
            target_serial="alpha-hub-replacement",
            mint_credential=True,
            note="hub died; replaced on site",
            now=T0 + timedelta(hours=9),
        )

    assert result.created_target is True
    assert result.target_hub_id != alpha.hub_id
    assert result.target_serial == "alpha-hub-replacement"
    assert result.devices_restored == 3

    with db_module.tenant_session(alpha.tenant_id) as session:
        replacement = session.execute(
            text(
                "SELECT site_id, name, serial, heartbeat_interval_s, "
                "firmware_version, is_active FROM hubs WHERE id = :id"
            ),
            {"id": result.target_hub_id},
        ).one()
        # The right house. This is the assertion that matters most: a config
        # restored onto a box at the wrong address is somebody else's front door.
        assert replacement.site_id == alpha.site_id
        assert replacement.name == "Nandanam Hub"
        assert replacement.serial == "alpha-hub-replacement"
        assert replacement.heartbeat_interval_s == 600
        assert replacement.firmware_version == "4.2.0"
        assert replacement.is_active is True

        nodes = session.execute(
            text(
                "SELECT node_id, kind, name, is_active FROM devices "
                "WHERE hub_id = :id ORDER BY node_id"
            ),
            {"id": result.target_hub_id},
        ).all()
        assert [row.node_id for row in nodes] == ["db-01", "presence-01", "utility-01"]
        assert all(row.is_active for row in nodes)
        assert {row.kind for row in nodes} == {"db_module", "presence", "utility"}

        # The evidence. "Which config is this box running and where did it come
        # from" is the first question when a replaced hub behaves oddly.
        record = session.execute(
            text(
                "SELECT backup_id, source_hub_id, target_hub_id, devices_restored, "
                "config_sha256, credential_reissued, secrets_to_reenter, note "
                "FROM hub_restores WHERE id = :id"
            ),
            {"id": result.restore_id},
        ).one()
        assert record.backup_id == backup.id
        assert record.source_hub_id == alpha.hub_id
        assert record.target_hub_id == result.target_hub_id
        assert record.devices_restored == 3
        assert record.config_sha256 == backup.content_sha256
        assert record.credential_reissued is True
        assert record.note == "hub died; replaced on site"

    # The credential works, and the box collects its own configuration on its own
    # outbound connection. Nothing was pushed into the house at any point.
    assert result.credential is not None
    collected = client.get(
        "/v1/backups/config",
        headers={"Authorization": f"Bearer {result.credential}"},
    )
    assert collected.status_code == 200
    body = collected.json()
    assert body["hub_id"] == str(result.target_hub_id)
    assert body["config"]["site"]["name"] == "Nandanam"
    assert [d["node_id"] for d in body["config"]["devices"]] == [
        "utility-01",
        "presence-01",
        "db-01",
    ]
    assert body["config"]["automations"][0]["id"] == "geyser-morning"

    # And the honest part: what the installer must still type in.
    assert sorted(body["secrets_to_reenter"]) == ["mqtt.password", "network.wifi.password"]
    assert body["config"]["network"]["wifi"]["password"] == REDACTION_MARKER
    assert sorted(result.secrets_to_reenter) == [
        "mqtt.password",
        "network.wifi.password",
    ]


def test_one_command_restores_a_dead_hub(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole procedure, as the person in the hallway runs it.

    ``python3 -m cloud.api.backup restore --tenant alpha --replacing <dead>
    --onto <new>``. One command, and its output is the only briefing the
    installer gets: what came back, what must be re-entered, and the credential,
    printed once.
    """
    alpha = tenants.alpha
    a_backed_up_house()
    _kill_the_hub(alpha.hub_id)

    code = main(
        [
            "restore",
            "--tenant",
            "alpha",
            "--replacing",
            "alpha-hub-0001",
            "--onto",
            "alpha-hub-0099",
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out
    assert "restored onto hub alpha-hub-0099" in printed
    assert "devices back  3" in printed
    assert "RE-ENTER BY HAND" in printed
    assert "network.wifi.password" in printed
    assert "veyviz-hub." in printed, "the installer needs the credential, once"

    with db_module.tenant_session(alpha.tenant_id) as session:
        landed = session.execute(
            text(
                "SELECT h.site_id, count(d.id) AS devices FROM hubs h "
                "LEFT JOIN devices d ON d.hub_id = h.id AND d.is_active "
                "WHERE h.serial = 'alpha-hub-0099' GROUP BY h.site_id"
            )
        ).one()
        assert landed.site_id == alpha.site_id
        assert landed.devices == 3

    # A hub that does not exist is a failure with an exit code, not a traceback.
    assert main(["restore", "--tenant", "alpha", "--replacing", "nope"]) == 1


def test_a_restore_with_no_backup_says_so_rather_than_half_working(
    tenants: "TwoTenants",
) -> None:
    """The worst possible silence: a "restore" that configures nothing.

    A hub with no backup has nothing this service can do for that house, and
    saying it plainly is the only useful behaviour -- an empty success would send
    an installer home from a job that is not finished.
    """
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(RestoreError, match="no backup to restore"):
            restore_hub_config(session, source_hub_id=tenants.alpha.hub_id)


# ================================================================= redaction


def test_a_backup_never_stores_a_secret(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """Read the stored row as a superuser and look for the passwords.

    Through the platform connection deliberately: this is a claim about what is
    *in the table*, not about what an endpoint chooses to return, and a check
    made through the application's own reader would prove the weaker thing.
    """
    a_backed_up_house()
    with db_module.platform_session() as session:
        stored = session.execute(
            text("SELECT config::text AS raw, redacted_paths FROM hub_config_backups")
        ).one()
    assert "the-actual-psk" not in stored.raw
    assert "mqtt-secret" not in stored.raw
    assert REDACTION_MARKER in stored.raw
    assert sorted(stored.redacted_paths) == ["mqtt.password", "network.wifi.password"]
    # Everything that is not a secret survived verbatim.
    assert "Nandanam-2G" in stored.raw
    assert "geyser-morning" in stored.raw


def test_redaction_reaches_into_nested_objects_and_lists() -> None:
    """A PSK three levels down inside an array is still a PSK.

    The shallow version of this function -- one pass over the top-level keys --
    would pass every test written against a flat config and leak every real one,
    because a hub's config is a tree.
    """
    cleaned, paths = redact(
        {
            "top_secret": "no",
            "peers": [
                {"name": "a", "preshared_key": "leak-me"},
                {"name": "b", "note": "fine"},
            ],
            "deep": {"deeper": {"api_key": "leak-me-too", "port": 8123}},
        }
    )
    assert cleaned["top_secret"] == REDACTION_MARKER
    assert cleaned["peers"][0]["preshared_key"] == REDACTION_MARKER
    assert cleaned["peers"][0]["name"] == "a"
    assert cleaned["peers"][1] == {"name": "b", "note": "fine"}
    assert cleaned["deep"]["deeper"]["api_key"] == REDACTION_MARKER
    assert cleaned["deep"]["deeper"]["port"] == 8123
    assert sorted(paths) == [
        "deep.deeper.api_key",
        "peers.0.preshared_key",
        "top_secret",
    ]


def test_the_restore_says_which_secrets_must_be_re_entered(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """A marker, not a deletion, and the marker is carried all the way out.

    A silently-dropped key produces a restore that looks complete and a hub that
    cannot reach its own network -- which the installer discovers after driving
    away. The list travels from the backup row to the restore row to the result.
    """
    a_backed_up_house()
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        result = restore_hub_config(
            session, source_hub_id=tenants.alpha.hub_id, target_serial="alpha-hub-x"
        )
        stored = session.execute(
            text("SELECT secrets_to_reenter FROM hub_restores WHERE id = :id"),
            {"id": result.restore_id},
        ).scalar_one()
    assert sorted(result.secrets_to_reenter) == ["mqtt.password", "network.wifi.password"]
    assert sorted(stored) == ["mqtt.password", "network.wifi.password"]


# =============================================================== the inventory


def test_a_restore_deactivates_devices_the_backup_does_not_mention(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """Removed nodes are switched off, not deleted, and never resurrected.

    Two halves, both of which are easy to get wrong. A node that was taken off
    the wall must not reappear in the console because a restore rebuilt it from a
    year-old file; and its row must survive, because a year of that node's
    history hangs off it and a customer may still ask what it saw.
    """
    alpha = tenants.alpha
    smaller = dict(HOUSE_CONFIG)
    smaller["devices"] = [
        {"node_id": "utility-01", "kind": "utility", "name": "Utility Node"}
    ]
    a_backed_up_house(config=smaller)

    with db_module.tenant_session(alpha.tenant_id) as session:
        # The live hub currently has a presence node that the backup predates.
        session.execute(
            text(
                "INSERT INTO devices (tenant_id, hub_id, node_id, kind, name) "
                "VALUES (veyviz_current_tenant(), :hub, 'presence-01', 'presence', "
                "'Living Room Presence')"
            ),
            {"hub": alpha.hub_id},
        )
        result = restore_hub_config(session, source_hub_id=alpha.hub_id)
        assert result.target_hub_id == alpha.hub_id  # the same box, reflashed
        assert result.devices_restored == 1
        assert result.devices_deactivated == 1

        rows = session.execute(
            text(
                "SELECT node_id, is_active FROM devices WHERE hub_id = :id "
                "ORDER BY node_id"
            ),
            {"id": alpha.hub_id},
        ).all()
    assert [(row.node_id, row.is_active) for row in rows] == [
        ("presence-01", False),
        ("utility-01", True),
    ]


def test_a_restore_will_not_move_a_config_to_another_house(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
) -> None:
    """A config belongs to a house, not to a box.

    Restoring one house's automations onto a hub in another house would give a
    stranger's schedule to somebody's geyser and their door sensors to somebody
    else's phone. The check is on the *site*, taken from the backup's own
    snapshot rather than from a hub row that may have changed.
    """
    alpha = tenants.alpha
    a_backed_up_house()
    with db_module.platform_session() as session:
        other_site = session.execute(
            text(
                "INSERT INTO sites (tenant_id, account_id, name) "
                "VALUES (:t, :a, 'Second House') RETURNING id"
            ),
            {"t": alpha.tenant_id, "a": alpha.account_id},
        ).scalar_one()
        session.execute(
            text(
                "INSERT INTO hubs (tenant_id, site_id, name, serial) "
                "VALUES (:t, :s, 'Other Hub', 'alpha-hub-other')"
            ),
            {"t": alpha.tenant_id, "s": other_site},
        )

    with db_module.tenant_session(alpha.tenant_id) as session:
        with pytest.raises(RestoreError, match="different site"):
            restore_hub_config(
                session, source_hub_id=alpha.hub_id, target_serial="alpha-hub-other"
            )


# ================================================================ the surface


def test_a_hub_backs_up_over_its_own_connection_and_names_no_other_hub(
    tenants: "TwoTenants", enrol: Callable[..., str], client: TestClient
) -> None:
    """The hub pushes; there is no hub parameter for it to get wrong.

    The tenant and the hub both come from the credential, so a request that backs
    up somebody else's house is not one that can be constructed -- there is no
    field in which to name the other house.
    """
    credential = enrol(tenants.alpha, tenants.alpha.hub_id)
    route = next(
        r
        for r in backup_module.router.routes
        if getattr(r, "path", "") == "/v1/backups" and "POST" in getattr(r, "methods", ())
    )
    assert route.dependant.path_params == []
    assert route.dependant.query_params == []

    response = client.post(
        "/v1/backups",
        json={"config": HOUSE_CONFIG, "taken_at": T0.isoformat()},
        headers={"Authorization": f"Bearer {credential}"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["device_count"] == 3
    assert body["redacted"] == 2
    assert sorted(body["redacted_paths"]) == ["mqtt.password", "network.wifi.password"]
    assert body["unchanged"] is False

    # No credential at all: 401, not "here is the fleet's".
    assert client.post("/v1/backups", json={"config": {}}).status_code == 401


def test_the_restore_endpoint_never_returns_a_credential(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
    tenant_admin: Callable[..., str],
    client: TestClient,
) -> None:
    """Structurally, not by remembering to omit it.

    ``RestoreOut`` has no field a credential could be serialised into, so the
    only way to leak one from this endpoint is to change the model -- which is a
    diff, and this test is what makes it a failing diff. The same rule
    ``mint_hub_credential`` follows: a value that is legitimate to hand over
    exactly once must not live on a path that gets retried.
    """
    backup = a_backed_up_house()
    token = tenant_admin(tenants.alpha)
    response = client.post(
        f"/v1/backups/{backup.id}/restore",
        json={"target_serial": "alpha-hub-http"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["devices_restored"] == 3
    assert body["created_target"] is True
    assert "credential" not in body
    assert "token" not in body
    assert "veyviz-hub." not in response.text
    assert "credential" not in backup_module.RestoreOut.model_fields


def test_a_restore_cannot_reach_another_integrators_backup(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
    tenant_admin: Callable[..., str],
    client: TestClient,
) -> None:
    """Beta asking to restore Alpha's backup gets a 404, not a 403.

    The row is not hidden by a branch in the handler; it does not exist as far as
    Beta's connection is concerned, so the ordinary not-found path runs and there
    is no check anybody could forget to write.
    """
    backup = a_backed_up_house()
    token = tenant_admin(tenants.beta)
    response = client.post(
        f"/v1/backups/{backup.id}/restore",
        json={"target_serial": "beta-hub-0002"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        assert list_backups(session) == []


# ================================================================ housekeeping


def test_an_unchanged_config_is_recorded_as_unchanged(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """Three hundred identical nights should be cheap to reason about.

    The hash is over the *stored* document, and the document is canonicalised, so
    a hub that renders its config with a different key order has not changed
    anything -- which is what stops every night looking like a change and
    defeating the pruning below.
    """
    first = a_backed_up_house(at=T0)
    shuffled = {key: HOUSE_CONFIG[key] for key in reversed(list(HOUSE_CONFIG))}
    second = a_backed_up_house(config=shuffled, at=T0 + timedelta(days=1))
    assert second.content_sha256 == first.content_sha256
    assert first.unchanged is False
    assert second.unchanged is True


def test_pruning_keeps_every_distinct_configuration(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """Keep the last N *changes*, not the last N nights.

    A house whose config has not been touched since March would otherwise lose
    March by June -- and March is exactly the version somebody wants when they
    say "it worked before the last visit".
    """
    alpha = tenants.alpha
    a_backed_up_house(at=T0)
    changed = dict(HOUSE_CONFIG)
    changed["automations"] = [{"id": "geyser-evening", "trigger": "18:00"}]
    a_backed_up_house(config=changed, at=T0 + timedelta(days=1))
    for day in range(2, 8):
        a_backed_up_house(config=changed, at=T0 + timedelta(days=day))

    with db_module.tenant_session(alpha.tenant_id) as session:
        assert len(list_backups(session)) == 8
        removed = prune_backups(session, hub_id=alpha.hub_id, keep=2)
        surviving = list_backups(session)
    assert removed == 0, "both distinct configurations are within the keep count"
    assert len(surviving) == 8

    with db_module.tenant_session(alpha.tenant_id) as session:
        assert prune_backups(session, hub_id=alpha.hub_id, keep=1) == 1
        left = list_backups(session)
    # The older configuration is gone; every night of the newer one remains,
    # including the night it first appeared.
    assert {record.content_sha256 for record in left} == {left[0].content_sha256}
    assert len(left) == 7


def test_a_hub_that_has_never_backed_up_is_reported(
    tenants: "TwoTenants", a_backed_up_house: Callable[..., Any]
) -> None:
    """"Never backed up" and "unchanged since March" look identical otherwise.

    A commissioned hub that has never uploaded its config is a house whose
    replacement box would have nothing to restore, and that is the worst case
    this whole module exists to prevent -- so it is reported first, not treated as
    healthy because there is nothing to compare against.
    """
    alpha = tenants.alpha
    with db_module.platform_session() as session:
        session.execute(
            text(
                "INSERT INTO hubs (tenant_id, site_id, name, serial) "
                "VALUES (:t, :s, 'Never Backed Up', 'alpha-hub-silent')"
            ),
            {"t": alpha.tenant_id, "s": alpha.site_id},
        )
    a_backed_up_house(at=T0)

    with db_module.tenant_session(alpha.tenant_id) as session:
        stale = stale_backups(session, now=T0 + timedelta(hours=1))
        assert [row["serial"] for row in stale] == ["alpha-hub-silent"]
        assert stale[0]["last_backup_at"] is None

        # Three days later the backed-up hub is behind too.
        stale = stale_backups(session, now=T0 + timedelta(days=3))
        assert sorted(row["serial"] for row in stale) == [
            "alpha-hub-0001",
            "alpha-hub-silent",
        ]


def test_a_config_that_is_not_a_config_is_refused(tenants: "TwoTenants") -> None:
    """A bound on the document, so a broken hub cannot fill a table."""
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        with pytest.raises(RestoreError, match="exceeds"):
            capture_backup(
                session,
                hub_id=tenants.alpha.hub_id,
                config={"junk": "x" * (backup_module.MAX_CONFIG_BYTES + 1)},
                taken_at=T0,
            )
        with pytest.raises(RestoreError, match="no hub"):
            capture_backup(session, hub_id=uuid.uuid4(), config={}, taken_at=T0)


# ================================================================== isolation


def test_the_backup_tables_are_isolated_at_the_database(
    tenants: "TwoTenants",
    a_backed_up_house: Callable[..., Any],
    raw_app_sql: Callable[..., List[tuple]],
    platform_engine: Engine,
) -> None:
    """A backup is the most sensitive row in this schema. Read it as ``veyviz_app``.

    It carries a house's automations, its device inventory and the shape of
    somebody's day. Two integrators are in the database; each unfiltered read
    returns one of them, through bare psycopg with no application layer in the
    path that could be doing the filtering.
    """
    alpha_backup = a_backed_up_house()
    with db_module.tenant_session(tenants.beta.tenant_id) as session:
        beta_backup = capture_backup(
            session,
            hub_id=tenants.beta.hub_id,
            config={"site": {"name": "Beta House"}, "devices": []},
            taken_at=T0,
        )
        restore_hub_config(session, backup_id=beta_backup.id)
    with db_module.tenant_session(tenants.alpha.tenant_id) as session:
        restore_hub_config(session, backup_id=alpha_backup.id)

    with platform_engine.connect() as connection:
        for table in BACKUP_TABLES:
            assert (
                connection.execute(
                    text(f"SELECT count(DISTINCT tenant_id) FROM {table}")
                ).scalar_one()
                == 2
            ), f"{table} does not hold two integrators' rows"

    for table in BACKUP_TABLES:
        rows_a = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=tenants.alpha.tenant_id)
        rows_b = raw_app_sql(f"SELECT tenant_id FROM {table}", tenant=tenants.beta.tenant_id)
        assert rows_a and rows_b
        assert {row[0] for row in rows_a} == {tenants.alpha.tenant_id}
        assert {row[0] for row in rows_b} == {tenants.beta.tenant_id}

    # Named by primary key, holding the id: still nothing. And the config column
    # specifically, because that is the one that would hurt.
    assert (
        raw_app_sql(
            "SELECT config FROM hub_config_backups WHERE id = %s",
            (alpha_backup.id,),
            tenant=tenants.beta.tenant_id,
        )
        == []
    )


def test_a_backup_cannot_be_stamped_with_another_tenant(
    tenants: "TwoTenants", raw_sql_as: Callable[..., psycopg.Connection]
) -> None:
    """``WITH CHECK``: planting a backup in somebody else's tenant is refused."""
    connection = raw_sql_as("veyviz_app")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with connection.transaction():
            connection.execute(
                "SELECT set_config('veyviz.tenant_id', %s, true)",
                (str(tenants.alpha.tenant_id),),
            )
            connection.execute(
                "INSERT INTO hub_config_backups (tenant_id, hub_id, hub_serial, "
                "hub_name, site_id, content_sha256) VALUES (%s, %s, 'x', 'x', %s, %s)",
                (
                    str(tenants.beta.tenant_id),
                    str(tenants.beta.hub_id),
                    str(tenants.beta.site_id),
                    "0" * 64,
                ),
            )
