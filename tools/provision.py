#!/usr/bin/env python3
"""Provision one Veyviz device from the QR code on its enclosure.

    scan -> device AP -> customer enters WiFi -> device joins -> hub adopts ->
    installer assigns room

**Under two minutes per device, no laptop.** That is the requirement this file
exists to meet, and it is not a nice-to-have: an Assure house is seven devices,
a Business site is more, and at four minutes a device the install stops fitting
in the slot it was quoted for. The budget is checked at the end of every run
(:data:`BUDGET_S`) and a run that overruns it exits non-zero, because a budget
nobody measures is a wish.

Three decisions carry that budget, and all three are visible in the timeline the
tool prints:

* **Nothing waits on the cloud.** Provisioning happens before the site has
  working internet -- that is the whole point of doing it at the DB with a phone
  -- so every cloud-facing effect is appended to a local outbox
  (:class:`CloudOutbox`) and flushed later by ``provision.py cloud-flush``. The
  outbox append is a local file write; the device is adopted, roomed and working
  whether or not the cloud is ever reachable. Anything that genuinely needs the
  cloud says so in the result: ``cloud: deferred (2 queued)``.

* **The slow parts overlap.** The device takes ~30 s to reboot, associate,
  get a lease and answer mDNS. The installer takes ~20 s to pick a room in the
  app. Those two things need different hands, so the room assignment happens
  *while the device is joining*: the hub records the room against the **serial**
  from the QR label, before the device is on the network at all, and applies it
  at adoption. Nothing about assigning a room needs the device to be up. That
  single overlap is about a fifth of the budget.

* **The WiFi passphrase is entered once per site, not once per device.** Typing
  a WPA2 passphrase on a phone keyboard is 20-40 s and it is the same
  passphrase seven times. It goes into the site profile at the first device and
  is reused; the first device therefore costs more than the rest, and the
  budget is checked against both.

WHAT THE QR CODE IS, AND WHAT HAPPENS WHEN IT IS SCANNED TWICE
--------------------------------------------------------------
The label carries ``VYZ1:<device_type>:<serial>:<not_after>:<nonce>:<sig>``. The
signature is an HMAC over the other five fields under the fleet provisioning
key, so the label is verified **offline** -- there is no site where a phone can
ask a server whether a sticker is genuine, because the internet is the thing we
are here to install.

A QR code is photographable. Somebody photographs the label on the DB during a
site visit; the enclosure is in a stairwell; the code is printed in a manual.
So the token is:

* **time-bounded.** ``not_after`` is inside the signature. After it, the token
  is refused (:class:`TokenExpired`) whatever else is true. A label minted for a
  90-day install window stops being anything at all when the window closes.
* **bound to one serial and one device type.** Both are inside the signature, so
  a photographed token cannot be replayed against a different board, and a
  label stuck on the wrong enclosure fails at adoption when the device reports
  its real ``device_type`` (:class:`DeviceMismatch`).
* **single-use.** :class:`TokenLedger` records every token this installer's tool
  has ever seen, by fingerprint, and refuses a second run.

Scanning the same code twice is therefore three different things, and the tool
distinguishes them rather than picking one:

1. **Re-scan while the run is still in flight** (the AP dropped, the app was
   killed, the installer walked out of range) -- *resume*. The claim is still
   open and younger than :data:`RESUME_WINDOW_S`, so the label is accepted again
   and the flow runs from the top under the same claim. It runs from the top
   rather than from where it stopped because every step is idempotent against a
   board that is still in AP fallback -- pushing the same credentials twice is
   the same board joining the same network -- and because a tool that guessed
   which steps had "really" completed would be guessing about a device it cannot
   currently reach. This is the common case; refusing it would be the tool
   getting in the way.
2. **Re-scan after a stale, never-finished claim** -- *reclaim*, with the
   attempt count incremented and recorded. A device that was never adopted has
   to be provisionable, or the first failure bricks the label.
3. **Re-scan after the device was adopted** -- *refused*
   (:class:`TokenAlreadyUsed`), naming the serial, the room and when it was
   adopted. The token is burned at adoption. A photographed QR code is not a
   permanent key to somebody's house; re-provisioning a device that is already
   adopted needs a factory reset and a fresh label, which is a deliberate act by
   somebody standing in front of the board.

WHAT THE TOKEN IS NOT
---------------------
It is **not** the device's API encryption key. Today that key is a ``!secret``
baked in at flash time (``firmware/packages/base.yaml``), site-wide, so the hub
already holds it before any device is scanned -- provisioning does not mint it
and could not. Per-device API keys need a firmware change; when that lands, the
key is minted in the ``prepare`` stage and pushed with the credentials, and
nothing else in this flow moves.

RUNNING IT WITH NO HARDWARE
---------------------------
``--simulator`` drives a real simulated node: a device from ``sim/`` is factory
reset (which is exactly what puts a real one into AP fallback -- see
``VirtualDevice.factory_reset``), the credentials push brings its radio back,
and the hub adopts it over the same native-API client the real hub uses. The
timings are modelled (:class:`SimTimings`) and the output says so; the
*structure* -- what depends on what, what overlaps, what is deferred -- is the
same code path a live backend would take.

Usage::

    tools/provision.py mint --type presence --serial VYZ-PR-2026-000101 --days 90
    tools/provision.py provision --qr "VYZ1:..." --room bed1 --simulator
    tools/provision.py ledger
    tools/provision.py cloud-flush --simulator
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

__all__ = [
    "BUDGET_S",
    "RESUME_WINDOW_S",
    "MAX_TOKEN_LIFETIME_S",
    "ProvisioningError",
    "MalformedQR",
    "BadSignature",
    "TokenExpired",
    "TokenAlreadyUsed",
    "DeviceMismatch",
    "JoinTimeout",
    "ProvisioningToken",
    "ClaimOutcome",
    "TokenLedger",
    "SiteProfile",
    "CloudOutbox",
    "Pacer",
    "RealPacer",
    "SimPacer",
    "Stage",
    "ProvisionResult",
    "SimTimings",
    "SimulatedSite",
    "provision_device",
    "main",
]

# --------------------------------------------------------------------- budgets

#: The requirement. Wall time from scan to a roomed, verified device.
BUDGET_S = 120.0

#: How long an unfinished claim stays resumable. Fifteen minutes: long enough to
#: cover a dropped AP, a killed app and a walk back to the DB; short enough that
#: a token found in a photograph tomorrow is not sitting in a resumable state.
RESUME_WINDOW_S = 900.0

#: The longest ``not_after`` :func:`ProvisioningToken.mint` will sign. A label
#: good for a year is a label that is still good when the customer sells the
#: house.
MAX_TOKEN_LIFETIME_S = 180 * 86400.0

#: How long the tool waits for a device to appear on the house WiFi before
#: giving up. Beyond this it is not a slow join, it is a wrong passphrase or a
#: node behind too much metal -- both of which need the installer, not patience.
JOIN_TIMEOUT_S = 75.0

#: Environment variable holding the fleet provisioning key (hex or raw). The
#: installer app carries it; it is not per-site and it is not the API key.
KEY_ENV = "VEYVIZ_PROVISION_KEY"

#: Key used when ``--simulator`` runs with no key configured. Publishing it here
#: is safe and deliberate: it signs nothing that exists.
SIM_KEY = "veyviz-simulator-provisioning-key"

#: Device types a label may name. Mirrors ``sim.devices.DEVICE_TYPES`` as plain
#: strings so parsing a QR code does not import the device layer.
KNOWN_DEVICE_TYPES = ("switch4", "db_module", "presence", "utility", "gate")

QR_PREFIX = "VYZ1"
_FIELD_SEPARATOR = ":"


# ---------------------------------------------------------------------- errors


class ProvisioningError(RuntimeError):
    """Base class: something about this device cannot be provisioned."""


class MalformedQR(ProvisioningError):
    """The scanned text is not a Veyviz label."""


class BadSignature(ProvisioningError):
    """The label's HMAC does not verify under the fleet key."""


class TokenExpired(ProvisioningError):
    """The label's provisioning window has closed."""


class TokenAlreadyUsed(ProvisioningError):
    """This label has already provisioned a device. See the module docstring."""


class DeviceMismatch(ProvisioningError):
    """The board answering is not the board the label describes."""


class JoinTimeout(ProvisioningError):
    """The device never appeared on the house WiFi."""


# ----------------------------------------------------------------------- time
#
# One place reads the host clock, so every other function in this file takes an
# explicit ``now`` and a test can pin it. tools/ is exempt from the simulator's
# wall-clock ban (tools/check_no_wallclock.py) because a field tool runs at a
# real moment on a real phone -- but "exempt" is not "scattered".


def utc_now() -> float:
    """Seconds since the epoch, UTC. The only host-clock read in this file."""
    return time.time()


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


# ----------------------------------------------------------------------- token


def _b32(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=").lower()


def load_key(explicit: Optional[str] = None, *, simulator: bool = False) -> bytes:
    """The fleet provisioning key, as bytes.

    Order: an explicit argument, then :data:`KEY_ENV`, then -- only under
    ``--simulator`` -- the published simulator key. There is no fallback for a
    real run: a tool that invented a key when none was configured would verify
    every label ever printed, including one an installer made up.
    """
    material = explicit or os.environ.get(KEY_ENV)
    if not material and simulator:
        material = SIM_KEY
    if not material:
        raise ProvisioningError(
            f"no provisioning key. Set {KEY_ENV}, pass --key, or use --simulator."
        )
    return material.encode("utf-8")


@dataclass(frozen=True)
class ProvisioningToken:
    """One QR label: what device it is, and until when it may be provisioned.

    Attributes:
        device_type: one of :data:`KNOWN_DEVICE_TYPES`.
        serial: the serial printed beside the code and on the enclosure.
        not_after: epoch seconds after which the label is refused.
        nonce: 80 bits from :mod:`secrets`, so two labels for the same serial
            are different tokens and burning one does not burn the other.
        signature: HMAC-SHA256 over the four fields above, truncated to 80 bits
            and base32'd. Truncation is fine here: forging one costs 2^80 online
            guesses against a tool that refuses expired and burned tokens.
    """

    device_type: str
    serial: str
    not_after: int
    nonce: str
    signature: str

    # ------------------------------------------------------------- construction

    @staticmethod
    def signing_input(device_type: str, serial: str, not_after: int, nonce: str) -> bytes:
        return _FIELD_SEPARATOR.join(
            [QR_PREFIX, device_type, serial, str(int(not_after)), nonce]
        ).encode("utf-8")

    @classmethod
    def mint(
        cls,
        key: bytes,
        *,
        device_type: str,
        serial: str,
        lifetime_s: float,
        now: Optional[float] = None,
    ) -> "ProvisioningToken":
        """Sign a new label. Run at the factory, or on the bench before a batch."""
        if device_type not in KNOWN_DEVICE_TYPES:
            raise ProvisioningError(
                f"unknown device type {device_type!r}; have {list(KNOWN_DEVICE_TYPES)}"
            )
        if not serial or _FIELD_SEPARATOR in serial:
            raise ProvisioningError(f"bad serial {serial!r}")
        if not 0 < lifetime_s <= MAX_TOKEN_LIFETIME_S:
            raise ProvisioningError(
                f"lifetime must be >0 and <= {MAX_TOKEN_LIFETIME_S / 86400:.0f} days; "
                "a label with a long window is a key to a house with a long window"
            )
        now = utc_now() if now is None else now
        not_after = int(now + lifetime_s)
        nonce = _b32(secrets.token_bytes(10))
        signature = cls._sign(key, device_type, serial, not_after, nonce)
        return cls(device_type, serial, not_after, nonce, signature)

    @staticmethod
    def _sign(key: bytes, device_type: str, serial: str, not_after: int, nonce: str) -> str:
        digest = hmac.new(
            key,
            ProvisioningToken.signing_input(device_type, serial, not_after, nonce),
            hashlib.sha256,
        ).digest()
        return _b32(digest[:10])

    @classmethod
    def parse(cls, text: str) -> "ProvisioningToken":
        """Read a scanned string. Raises :class:`MalformedQR`, never guesses."""
        parts = str(text).strip().split(_FIELD_SEPARATOR)
        if len(parts) != 6 or parts[0] != QR_PREFIX:
            raise MalformedQR(
                f"not a Veyviz label: expected "
                f"{QR_PREFIX}:<type>:<serial>:<not_after>:<nonce>:<sig>, got {text!r}"
            )
        _, device_type, serial, not_after, nonce, signature = parts
        if device_type not in KNOWN_DEVICE_TYPES:
            raise MalformedQR(
                f"label names device type {device_type!r}; have "
                f"{list(KNOWN_DEVICE_TYPES)}"
            )
        try:
            expiry = int(not_after)
        except ValueError:
            raise MalformedQR(f"label has a non-numeric expiry {not_after!r}") from None
        if not serial or not nonce or not signature:
            raise MalformedQR(f"label has an empty field: {text!r}")
        return cls(device_type, serial, expiry, nonce, signature)

    # ------------------------------------------------------------------ checks

    def payload(self) -> str:
        return _FIELD_SEPARATOR.join(
            [
                QR_PREFIX,
                self.device_type,
                self.serial,
                str(self.not_after),
                self.nonce,
                self.signature,
            ]
        )

    def fingerprint(self) -> str:
        """Ledger key. The whole payload, hashed -- the ledger keeps no secrets."""
        return hashlib.sha256(self.payload().encode("utf-8")).hexdigest()[:32]

    def verify(self, key: bytes, *, now: Optional[float] = None) -> None:
        """Signature first, then expiry. Raises; returns nothing on success."""
        expected = self._sign(
            key, self.device_type, self.serial, self.not_after, self.nonce
        )
        if not hmac.compare_digest(expected, self.signature):
            raise BadSignature(
                f"{self.serial}: label signature does not verify. Either it was not "
                "printed by Veyviz, or this tool has the wrong fleet key."
            )
        now = utc_now() if now is None else now
        if now > self.not_after:
            raise TokenExpired(
                f"{self.serial}: this label's provisioning window closed on "
                f"{_iso(self.not_after)}. A photographed QR code is not a permanent "
                "key -- issue a new label for this serial."
            )

    def __str__(self) -> str:  # pragma: no cover - formatting aid
        return f"{self.serial} ({self.device_type}, valid to {_iso(self.not_after)})"


# ---------------------------------------------------------------------- ledger


@dataclass(frozen=True)
class ClaimOutcome:
    """What claiming a token meant this time.

    Attributes:
        kind: ``"fresh"`` (never seen), ``"resumed"`` (an open claim younger
            than :data:`RESUME_WINDOW_S` -- the flow re-runs from the top under
            the same claim, which is safe because every step is idempotent
            against a board still in AP fallback), or ``"reclaimed"`` (an open
            claim old enough that the previous attempt is assumed abandoned).
        attempts: how many times this label has been claimed, including now.
        note: one line for the installer, explaining a resume or a reclaim.
    """

    kind: str
    attempts: int
    note: str = ""


class TokenLedger:
    """Every label this tool has seen, and what became of it.

    A JSON file, because it has to survive the app being killed in a stairwell
    and it has to be readable by a human arguing about an install six months
    later. Keyed by token fingerprint; it stores no secret material.

    The ledger is the *installer-side* half of single use. The hub holds the
    other half (a serial already adopted is not adopted again), and neither one
    alone is enough: the ledger without the hub would let a second phone
    re-provision, and the hub without the ledger would let a burned label start
    a run that only fails at the last stage, 90 seconds in.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.entries: Dict[str, Dict[str, Any]] = {}
        if self.path.exists():
            try:
                self.entries = json.loads(self.path.read_text() or "{}")
            except (OSError, ValueError) as exc:
                raise ProvisioningError(
                    f"cannot read the provisioning ledger {self.path}: {exc}. "
                    "Refusing to provision without it -- a lost ledger is a label "
                    "that can be used twice."
                ) from None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.entries, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.path)

    def entry(self, token: ProvisioningToken) -> Optional[Dict[str, Any]]:
        return self.entries.get(token.fingerprint())

    def claim(
        self, token: ProvisioningToken, *, now: Optional[float] = None
    ) -> ClaimOutcome:
        """Take the token for a run, or refuse it. See the module docstring."""
        now = utc_now() if now is None else now
        record = self.entries.get(token.fingerprint())

        if record is None:
            self.entries[token.fingerprint()] = {
                "serial": token.serial,
                "device_type": token.device_type,
                "state": "claimed",
                "claimed_at": now,
                "not_after": token.not_after,
                "attempts": 1,
            }
            self.save()
            return ClaimOutcome("fresh", 1)

        if record.get("state") == "burned":
            raise TokenAlreadyUsed(
                f"{token.serial}: this label was already used. The device was "
                f"adopted as {record.get('device_id', '?')} in room "
                f"{record.get('room', '?')!r} on {_iso(record.get('burned_at', 0))}.\n"
                "  A scanned label provisions exactly one device, once. To "
                "re-provision this board, factory-reset it and issue a new label."
            )

        attempts = int(record.get("attempts", 1)) + 1
        record["attempts"] = attempts
        age = now - float(record.get("claimed_at", now))
        record["claimed_at"] = now
        self.save()
        if age <= RESUME_WINDOW_S:
            return ClaimOutcome(
                "resumed",
                attempts,
                f"resuming the run started {age:.0f}s ago (attempt {attempts})",
            )
        return ClaimOutcome(
            "reclaimed",
            attempts,
            f"the previous attempt {age / 60:.0f} min ago never finished; "
            f"starting again (attempt {attempts})",
        )

    def burn(
        self,
        token: ProvisioningToken,
        *,
        device_id: str,
        room: str,
        now: Optional[float] = None,
    ) -> None:
        """Retire the label. Called only once the device is adopted and roomed."""
        now = utc_now() if now is None else now
        record = self.entries.setdefault(token.fingerprint(), {})
        record.update(
            {
                "serial": token.serial,
                "device_type": token.device_type,
                "state": "burned",
                "burned_at": now,
                "device_id": device_id,
                "room": room,
            }
        )
        self.save()


# ---------------------------------------------------------------- site profile


@dataclass
class SiteProfile:
    """What every device at this site shares. Written once, reused per device.

    ``wifi_password`` and ``api_key`` are credentials; the file is written 0600.
    They live here rather than being retyped because retyping a WPA2 passphrase
    seven times is five minutes of an install, and because a mistyped one is a
    device that joins nothing and a fifteen-minute diagnosis.
    """

    path: Path
    site_id: str = ""
    wifi_ssid: str = ""
    wifi_password: str = ""
    api_key: str = ""
    hub_id: str = "hub"
    rooms: List[str] = field(default_factory=list)
    devices: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "SiteProfile":
        path = Path(path)
        if not path.exists():
            return cls(path=path)
        raw = json.loads(path.read_text() or "{}")
        return cls(
            path=path,
            site_id=raw.get("site_id", ""),
            wifi_ssid=raw.get("wifi_ssid", ""),
            wifi_password=raw.get("wifi_password", ""),
            api_key=raw.get("api_key", ""),
            hub_id=raw.get("hub_id", "hub"),
            rooms=list(raw.get("rooms", [])),
            devices=dict(raw.get("devices", {})),
        )

    @property
    def has_wifi(self) -> bool:
        return bool(self.wifi_ssid and self.wifi_password)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "site_id": self.site_id,
            "wifi_ssid": self.wifi_ssid,
            "wifi_password": self.wifi_password,
            "api_key": self.api_key,
            "hub_id": self.hub_id,
            "rooms": self.rooms,
            "devices": self.devices,
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


# ---------------------------------------------------------------- cloud outbox


class CloudOutbox:
    """Cloud-facing effects, queued on disk, flushed when there is internet.

    Provisioning runs before the site has working internet. Every effect that
    belongs to the cloud -- fleet registration, the warranty record, the
    calibration-record pointer -- is appended here as one JSON line and the run
    continues. Nothing in :func:`provision_device` reads a response from this
    class, which is the property that makes "no cloud in the critical path"
    checkable rather than aspirational.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, kind: str, payload: Dict[str, Any], *, now: Optional[float] = None) -> None:
        now = utc_now() if now is None else now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {"kind": kind, "queued_at": now, "payload": payload}, sort_keys=True
        )
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def pending(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out

    def flush(self, send: Callable[[Dict[str, Any]], None]) -> Tuple[int, int]:
        """Deliver what is queued. Returns ``(sent, still_pending)``.

        Items that fail are kept, in order. A cloud that is up for three of five
        items is a cloud that gets the other two on the next flush, not a queue
        that loses them.
        """
        items = self.pending()
        remaining: List[Dict[str, Any]] = []
        sent = 0
        for index, item in enumerate(items):
            if remaining:
                remaining.append(item)
                continue
            try:
                send(item)
                sent += 1
            except Exception:
                remaining = items[index:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            "".join(json.dumps(item, sort_keys=True) + "\n" for item in remaining)
        )
        return sent, len(remaining)


# ----------------------------------------------------------------------- pacer


class Pacer:
    """Time, as this tool experiences it: read it, and wait in it.

    Two implementations. :class:`RealPacer` is a phone in a stairwell.
    :class:`SimPacer` is the simulator's :class:`~sim.clock.VirtualClock`, where
    waiting means advancing the house's own clock -- so a device that "joins in
    30 seconds" really does have 30 seconds of house physics behind it, and the
    room assignment really does happen while the join is outstanding.
    """

    def monotonic(self) -> float:
        raise NotImplementedError

    def wait(self, seconds: float) -> None:
        raise NotImplementedError

    def wait_until(
        self, predicate: Callable[[], bool], timeout: float, *, poll: float = 0.5
    ) -> bool:
        deadline = self.monotonic() + timeout
        while not predicate():
            if self.monotonic() >= deadline:
                return False
            self.wait(min(poll, max(0.0, deadline - self.monotonic())))
        return True


class RealPacer(Pacer):
    """Host time. Used when this tool talks to hardware."""

    def monotonic(self) -> float:
        return time.monotonic()

    def wait(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


class SimPacer(Pacer):
    """Virtual time, driven by the simulated house's clock."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock

    def monotonic(self) -> float:
        return self.clock.monotonic()

    def wait(self, seconds: float) -> None:
        if seconds > 0:
            self.clock.advance(seconds)


# --------------------------------------------------------------------- stages


@dataclass
class Stage:
    """One step of the flow, with the time it actually took.

    Attributes:
        name: identifier used in the timeline.
        lane: who is busy -- ``installer``, ``device``, ``hub`` or ``local``.
            The installer lane is the scarce one: a device joining WiFi costs
            the install nothing if the installer is doing something else.
        start: seconds since the scan.
        end: seconds since the scan.
        note: what happened, for the printed timeline.
    """

    name: str
    lane: str
    start: float
    end: float
    note: str = ""

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


@dataclass
class ProvisionResult:
    """Everything one run produced, including whether it met the budget."""

    serial: str
    device_type: str
    device_id: str
    room: str
    claim: str
    stages: List[Stage]
    total_s: float
    cloud_queued: int
    cloud_outbox: Path
    entities: int = 0
    notes: List[str] = field(default_factory=list)

    @property
    def installer_s(self) -> float:
        """Seconds the installer's hands and eyes were occupied."""
        return sum(stage.seconds for stage in self.stages if stage.lane == "installer")

    @property
    def within_budget(self) -> bool:
        return self.total_s <= BUDGET_S

    def timeline(self, width: int = 48) -> str:
        """An ASCII bar chart. The overlap has to be visible to be believed."""
        span = max(self.total_s, 1e-6)
        lines = []
        for stage in self.stages:
            left = int(round(stage.start / span * width))
            length = max(1, int(round(stage.seconds / span * width)))
            bar = " " * left + "#" * min(length, width - left)
            lines.append(
                f"  {stage.name:<16} {stage.lane:<9} "
                f"{stage.seconds:5.1f}s |{bar:<{width}}| {stage.note}"
            )
        return "\n".join(lines)

    def report(self) -> str:
        verdict = "OK" if self.within_budget else "OVER BUDGET"
        lines = [
            f"provision: {self.serial} ({self.device_type}) -> {self.device_id}",
            f"  room      {self.room}",
            f"  claim     {self.claim}",
            f"  entities  {self.entities} verified over the native API",
            f"  cloud     deferred ({self.cloud_queued} queued in "
            f"{self.cloud_outbox})",
            "",
            self.timeline(),
            "",
            f"  total {self.total_s:5.1f}s of {BUDGET_S:.0f}s budget   "
            f"({self.installer_s:.1f}s of it needed the installer)   {verdict}",
        ]
        lines.extend(f"  note      {note}" for note in self.notes)
        return "\n".join(lines)


# -------------------------------------------------------------------- backends
#
# The seam. A backend does the four things that touch the world -- join the
# device's AP, push credentials, watch for the device on the house WiFi, and
# adopt it on the hub -- and nothing else. Everything about tokens, ledgers,
# budgets and ordering is above this line and is the same for a simulated house
# and a real one.
#
# A live backend is not in this phase: the AP side is a captive-portal POST to
# 192.168.4.1 (firmware/packages/base.yaml enables `captive_portal:` and a
# `wifi.ap:` fallback) and the adoption side is aioesphomeapi against
# `<device_name>.local`. Neither can be exercised here, and an untested live
# backend that has never met a board would be worse than an honest gap.


class Backend:
    """What provisioning needs from the world. See the note above."""

    #: Human-readable, printed in the header so nobody mistakes a modelled run
    #: for a measured one.
    label = "abstract"

    def pacer(self) -> Pacer:
        raise NotImplementedError

    def model_installer(self, activity: str) -> None:
        """Account for time an installer spends that this tool does not spend.

        Scanning a code and typing a passphrase happen on the phone, in front of
        the tool rather than inside it. Against real hardware that time passes on
        its own and this is a no-op. In the simulator nothing passes unless
        somebody advances the clock, so the simulated site advances it by the
        modelled cost -- otherwise the budget would be met by pretending the
        slowest human steps are free.
        """

    def ap_ssid(self, token: ProvisioningToken) -> str:
        raise NotImplementedError

    def join_device_ap(self, ssid: str) -> None:
        raise NotImplementedError

    def push_credentials(self, ssid: str, password: str) -> None:
        raise NotImplementedError

    def start_join_watch(self) -> None:
        raise NotImplementedError

    def joined_at(self) -> Optional[float]:
        """Pacer time the device appeared on the house WiFi, or ``None``."""
        raise NotImplementedError

    def hub_expect(self, token: ProvisioningToken, room: str) -> str:
        """Pre-register serial+room on the hub. Returns the hub's device_id."""
        raise NotImplementedError

    def hub_adopt(self, token: ProvisioningToken, api_key: str) -> Dict[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        pass


@dataclass(frozen=True)
class SimTimings:
    """Modelled durations for the simulated site, in seconds.

    These are **modelled, not measured** -- they are what the flow is designed
    against, and the tool says so on every run. They come from the shape of the
    real operations: an Android WiFi association with a captive-portal probe is
    the better part of twenty seconds, an ESP32-C3 reboot plus DHCP plus mDNS is
    around thirty, and a person choosing a room from a list is fifteen to
    twenty. Change one here and the budget check re-runs against it, which is
    the point: this is where a claim about the install budget can be falsified.
    """

    scan: float = 3.0
    wifi_entry: float = 22.0
    ap_join: float = 18.0
    push: float = 6.0
    device_join: float = 30.0
    room_pick: float = 16.0
    hub_expect: float = 2.0
    hub_adopt: float = 8.0
    verify: float = 4.0


class SimulatedSite(Backend):
    """A real simulated node, provisioned over a modelled radio.

    The device is one of ``sim/``'s virtual nodes, factory-reset so it is in AP
    fallback exactly as a fresh board is (``VirtualDevice.factory_reset`` wipes
    credentials, opens the AP and restarts). Pushing credentials restores its
    radio after :attr:`SimTimings.device_join` seconds of *virtual* time, so the
    room assignment that runs in between genuinely overlaps a device that is
    genuinely not on the network yet.
    """

    label = "simulator (durations modelled, not measured)"

    def __init__(
        self,
        device_type: str,
        *,
        house: str = "default",
        timings: Optional[SimTimings] = None,
        seed: int = 0,
    ) -> None:
        from sim.clock import VirtualClock
        from sim.devices import DEVICE_TYPES
        from sim.esphome_api import APIClient
        from sim.world import World

        self.timings = timings or SimTimings()
        self._APIClient = APIClient
        self.clock = VirtualClock()
        self.world = World.from_house(house, self.clock, seed=seed)
        self.world.start()

        spec = self._device_spec(device_type, house)
        factory = DEVICE_TYPES[device_type]
        self.device = factory("dut", self.world, config=spec)
        self.world.register_device(self.device)
        # A board out of its box has never been told anything. This is the same
        # call the BOOT-button hold makes: credentials wiped, AP open, restarted.
        self.device.factory_reset()

        self._pacer = SimPacer(self.clock)
        self._joined_at: Optional[float] = None
        self._client: Optional[Any] = None
        self._credentials: Optional[Tuple[str, str]] = None
        self.adopted: Dict[str, Dict[str, Any]] = {}

    def _device_spec(self, device_type: str, house: str) -> Dict[str, Any]:
        """A config for this device type, borrowed from the house file.

        Provisioning does not choose a device's configuration -- the house file
        does -- so rather than invent one, take the first block of the right
        type. A house with no device of that type cannot be used to rehearse
        provisioning one, and says so.
        """
        for spec in (self.world.config.get("devices") or {}).values():
            if (spec or {}).get("type") == device_type:
                return dict(spec)
        raise ProvisioningError(
            f"house {house!r} has no {device_type!r} device to rehearse against; "
            f"provisioning a {device_type} needs a house that declares one"
        )

    # ---------------------------------------------------------------- backend

    def pacer(self) -> Pacer:
        return self._pacer

    def model_installer(self, activity: str) -> None:
        cost = {
            "scan": self.timings.scan,
            "wifi_entry": self.timings.wifi_entry,
        }.get(activity)
        if cost is None:  # pragma: no cover - a new activity with no model
            raise ProvisioningError(f"no modelled cost for installer step {activity!r}")
        self._pacer.wait(cost)

    def ap_ssid(self, token: ProvisioningToken) -> str:
        # The firmware's AP SSID is the device_name (base.yaml, `wifi.ap.ssid`).
        return f"veyviz-{token.serial.split('-')[-1]}"

    def join_device_ap(self, ssid: str) -> None:
        if not self.device.ap_fallback_active:
            raise ProvisioningError(
                f"{ssid}: this board is not in AP fallback, so it has already been "
                "provisioned. Factory-reset it (hold BOOT for five seconds) first."
            )
        self._pacer.wait(self.timings.ap_join)

    def push_credentials(self, ssid: str, password: str) -> None:
        if not ssid or not password:
            raise ProvisioningError("refusing to push empty WiFi credentials")
        self._credentials = (ssid, password)
        self._pacer.wait(self.timings.push)

    def start_join_watch(self) -> None:
        """The device reboots and starts associating. Nothing blocks on it."""
        started = self._pacer.monotonic()

        def _joined() -> None:
            self.device.wifi_restore()
            self._joined_at = started + self.timings.device_join

        self.clock.after(self.timings.device_join, _joined, name="device-join")

    def joined_at(self) -> Optional[float]:
        return self._joined_at

    def hub_expect(self, token: ProvisioningToken, room: str) -> str:
        """Record serial -> room on the hub before the device is on the network.

        This is what makes the overlap legal. The hub does not need the device
        to store what room its serial belongs to; it applies the room at
        adoption. If this needed a live device, room assignment would land on
        the critical path and the flow would be thirty seconds longer.
        """
        device_id = f"{token.device_type}.{token.serial.lower()}"
        self.adopted[device_id] = {
            "serial": token.serial,
            "device_type": token.device_type,
            "room": room,
            "state": "expected",
        }
        # room_pick is the installer choosing the room in the app; hub_expect is
        # the call itself. Both are inside this stage because both happen while
        # the device is joining, which is the point of putting it here.
        self._pacer.wait(self.timings.room_pick + self.timings.hub_expect)
        return device_id

    def hub_adopt(self, token: ProvisioningToken, api_key: str) -> Dict[str, Any]:
        """Connect to the node the way the hub does, and check it is the one."""
        self._pacer.wait(self.timings.hub_adopt)
        client = self._APIClient(
            self.device.api, clock=self.clock, encryption_key=api_key or None
        )
        client.connect()
        self._client = client
        self._pacer.wait(self.timings.verify)

        reported = client.state_of("device_type")
        if reported != token.device_type:
            raise DeviceMismatch(
                f"{token.serial}: the label says {token.device_type!r} but the board "
                f"reports {reported!r}. The enclosure is labelled wrong, or the QR "
                "code came off a different box. Do not room this device."
            )
        return {
            "device_type": reported,
            "firmware": client.state_of("veyviz_version"),
            "mac": self.device.api.device_info.mac_address,
            "entities": len(client.entities),
        }

    def close(self) -> None:
        if self._client is not None:
            self._client.disconnect()
        self.world.stop()


# ------------------------------------------------------------------- the flow


def provision_device(
    token: ProvisioningToken,
    backend: Backend,
    site: SiteProfile,
    ledger: TokenLedger,
    outbox: CloudOutbox,
    *,
    key: bytes,
    room: str,
    ask_wifi: Optional[Callable[[], Tuple[str, str]]] = None,
    now: Optional[float] = None,
) -> ProvisionResult:
    """Scan to roomed device, once, inside the budget.

    The order below is the flow, and the two things worth reading it for are
    where the cloud is (nowhere) and where the overlap is (``room`` runs while
    ``join`` is outstanding).
    """
    now = utc_now() if now is None else now
    pacer = backend.pacer()
    t0 = pacer.monotonic()
    stages: List[Stage] = []
    notes: List[str] = []

    def stage(name: str, lane: str, start: float, note: str = "") -> None:
        stages.append(
            Stage(name=name, lane=lane, start=start - t0, end=pacer.monotonic() - t0,
                  note=note)
        )

    # 1. SCAN. Offline: signature, expiry, then the ledger. All three refusals
    #    happen before anything is touched, because the cheapest place to stop a
    #    photographed label is before the installer has walked to the DB.
    mark = pacer.monotonic()
    backend.model_installer("scan")
    token.verify(key, now=now)
    outcome = ledger.claim(token, now=now)
    if outcome.note:
        notes.append(outcome.note)
    stage("scan", "installer", mark, f"{token.serial} verified offline")

    # 2. WIFI CREDENTIALS. Once per site. Device two onwards costs nothing here,
    #    which is most of why a seven-device house fits in the day.
    mark = pacer.monotonic()
    if site.has_wifi:
        stage("wifi", "local", mark, f"reused site SSID {site.wifi_ssid!r}")
    else:
        if ask_wifi is None:
            raise ProvisioningError(
                "this site has no WiFi credentials yet and there is no way to ask "
                "for them. Pass --ssid/--psk, or run interactively."
            )
        ssid, password = ask_wifi()
        backend.model_installer("wifi_entry")
        site.wifi_ssid, site.wifi_password = ssid, password
        site.save()
        stage("wifi", "installer", mark, f"customer entered {ssid!r} (once per site)")

    # 3. DEVICE AP, then the credentials push. This is the only part that needs
    #    the installer to be within a few metres of the board.
    mark = pacer.monotonic()
    ssid = backend.ap_ssid(token)
    backend.join_device_ap(ssid)
    stage("ap_join", "installer", mark, f"phone joined {ssid}")

    mark = pacer.monotonic()
    backend.push_credentials(site.wifi_ssid, site.wifi_password)
    backend.start_join_watch()
    join_started = pacer.monotonic()
    stage("push", "installer", mark, "credentials written; device rebooting")

    # 4. ROOM. Deliberately here and not after the join: the hub keys the room
    #    to the serial off the label, so this needs no device. Everything
    #    between here and the await below is free time bought back.
    mark = pacer.monotonic()
    device_id = backend.hub_expect(token, room)
    stage("room", "installer", mark, f"assigned to {room!r} (device still joining)")

    # 5. AWAIT THE JOIN. Usually already done by now, which is the whole design.
    mark = pacer.monotonic()
    if not pacer.wait_until(lambda: backend.joined_at() is not None, JOIN_TIMEOUT_S):
        raise JoinTimeout(
            f"{token.serial}: the device never joined {site.wifi_ssid!r} in "
            f"{JOIN_TIMEOUT_S:.0f}s. Check the passphrase and the RSSI at the mount "
            "point (install-survey.md §7.1 -- below -75 dBm is a fail, not a retry)."
        )
    joined_at = backend.joined_at() or pacer.monotonic()
    stages.append(
        Stage(
            name="join",
            lane="device",
            start=join_started - t0,
            end=joined_at - t0,
            note="device associated and answering mDNS",
        )
    )
    waited = pacer.monotonic() - mark
    if waited > 0.5:
        stage("await_join", "installer", mark, "waiting on the device")

    # 6. ADOPT. The hub connects over the native API with the site's key and
    #    checks the board is the type the label claims.
    mark = pacer.monotonic()
    info = backend.hub_adopt(token, site.api_key)
    stage("adopt", "hub", mark, f"{info['entities']} entities, fw {info['firmware']}")

    # 7. BURN THE LABEL, then queue the cloud. In that order: the label is spent
    #    the moment the device is adopted and roomed, whether or not anybody
    #    ever has internet again.
    ledger.burn(token, device_id=device_id, room=room, now=now)
    site.devices[device_id] = {
        "serial": token.serial,
        "device_type": token.device_type,
        "room": room,
        "mac": info.get("mac"),
        "firmware": info.get("firmware"),
        "provisioned_at": now,
    }
    if room and room not in site.rooms:
        site.rooms.append(room)
    site.save()

    mark = pacer.monotonic()
    outbox.append(
        "device.provisioned",
        {
            "site_id": site.site_id,
            "hub_id": site.hub_id,
            "device_id": device_id,
            "serial": token.serial,
            "device_type": token.device_type,
            "room": room,
            "mac": info.get("mac"),
            "firmware": info.get("firmware"),
        },
        now=now,
    )
    stage("cloud_queue", "local", mark, "queued; nothing waits on it")

    total = pacer.monotonic() - t0
    notes.append(
        "cloud registration is DEFERRED: this device is adopted, roomed and "
        "working on the LAN now. Run `provision.py cloud-flush` from anywhere "
        "with internet."
    )
    return ProvisionResult(
        serial=token.serial,
        device_type=token.device_type,
        device_id=device_id,
        room=room,
        claim=outcome.kind,
        stages=stages,
        total_s=total,
        cloud_queued=len(outbox.pending()),
        cloud_outbox=outbox.path,
        entities=int(info.get("entities", 0)),
        notes=notes,
    )


# ------------------------------------------------------------------------ CLI


def _default_state_dir() -> Path:
    return Path(os.environ.get("VEYVIZ_PROVISION_DIR", REPO / "tools" / "provisioning"))


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="where the ledger, site profile and cloud outbox live "
        f"(default {_default_state_dir()})",
    )


def _state_paths(args: argparse.Namespace) -> Tuple[Path, Path, Path]:
    root = Path(args.state_dir) if args.state_dir else _default_state_dir()
    return root / "ledger.json", root / "site.json", root / "cloud-outbox.jsonl"


def _cmd_mint(args: argparse.Namespace) -> int:
    key = load_key(args.key, simulator=args.simulator)
    token = ProvisioningToken.mint(
        key,
        device_type=args.type,
        serial=args.serial,
        lifetime_s=args.days * 86400.0,
    )
    print(token.payload())
    print(
        f"# {token.serial}  {token.device_type}  valid to {_iso(token.not_after)}",
        file=sys.stderr,
    )
    return 0


def _cmd_provision(args: argparse.Namespace) -> int:
    ledger_path, site_path, outbox_path = _state_paths(args)
    try:
        token = ProvisioningToken.parse(args.qr)
        key = load_key(args.key, simulator=args.simulator)
        site = SiteProfile.load(site_path)
        if args.site_id:
            site.site_id = args.site_id
        if args.ssid and args.psk:
            site.wifi_ssid, site.wifi_password = args.ssid, args.psk
        if args.api_key:
            site.api_key = args.api_key
        ledger = TokenLedger(ledger_path)
        outbox = CloudOutbox(outbox_path)

        if not args.simulator:
            raise ProvisioningError(
                "only --simulator is implemented in this phase. A live backend "
                "subclasses Backend: join the device AP, POST the credentials to "
                "the captive portal at 192.168.4.1, watch for <device_name>.local, "
                "and adopt with aioesphomeapi. Everything above that seam -- "
                "tokens, ledger, ordering, budget -- is already exercised here."
            )
        backend: Backend = SimulatedSite(token.device_type, house=args.house)

        def ask_wifi() -> Tuple[str, str]:
            if args.ssid and args.psk:
                return args.ssid, args.psk
            try:
                return (
                    input("  customer's 2.4 GHz SSID: ").strip(),
                    input("  passphrase: ").strip(),
                )
            except EOFError:
                # No terminal: a scripted run, a container, or a CI job. A
                # traceback here reads as a broken tool rather than as a missing
                # argument, and the argument it is missing is the one thing on
                # this run that nothing else can supply.
                raise ProvisioningError(
                    "the site profile has no WiFi credentials yet and there is no "
                    "terminal to ask for them. Pass --ssid and --psk: they are "
                    "stored in the site profile at "
                    f"{site.path} and reused for every later device on this site."
                ) from None

        print(f"provision: backend = {backend.label}")
        try:
            result = provision_device(
                token,
                backend,
                site,
                ledger,
                outbox,
                key=key,
                room=args.room,
                ask_wifi=ask_wifi,
            )
        finally:
            backend.close()
    except ProvisioningError as exc:
        print(f"provision: REFUSED\n  {exc}", file=sys.stderr)
        return 2

    print(result.report())
    return 0 if result.within_budget else 1


def _cmd_ledger(args: argparse.Namespace) -> int:
    ledger_path, _site, _outbox = _state_paths(args)
    ledger = TokenLedger(ledger_path)
    if not ledger.entries:
        print(f"ledger: empty ({ledger.path})")
        return 0
    print(f"ledger: {len(ledger.entries)} label(s) in {ledger.path}")
    for fingerprint, record in sorted(
        ledger.entries.items(), key=lambda kv: kv[1].get("serial", "")
    ):
        when = record.get("burned_at") or record.get("claimed_at") or 0
        print(
            f"  {record.get('serial', '?'):<24} {record.get('state', '?'):<8} "
            f"{record.get('room', '-'):<10} {_iso(when)}  {fingerprint[:12]}"
        )
    return 0


def _cmd_cloud_flush(args: argparse.Namespace) -> int:
    _ledger, _site, outbox_path = _state_paths(args)
    outbox = CloudOutbox(outbox_path)
    pending = outbox.pending()
    if not pending:
        print(f"cloud-flush: nothing queued ({outbox.path})")
        return 0
    if not args.simulator:
        print(
            f"cloud-flush: {len(pending)} item(s) queued in {outbox.path}. A live "
            "sender posts each to POST /v1/fleet/devices; only --simulator is "
            "implemented in this phase.",
            file=sys.stderr,
        )
        return 2
    delivered: List[str] = []

    def send(item: Dict[str, Any]) -> None:
        delivered.append(item["kind"])

    sent, left = outbox.flush(send)
    print(f"cloud-flush: delivered {sent}, {left} still queued")
    return 0 if left == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="provision.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    mint = sub.add_parser("mint", help="sign a QR label (factory / bench)")
    mint.add_argument("--type", required=True, choices=list(KNOWN_DEVICE_TYPES))
    mint.add_argument("--serial", required=True)
    mint.add_argument("--days", type=float, default=90.0)
    mint.add_argument("--key")
    mint.add_argument("--simulator", action="store_true")
    mint.set_defaults(func=_cmd_mint)

    run = sub.add_parser("provision", help="provision one device from a scanned label")
    run.add_argument("--qr", required=True, help="the scanned payload")
    run.add_argument("--room", required=True, help="room this device serves")
    run.add_argument("--ssid", help="site SSID (stored in the site profile)")
    run.add_argument("--psk", help="site passphrase (stored 0600)")
    run.add_argument("--api-key", help="the site's ESPHome API encryption key")
    run.add_argument("--site-id", default="")
    run.add_argument("--house", default="default", help="simulator house to rehearse in")
    run.add_argument("--key", help="fleet provisioning key")
    run.add_argument("--simulator", action="store_true")
    _add_state_args(run)
    run.set_defaults(func=_cmd_provision)

    show = sub.add_parser("ledger", help="what labels this tool has seen")
    _add_state_args(show)
    show.set_defaults(func=_cmd_ledger)

    flush = sub.add_parser("cloud-flush", help="deliver the deferred cloud queue")
    flush.add_argument("--simulator", action="store_true")
    _add_state_args(flush)
    flush.set_defaults(func=_cmd_cloud_flush)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ProvisioningError as exc:
        print(f"provision: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
