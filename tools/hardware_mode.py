#!/usr/bin/env python3
"""The simulated-to-real switch, and the preflight that has to pass before it.

WHAT THE SWITCH ACTUALLY IS
---------------------------
Nothing in this repository decides between a simulated house and a real one by
branching on a flag in a source file. The seam was already there, built in Phase
1 and used by every scenario since:

    hub/veyviz_agent/agent.py   VeyvizAgent.attach(world, clients)
    sim/harness.py              Harness._connect_clients() -> {name: APIClient}

The agent is *handed* a client per device and cannot tell where they came from.
Under the harness those clients are :class:`sim.esphome_api.APIClient` objects
wrapping an in-process ``APIServer``. On a site they are
:class:`RealDeviceClient` objects below, wrapping an ``aioesphomeapi`` connection
to an ESP32-C3 on the LAN. Both present the same eleven methods, and the hub
holds neither class' name anywhere.

So the switch is: **which factory fills that dictionary.** This file makes that
one decision, reads it from configuration, and refuses to let it be made any
other way. ``make hardware`` runs

    tools/hardware_mode.py enable

which writes ``transport: real`` into the site file and then runs the preflight
below. No file under ``sim/``, ``hub/``, ``cloud/`` or ``firmware/`` is touched
by that, and ``check_switch_is_config_only`` proves it rather than asserting it:
it fingerprints every source file, builds the device plan both ways, and
fingerprints again.

WHERE THE MODE COMES FROM, IN ORDER
-----------------------------------
1. ``--mode`` on the command line -- for one run, never persisted.
2. ``VEYVIZ_TRANSPORT`` in the environment -- for a container or a CI job.
3. ``transport:`` in the site file (``deploy/site.yaml``, or
   ``VEYVIZ_SITE_CONFIG``) -- what ``enable`` and ``disable`` write. This is the
   per-install answer and the one that survives a reboot.
4. ``hub.transport:`` in the install survey -- for a site that would rather keep
   one document.
5. Nothing said: **simulated**. A tool that guessed "real" would try to command
   a house on the strength of a missing file.

Every command prints which of those won, because "why is it still in simulation"
is otherwise a twenty-minute question.

WHAT THIS TOOL CAN AND CANNOT PROVE
-----------------------------------
It cannot prove that real mode works. That needs seven flashed boards, a router
and a house, and no amount of Python substitutes for one. What it refuses to do
is *pretend*: there is no mock device in here that answers on port 6053 so the
run can print a green line.

What it does prove, on a laptop with no hardware attached:

* the configuration selects the real transport, and the hub is built with it;
* flipping the mode changes no source file (fingerprinted, both directions);
* every entity name the hub's commissioned config refers to is a name a node of
  that type actually publishes -- checked against the compiled ESPHome config
  when the toolchain is present, and against the simulator's manifest otherwise,
  which ``tools/entity_diff.py`` separately proves are the same set;
* the API encryption key resolves, is not the template one printed in the repo,
  and is the same key on the hub side as in the firmware, because both read it
  from the same file;
* every survey device binds to exactly one firmware config and one node
  hostname.

And on a site, with the boards up, it adds the one check that needs them: each
node answers on tcp/6053. A node that does not is named -- device, node
hostname, address, and which of "does not resolve", "refused" and "timed out"
happened -- because at 11pm on a ladder the useful output is *which box*.

Usage:
    tools/hardware_mode.py status                # what mode, from where
    tools/hardware_mode.py check                 # preflight, current mode
    tools/hardware_mode.py check --mode real     # preflight as if real
    tools/hardware_mode.py enable                # write real, then preflight
    tools/hardware_mode.py disable               # back to simulated
    tools/hardware_mode.py devices               # the binding table
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
HUB_DIR = REPO / "hub"
if str(HUB_DIR) not in sys.path:
    sys.path.insert(0, str(HUB_DIR))

from sim.esphome_api import UNAVAILABLE, EntityKind  # noqa: E402

__all__ = [
    "SIMULATED",
    "REAL",
    "MODES",
    "HardwareModeError",
    "ModeChoice",
    "NodeBinding",
    "DevicePlan",
    "Reference",
    "CheckResult",
    "Report",
    "RealDeviceClient",
    "resolve_mode",
    "site_file_path",
    "load_site_file",
    "write_mode",
    "firmware_nodes",
    "bind_devices",
    "entity_references",
    "manifest_for",
    "plan",
    "build_clients",
    "source_fingerprint",
    "preflight",
    "main",
]

SIMULATED = "simulated"
REAL = "real"
MODES = (SIMULATED, REAL)

#: The ESPHome native API's port. Fixed in ``firmware/packages/base.yaml`` by
#: not overriding it, which is the right way to leave a default alone.
API_PORT = 6053

#: Where ``enable`` writes. Not under ``sim/`` or ``hub/`` on purpose: this file
#: is per-install data, the same class of thing as ``firmware/secrets.yaml``,
#: and a mode that lived in a tracked source file would make the switch a diff.
DEFAULT_SITE_FILE = REPO / "deploy" / "site.yaml"

#: Read in this order, exactly as ``tools/flash.sh`` does -- because the hub and
#: the node have to end up holding the *same* key, and the only way to guarantee
#: that is for both to read the same file rather than two copies of it.
SECRETS_FILES = (
    REPO / "firmware" / "packages" / "secrets.yaml",
    REPO / "firmware" / "devices" / "secrets.yaml",
)
SECRETS_EXAMPLE = REPO / "firmware" / "secrets.example.yaml"

FIRMWARE_DEVICES = REPO / "firmware" / "devices"
HOUSES_DIR = REPO / "sim" / "world" / "houses"

#: Trees whose contents must be byte-identical in both modes. The fingerprint
#: over these is the evidence for the deliverable "no source file changes".
SOURCE_ROOTS = ("sim", "hub", "tools", "cloud", "firmware/packages", "firmware/devices")
SOURCE_SUFFIXES = (".py", ".sh", ".yaml")
#: Not source. secrets.yaml is a credential file that differs per install, and
#: hashing it would put a house's key into a fingerprint printed on a terminal.
SOURCE_EXCLUDED_NAMES = {"secrets.yaml"}

#: Config keys whose string value is ``device.object_id``.
ENTITY_REF_KEYS = ("target", "hold_entity", "level_key")
#: ...plus anything named ``*_entity``.
ENTITY_REF_SUFFIX = "_entity"
#: Config keys whose string value is a bare device name.
DEVICE_REF_KEYS = ("device", "blaster_device")
#: ``energy.main_circuit`` names a *circuit*, not an entity: the module
#: discovers ``<circuit>_current`` at attach and hangs the rest off that prefix.
#: If the current entity is missing the circuit is never discovered at all, so
#: that is the one this expands to.
CIRCUIT_REF_KEYS = ("main_circuit",)
CIRCUIT_REQUIRED_SUFFIXES = ("_current",)


class HardwareModeError(RuntimeError):
    """Something an installer has to fix, phrased for the person on the ladder.

    Raised rather than allowed to become a traceback: every call site in
    :func:`main` catches it and prints one line. A stack trace tells an
    installer that the tool is broken, when what is broken is a hostname.
    """


# --------------------------------------------------------------------- mode


@dataclass(frozen=True)
class ModeChoice:
    """Which transport is selected, and what selected it."""

    mode: str
    source: str
    detail: str = ""

    def __str__(self) -> str:
        where = f"{self.source}" + (f" ({self.detail})" if self.detail else "")
        return f"{self.mode} (from {where})"


def site_file_path(path: Optional[Path] = None) -> Path:
    """The site file this run reads and writes."""
    if path is not None:
        return Path(path)
    from_env = os.environ.get("VEYVIZ_SITE_CONFIG")
    return Path(from_env) if from_env else DEFAULT_SITE_FILE


def load_site_file(path: Optional[Path] = None) -> Dict[str, Any]:
    """The site file as a mapping. A missing file is an empty one, not an error.

    An install that has never been switched has no site file, and that state has
    a correct answer -- simulated -- rather than a failure.
    """
    resolved = site_file_path(path)
    if not resolved.exists():
        return {}
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise HardwareModeError(f"cannot read the site file {resolved}: {exc}") from None
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise HardwareModeError(
            f"{resolved}: the site file must be a mapping with a 'transport:' key"
        )
    return dict(raw)


def _validate_mode(mode: str, where: str) -> str:
    text = str(mode).strip().lower()
    if text not in MODES:
        raise HardwareModeError(
            f"{where}: transport {mode!r} is not one of {list(MODES)}. "
            "There are two transports and no third state; a typo here would "
            "otherwise decide a house's mode by falling through to a default."
        )
    return text


def resolve_mode(
    *,
    mode: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    site: Optional[Mapping[str, Any]] = None,
    survey: Optional[Mapping[str, Any]] = None,
    site_path: Optional[Path] = None,
) -> ModeChoice:
    """Decide the transport, and record which source decided it.

    Args:
        mode: ``--mode`` from the command line, or None.
        env: the environment. Defaults to the real one.
        site: an already-loaded site file, or None to skip that source.
        survey: the install survey, whose ``hub.transport`` is consulted last.
        site_path: only for the message, so the printed source is a real path.

    Returns:
        The :class:`ModeChoice`. Precedence is CLI, environment, site file,
        survey, then simulated -- see the module docstring for why the default
        is the harmless one.
    """
    environment = os.environ if env is None else env
    if mode is not None:
        return ModeChoice(_validate_mode(mode, "--mode"), "--mode")
    from_env = environment.get("VEYVIZ_TRANSPORT")
    if from_env:
        return ModeChoice(_validate_mode(from_env, "VEYVIZ_TRANSPORT"), "VEYVIZ_TRANSPORT")
    if site is not None and site.get("transport") is not None:
        shown = site_file_path(site_path)
        try:
            shown = shown.relative_to(REPO)
        except ValueError:
            pass
        return ModeChoice(_validate_mode(site["transport"], str(shown)), str(shown))
    if survey is not None:
        hub = survey.get("hub")
        if isinstance(hub, Mapping) and hub.get("transport") is not None:
            return ModeChoice(
                _validate_mode(hub["transport"], "the survey's hub.transport"),
                "the survey",
                "hub.transport",
            )
    return ModeChoice(SIMULATED, "the default", "nothing selected a transport")


def write_mode(mode: str, path: Optional[Path] = None) -> Tuple[Path, str]:
    """Persist the transport into the site file, creating it if need be.

    Returns:
        ``(path written, previous mode or "" if the key was absent)``.

    The file is rewritten rather than patched in place, and every other key it
    holds is preserved: an installer's ``nodes:`` addresses must survive a
    ``disable`` and a later ``enable``, or the second commissioning is a retype.
    """
    mode = _validate_mode(mode, "write_mode")
    resolved = site_file_path(path)
    existing = load_site_file(resolved)
    previous = str(existing.get("transport") or "")
    existing["transport"] = mode
    resolved.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Veyviz site file -- per-install, not source.\n"
        "#\n"
        "# transport: which client the hub is handed for every device.\n"
        "#   simulated  in-process virtual nodes (sim/harness.py)\n"
        "#   real       ESPHome native API to the boards on this LAN\n"
        "# Written by tools/hardware_mode.py; safe to edit by hand.\n"
        "#\n"
        "# nodes: per-device address overrides, for a site where mDNS is not\n"
        "# reliable and the router hands out reservations instead:\n"
        "#   nodes:\n"
        "#     sw_living: {address: 192.168.1.41}\n"
    )
    body = yaml.safe_dump(existing, sort_keys=True, default_flow_style=False)
    resolved.write_text(header + body, encoding="utf-8")
    return resolved, previous


# ----------------------------------------------------------------- bindings


@dataclass(frozen=True)
class NodeBinding:
    """One survey device, tied to one firmware config and one node on the LAN."""

    device: str
    device_type: str
    firmware: str
    node: str
    address: str
    port: int = API_PORT

    @property
    def endpoint(self) -> str:
        return f"{self.address}:{self.port}"


def _firmware_loader() -> Any:
    """A YAML loader that survives ESPHome's ``!include`` and ``!secret``.

    ``tools/entity_diff.py`` already owns one, and this borrows it rather than
    growing a second: a device file that parses in one tool and not the other is
    a difference nobody would look for. All this file wants out of it is
    ``substitutions.device_name``; the tags collapse to their scalars and are
    ignored.
    """
    tools_dir = str(REPO / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from entity_diff import _TagTolerantLoader  # noqa: PLC0415

    return _TagTolerantLoader


def firmware_nodes() -> Dict[str, str]:
    """``firmware stem -> the node's ESPHome name``, read from the device files.

    Read rather than derived. ``tools/flash.sh`` takes the same value out of the
    *validated* config for the same reason: the file name and the node name are
    allowed to differ, and a hostname guessed from a filename is a connection to
    whichever board happens to answer.
    """
    out: Dict[str, str] = {}
    if not FIRMWARE_DEVICES.is_dir():
        return out
    loader = _firmware_loader()
    for path in sorted(FIRMWARE_DEVICES.glob("*.yaml")):
        if path.name in SOURCE_EXCLUDED_NAMES:
            continue
        try:
            raw = yaml.load(path.read_text(encoding="utf-8"), Loader=loader) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise HardwareModeError(f"cannot read {path.name}: {exc}") from None
        name = ""
        if isinstance(raw, Mapping):
            substitutions = raw.get("substitutions")
            if isinstance(substitutions, Mapping):
                name = str(substitutions.get("device_name") or "")
        if not name:
            raise HardwareModeError(
                f"firmware/devices/{path.name} declares no substitutions.device_name, "
                "so there is no hostname to connect to. Every device file sets one; "
                "see firmware/devices/sw-living.yaml."
            )
        out[path.stem] = name
    return out


def _device_types() -> Dict[str, str]:
    """``firmware stem -> simulator device_type``, from the entity differ's map.

    Imported rather than restated. That map is what ``tools/entity_diff.py``
    diffs against the simulator and what ``tools/lint_firmware.py`` fails the
    build over; a second copy here would be a second thing to forget.
    """
    tools_dir = str(REPO / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from entity_diff import DEVICE_TYPE_OF  # noqa: PLC0415

    return dict(DEVICE_TYPE_OF)


def bind_devices(
    house: Mapping[str, Any],
    *,
    site: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[NodeBinding], List[str]]:
    """Tie every device in the survey to a firmware config and an address.

    Args:
        house: the install survey.
        site: the site file, whose ``nodes:`` section may override an address
            per device -- for a house whose router hands out reservations and
            whose mDNS is unreliable, which is most houses with a mesh.

    Returns:
        ``(bindings, problems)``. A problem is a sentence naming the device;
        callers turn them into failures rather than exceptions, so one unmapped
        node does not hide the other six.
    """
    nodes = firmware_nodes()
    types = _device_types()
    overrides = {}
    if site:
        raw = site.get("nodes")
        if isinstance(raw, Mapping):
            overrides = {str(k): v for k, v in raw.items()}
    survey_nodes = {}
    hub_section = house.get("hub")
    if isinstance(hub_section, Mapping) and isinstance(hub_section.get("nodes"), Mapping):
        survey_nodes = {str(k): v for k, v in hub_section["nodes"].items()}

    bindings: List[NodeBinding] = []
    problems: List[str] = []
    devices = house.get("devices")
    if not isinstance(devices, Mapping) or not devices:
        return bindings, ["the survey declares no devices, so there is nothing to bind"]

    for name, spec in devices.items():
        name = str(name)
        spec = dict(spec) if isinstance(spec, Mapping) else {}
        device_type = str(spec.get("type") or "")
        candidates = sorted(stem for stem, kind in types.items() if kind == device_type)
        present = [stem for stem in candidates if (FIRMWARE_DEVICES / f"{stem}.yaml").exists()]
        exact = name.replace("_", "-")
        if exact in present:
            stem = exact
        elif len(present) == 1:
            stem = present[0]
        elif not present:
            problems.append(
                f"{name}: the survey calls it a {device_type!r} and there is no "
                f"firmware config for that type in firmware/devices/. "
                f"Known types: {sorted(set(types.values()))}."
            )
            continue
        else:
            problems.append(
                f"{name}: {len(present)} firmware configs are {device_type!r} "
                f"({', '.join(present)}) and none is named {exact!r}. Rename the "
                f"survey device to match one, or name it in the site file's nodes: "
                f"section as {name}: {{firmware: <stem>}}."
            )
            continue

        override = overrides.get(name) or survey_nodes.get(name) or {}
        if isinstance(override, str):
            override = {"address": override}
        if not isinstance(override, Mapping):
            problems.append(
                f"{name}: the site file's nodes.{name} is a "
                f"{type(override).__name__}; it wants an address string or a "
                "mapping with an address: key"
            )
            continue
        if override.get("firmware"):
            stem = str(override["firmware"])
            if not (FIRMWARE_DEVICES / f"{stem}.yaml").exists():
                problems.append(
                    f"{name}: nodes.{name}.firmware names {stem!r}, and there is "
                    f"no firmware/devices/{stem}.yaml"
                )
                continue
        node = nodes.get(stem, "")
        if not node:
            problems.append(f"{name}: firmware/devices/{stem}.yaml has no device_name")
            continue
        # mDNS by default, because that is what the node advertises and what
        # tools/flash.sh targets for OTA. An address override is for the site
        # where mDNS does not cross the mesh.
        address = str(override.get("address") or f"{node}.local")
        port = int(override.get("port") or API_PORT)
        bindings.append(
            NodeBinding(
                device=name,
                device_type=device_type,
                firmware=stem,
                node=node,
                address=address,
                port=port,
            )
        )
    return bindings, problems


# -------------------------------------------------------------- expectations


@dataclass(frozen=True)
class Reference:
    """One entity name the hub's commissioned config depends on."""

    device: str
    object_id: str
    where: str
    #: A hold on a load nobody automates is never read, so a missing one is a
    #: warning rather than a failure -- and becomes a failure the day the survey
    #: adds that load to ``rules.automate``.
    advisory: bool = False

    @property
    def key(self) -> str:
        return f"{self.device}.{self.object_id}"


def _walk(node: Any, path: str, out: List[Tuple[str, str, str]]) -> None:
    """Collect ``(kind, value, where)`` for every reference-shaped leaf."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            key = str(key)
            here = f"{path}.{key}" if path else key
            if isinstance(value, str) and value:
                if key in DEVICE_REF_KEYS:
                    out.append(("device", value, here))
                elif key in CIRCUIT_REF_KEYS:
                    out.append(("circuit", value, here))
                elif key in ENTITY_REF_KEYS or key.endswith(ENTITY_REF_SUFFIX):
                    out.append(("entity", value, here))
            else:
                _walk(value, here, out)
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            _walk(item, f"{path}[{index}]", out)


def entity_references(config: Mapping[str, Any]) -> Tuple[List[Reference], List[str]]:
    """Every ``device.entity`` the commissioned hub will try to read or command.

    Args:
        config: the output of ``veyviz_agent.site.site_config`` -- the hub's own
            view of the house, not the survey.

    Returns:
        ``(references, device-only references)``. The second list is the bare
        device names the config mentions (a presence zone's node, a climate
        unit's IR blaster), which have to be devices in the house even though
        they are not entities.
    """
    found: List[Tuple[str, str, str]] = []
    _walk(config, "", found)

    automated = set()
    rules = config.get("rules")
    if isinstance(rules, Mapping):
        automated = {str(load) for load in (rules.get("automate") or [])}
    # ``loads.<load>.hold_entity`` -- the load's name is the second path element.
    def _hold_is_live(where: str) -> bool:
        parts = where.split(".")
        return not (len(parts) >= 3 and parts[0] == "loads" and parts[1] not in automated)

    references: List[Reference] = []
    devices: List[str] = []
    seen: Set[Tuple[str, str]] = set()
    for kind, value, where in found:
        if kind == "device":
            devices.append(value)
            continue
        device, _, object_id = value.partition(".")
        if not object_id:
            continue
        suffixes = ("",) if kind == "entity" else CIRCUIT_REQUIRED_SUFFIXES
        for suffix in suffixes:
            name = f"{object_id}{suffix}"
            if (device, name) in seen:
                continue
            seen.add((device, name))
            advisory = where.endswith("hold_entity") and not _hold_is_live(where)
            references.append(Reference(device, name, where, advisory))
    return references, sorted(set(devices))


def manifest_for(device_type: str, *, source: str = "simulator") -> Set[str]:
    """Every object_id a device of this type publishes on the API.

    Args:
        device_type: the simulator's name for the type (``switch4``, ``gate``).
        source: ``"simulator"`` for the virtual device's manifest, ``"firmware"``
            to compile the real ESPHome config and read its entity list.

    ``tools/entity_diff.py`` proves those two sets are identical, and ``make
    check`` runs it; this tool can therefore use the fast one by default and the
    authoritative one on demand. Both come from that module rather than from a
    second implementation here.
    """
    tools_dir = str(REPO / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import entity_diff  # noqa: PLC0415

    if source == "simulator":
        try:
            return {oid for _kind, oid in entity_diff.sim_entities(device_type)}
        except entity_diff.DiffError as exc:
            raise HardwareModeError(str(exc)) from None
    if source == "firmware":
        stems = [s for s, t in entity_diff.DEVICE_TYPE_OF.items() if t == device_type]
        for stem in sorted(stems):
            path = FIRMWARE_DEVICES / f"{stem}.yaml"
            if not path.exists():
                continue
            try:
                return {oid for _kind, oid in entity_diff.esphome_entities(path)}
            except entity_diff.DiffError as exc:
                raise HardwareModeError(str(exc)) from None
        raise HardwareModeError(
            f"no firmware config for device type {device_type!r} in firmware/devices/"
        )
    raise HardwareModeError(f"unknown manifest source {source!r}")


# ------------------------------------------------------------- credentials


@dataclass(frozen=True)
class Credential:
    """The API encryption key, resolved -- never its value."""

    source: str
    fingerprint: str
    template: bool
    valid_length: bool

    @property
    def usable(self) -> bool:
        return self.valid_length and not self.template


def _template_values() -> Set[str]:
    """Whatever ``firmware/secrets.example.yaml`` ships as placeholders.

    Read from the example file rather than hardcoded, so a change to the example
    cannot leave this check quietly matching a string nobody uses any more.
    """
    if not SECRETS_EXAMPLE.exists():
        return set()
    try:
        raw = yaml.safe_load(SECRETS_EXAMPLE.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return set()
    return {str(v) for v in raw.values() if isinstance(v, (str, int, float))}


def resolve_credential(env: Optional[Mapping[str, str]] = None) -> Optional[Credential]:
    """The API key the hub must present, from the environment or the firmware's
    own secrets file.

    Returns None when there is no key anywhere, which is a failure the caller
    reports rather than an exception -- an installer who has not copied
    ``secrets.example.yaml`` yet needs the rest of the preflight to still run.
    """
    environment = os.environ if env is None else env
    key = environment.get("VEYVIZ_API_KEY")
    source = "VEYVIZ_API_KEY"
    if not key:
        for path in SECRETS_FILES:
            if not path.exists():
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                raise HardwareModeError(f"cannot read {path}: {exc}") from None
            if isinstance(raw, Mapping) and raw.get("api_encryption_key"):
                key = str(raw["api_encryption_key"])
                try:
                    source = str(path.relative_to(REPO))
                except ValueError:
                    source = str(path)
                break
    if not key:
        return None
    valid = False
    try:
        valid = len(base64.b64decode(key, validate=True)) == 32
    except Exception:  # noqa: BLE001 - any decode failure means "not a key"
        valid = False
    return Credential(
        source=source,
        # Enough to compare two machines' keys over the phone; not enough to be
        # one. The key itself never reaches stdout or a CI log.
        fingerprint=hashlib.sha256(key.encode()).hexdigest()[:12],
        template=key in _template_values(),
        valid_length=valid,
    )


# ---------------------------------------------------------------- transports


class RealDeviceClient:
    """One ESPHome native-API connection, wearing the harness client's surface.

    This is the entire real-mode transport. Everything above it -- every module
    in ``hub/veyviz_agent`` -- is the code the simulator has been exercising
    since Phase 1, unchanged and unaware.

    It presents exactly what :class:`sim.esphome_api.APIClient` presents and
    nothing more: ``connect``, ``disconnect``, ``connected``, ``list_entities``,
    ``on_state``, ``on_connection_change``, ``state_of``, ``send_command``,
    ``switch_command``, ``execute_service``, ``states``. That list is not a
    coincidence; ``VeyvizAgent`` calls every one of them and no other.

    THE PARTS THAT MATTER, AND WHY THEY ARE COPIED RATHER THAN INVENTED
    -------------------------------------------------------------------
    * **A drop invalidates the cache.** ``_on_disconnect`` sets every entity to
      ``UNAVAILABLE`` -- the same sentinel object the simulated client uses, not
      a second one that would compare unequal. From the hub's side a radio drop
      and a power loss are indistinguishable, and the difference decides whether
      it believes a 3 kW element is drawing current. Rule 3 holds on this side
      of the wire too.
    * **A missing state is UNAVAILABLE, not zero.** ESPHome signals an invalid
      reading with a NaN and ``missing_state``; that arrives here as the
      sentinel, exactly as :meth:`sim.esphome_api.Entity.publish` produces it.
    * **``expected_name``.** The connection refuses a board whose name is not
      the one this binding asked for. DHCP reassigns; ``.local`` names collide
      after a factory reset. ``tools/flash.sh`` refuses to guess a flash target
      for the same reason, and commanding the wrong relay is worse than flashing
      one.

    NOT PROVEN. This class has never spoken to an ESP32. Its translation layer
    is exercised by ``tools/tests/test_hardware_mode.py`` against a stand-in for
    ``aioesphomeapi``; the wire protocol underneath is aioesphomeapi's own, the
    same library Home Assistant uses, and nothing here tests that. First contact
    with hardware is a commissioning step, not a test run -- see
    ``docs/hardware-switch.md`` §6.
    """

    #: Domain -> the aioesphomeapi call that commands it. Keyed by entity kind
    #: because the API is keyed by entity kind: there is no generic "set state".
    _COMMANDS: Dict[str, str] = {
        EntityKind.SWITCH.value: "switch_command",
        EntityKind.LIGHT.value: "light_command",
        EntityKind.BUTTON.value: "button_command",
        EntityKind.NUMBER.value: "number_command",
        EntityKind.SELECT.value: "select_command",
        EntityKind.CLIMATE.value: "climate_command",
        EntityKind.LOCK.value: "lock_command",
        EntityKind.COVER.value: "cover_command",
        EntityKind.VALVE.value: "valve_command",
    }

    def __init__(
        self,
        binding: NodeBinding,
        *,
        encryption_key: Optional[str] = None,
        clock: Any = None,
        connect_timeout: float = 30.0,
        api_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        """
        Args:
            binding: which device this is, and where it lives.
            encryption_key: the site's noise PSK. The same value the firmware
                holds; see :func:`resolve_credential`.
            clock: accepted for parity with the simulated client's signature and
                unused -- retries are aioesphomeapi's ``ReconnectLogic``, which
                runs on this object's own event loop and never touches the hub's.
            connect_timeout: how long :meth:`connect` waits before saying which
                node did not answer.
            api_factory: substitute for ``aioesphomeapi.APIClient``. Only the
                tests pass one; production leaves it None so the real library is
                imported, and imported lazily so a laptop without it can still
                run every other check in this file.
        """
        self.binding = binding
        self.encryption_key = encryption_key
        self.clock = clock
        self.connect_timeout = float(connect_timeout)
        self._api_factory = api_factory

        self.states: Dict[str, Any] = {}
        self.entities: List[Dict[str, Any]] = []
        self.connect_count = 0
        self.drop_count = 0
        self.last_drop_reason: Optional[str] = None

        self._listeners: List[Callable[[Any], None]] = []
        self._connect_listeners: List[Callable[[Any], None]] = []
        self._by_key: Dict[int, Tuple[str, str]] = {}
        self._by_object_id: Dict[str, Tuple[int, str]] = {}
        self._connected = False
        self._client: Any = None
        self._loop: Any = None
        self._thread: Any = None
        self._reconnect: Any = None

    # ------------------------------------------------------------- lifecycle

    @property
    def connected(self) -> bool:
        return self._connected

    def connect(self, *, subscribe: bool = True) -> None:
        """Bring the connection up, or say which node did not answer.

        Blocking, on purpose. The hub's ``attach`` is synchronous and a
        half-connected device set is worse than a named failure: a module that
        starts against a node that never enumerated will spend the evening
        reading UNAVAILABLE and reporting a house that is fine as broken.
        """
        import asyncio  # noqa: PLC0415 - only real mode pays for this

        api_client = self._build_api_client()
        loop = asyncio.new_event_loop()
        self._loop = loop

        import threading  # noqa: PLC0415

        self._thread = threading.Thread(
            target=loop.run_forever, name=f"veyviz-api-{self.binding.device}", daemon=True
        )
        self._thread.start()

        async def _up() -> None:
            await api_client.connect(login=True, on_stop=self._async_on_stop)
            entities, _services = await api_client.list_entities_services()
            self._adopt(entities)
            if subscribe:
                api_client.subscribe_states(self._on_api_state)

        future = asyncio.run_coroutine_threadsafe(_up(), loop)
        try:
            future.result(timeout=self.connect_timeout)
        except Exception as exc:  # noqa: BLE001 - every failure is one message
            self._shutdown_loop()
            raise HardwareModeError(
                f"{self.binding.device} ({self.binding.node} at "
                f"{self.binding.endpoint}): {_short(exc)}"
            ) from None
        self._client = api_client
        self._connected = True
        self.connect_count += 1
        self._announce(True)

    def enable_auto_reconnect(self) -> None:
        """Retry after a drop, with aioesphomeapi's own backoff.

        Its ``ReconnectLogic`` is what Home Assistant uses, including the
        zeroconf re-resolution a node that came back on a new address needs.
        Reimplementing the timing here would give the field a backoff nobody
        else has ever run.
        """
        if self._client is None or self._loop is None or self._reconnect is not None:
            return
        import asyncio  # noqa: PLC0415

        from aioesphomeapi import ReconnectLogic  # noqa: PLC0415

        async def _on_connect() -> None:
            entities, _services = await self._client.list_entities_services()
            self._adopt(entities)
            self._client.subscribe_states(self._on_api_state)
            self._connected = True
            self.connect_count += 1
            self._announce(True)

        async def _on_disconnect(expected: bool) -> None:
            self._on_dropped("expected disconnect" if expected else "connection lost")

        self._reconnect = ReconnectLogic(
            client=self._client,
            on_connect=_on_connect,
            on_disconnect=_on_disconnect,
            name=self.binding.node,
        )
        asyncio.run_coroutine_threadsafe(self._reconnect.start(), self._loop)

    def disconnect(self) -> None:
        """Stop cleanly. Must leave the device running -- it is a supported state."""
        import asyncio  # noqa: PLC0415

        if self._client is not None and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    self._client.disconnect(), self._loop
                ).result(timeout=self.connect_timeout)
            except Exception:  # noqa: BLE001 - going away regardless
                pass
        self._connected = False
        self._announce(False)
        self._shutdown_loop()

    def _build_api_client(self) -> Any:
        factory = self._api_factory
        if factory is None:
            try:
                from aioesphomeapi import APIClient  # noqa: PLC0415
            except ImportError:
                raise HardwareModeError(
                    "real mode needs aioesphomeapi, and it is not importable by "
                    f"{sys.executable}.\n"
                    "  Install it with:  python3 -m pip install aioesphomeapi\n"
                    "  (it is the library Home Assistant's ESPHome integration "
                    "uses; the copy inside .venv-esphome belongs to the compiler "
                    "toolchain and is not on the hub's path)"
                ) from None
            factory = APIClient
        return factory(
            self.binding.address,
            self.binding.port,
            None,
            noise_psk=self.encryption_key,
            expected_name=self.binding.node,
            client_info="veyviz-hub",
        )

    def _shutdown_loop(self) -> None:
        loop, self._loop = self._loop, None
        thread, self._thread = self._thread, None
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=5.0)
        if loop is not None:
            loop.close()

    async def _async_on_stop(self, expected: bool) -> None:
        self._on_dropped("expected disconnect" if expected else "connection lost")

    # -------------------------------------------------------------- discovery

    def list_entities(self) -> List[Dict[str, Any]]:
        """Discovery payload, in the shape ``VeyvizAgent._bind`` reads."""
        return list(self.entities)

    def subscribe_states(self) -> None:
        if self._client is not None:
            self._client.subscribe_states(self._on_api_state)

    def on_state(self, callback: Callable[[Any], None]) -> None:
        self._listeners.append(callback)

    def on_connection_change(self, callback: Callable[[Any], None]) -> None:
        self._connect_listeners.append(callback)

    def state_of(self, object_id: str) -> Any:
        """Last state seen. An entity this node never published is UNAVAILABLE.

        Not None, and not a default: the same sentinel the simulated client
        returns for the same question, so a hub module cannot behave one way
        under test and another on site.
        """
        return self.states.get(object_id, UNAVAILABLE)

    def _adopt(self, entities: Iterable[Any]) -> None:
        """Record what the node says it has, keyed both ways."""
        descriptors: List[Dict[str, Any]] = []
        self._by_key.clear()
        self._by_object_id.clear()
        for info in entities:
            object_id = str(getattr(info, "object_id", "") or "")
            if not object_id:
                continue
            kind = _kind_of(info)
            key = int(getattr(info, "key", 0) or 0)
            self._by_key[key] = (object_id, kind)
            self._by_object_id[object_id] = (key, kind)
            self.states.setdefault(object_id, UNAVAILABLE)
            descriptors.append(
                {
                    "object_id": object_id,
                    "name": str(getattr(info, "name", "") or object_id),
                    "kind": kind,
                    "key": key,
                }
            )
        self.entities = sorted(descriptors, key=lambda d: (d["kind"], d["object_id"]))

    # --------------------------------------------------------------- commands

    def send_command(self, object_id: str, **command: Any) -> None:
        """Command one entity, by the call its domain actually has."""
        if not self._connected or self._client is None:
            raise HardwareModeError(
                f"{self.binding.device}: not connected, so the command to "
                f"{object_id!r} was not sent"
            )
        try:
            key, kind = self._by_object_id[object_id]
        except KeyError:
            raise HardwareModeError(
                f"{self.binding.device} ({self.binding.node}) publishes no entity "
                f"{object_id!r}. It has {sorted(self._by_object_id)}."
            ) from None
        method = self._COMMANDS.get(kind)
        if method is None:
            raise HardwareModeError(
                f"{self.binding.device}.{object_id} is a {kind}, which takes no commands"
            )
        call = getattr(self._client, method)
        if kind == EntityKind.BUTTON.value:
            call(key)
        elif "state" in command:
            call(key, command["state"])
        else:
            call(key, **command)

    def switch_command(self, object_id: str, state: bool) -> None:
        self.send_command(object_id, state=bool(state))

    def execute_service(self, name: str, **kwargs: Any) -> Any:
        raise HardwareModeError(
            f"{self.binding.device}: user-defined services are not used by any "
            "Veyviz node, so this transport does not implement one. If a node "
            "gains one, it is added here and to sim/esphome_api.py together."
        )

    # --------------------------------------------------------------- plumbing

    def _on_api_state(self, state: Any) -> None:
        entry = self._by_key.get(int(getattr(state, "key", 0) or 0))
        if entry is None:
            return  # a state for an entity that was not in the entity list
        object_id, kind = entry
        value = _state_value(state)
        self.states[object_id] = value
        update = _StateUpdate(
            key=int(getattr(state, "key", 0) or 0),
            object_id=object_id,
            kind=kind,
            state=value,
        )
        for callback in list(self._listeners):
            callback(update)

    def _on_dropped(self, reason: str) -> None:
        self.drop_count += 1
        self.last_drop_reason = reason
        self._connected = False
        for object_id in self.states:
            self.states[object_id] = UNAVAILABLE
        self._announce(False)

    def _announce(self, up: bool) -> None:
        for callback in list(self._connect_listeners):
            callback(up)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<RealDeviceClient {self.binding.device} -> {self.binding.node} "
            f"at {self.binding.endpoint} connected={self._connected}>"
        )


@dataclass(frozen=True)
class _StateUpdate:
    """What ``VeyvizAgent._on_state`` reads off a pushed update."""

    key: int
    object_id: str
    kind: str
    state: Any


def _kind_of(info: Any) -> str:
    """``SensorInfo`` -> ``sensor``, and so on for every domain in use."""
    name = type(info).__name__
    if name.endswith("Info"):
        name = name[: -len("Info")]
    snake = ""
    for index, char in enumerate(name):
        if char.isupper() and index:
            snake += "_"
        snake += char.lower()
    return snake


def _state_value(state: Any) -> Any:
    """The reading, or UNAVAILABLE when ESPHome said it does not have one."""
    if getattr(state, "missing_state", False):
        return UNAVAILABLE
    value = getattr(state, "state", None)
    if value is None:
        return UNAVAILABLE
    if isinstance(value, float) and value != value:  # NaN
        return UNAVAILABLE
    return value


def _short(exc: BaseException) -> str:
    """One line naming what went wrong, without a traceback."""
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return f"{type(exc).__name__}: {text}" if type(exc).__name__ not in text else text


# --------------------------------------------------------------------- plan


@dataclass(frozen=True)
class DevicePlan:
    """What one device gets in one mode. The switch, per device."""

    device: str
    device_type: str
    transport: str
    endpoint: str

    def __str__(self) -> str:
        return f"{self.device:16s} {self.device_type:10s} {self.transport:38s} {self.endpoint}"


def plan(mode: str, bindings: Sequence[NodeBinding]) -> List[DevicePlan]:
    """The client every device would be handed, in the given mode.

    Pure: reads no file, opens no socket, builds nothing. That is what makes it
    safe for :func:`check_switch_is_config_only` to call twice and compare.
    """
    mode = _validate_mode(mode, "plan")
    out: List[DevicePlan] = []
    for binding in bindings:
        if mode == REAL:
            out.append(
                DevicePlan(
                    binding.device,
                    binding.device_type,
                    "tools.hardware_mode.RealDeviceClient",
                    binding.endpoint,
                )
            )
        else:
            out.append(
                DevicePlan(
                    binding.device,
                    binding.device_type,
                    "sim.esphome_api.APIClient",
                    "in-process (sim/harness.py)",
                )
            )
    return out


def build_clients(
    mode: str,
    bindings: Sequence[NodeBinding],
    *,
    house_name: str = "default",
    encryption_key: Optional[str] = None,
    connect: bool = False,
    api_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """The actual dictionary ``VeyvizAgent.attach`` is given.

    This is the switch, executed. Both branches return the same shape --
    ``{device name: client}`` -- and the hub is handed it without being told
    which branch produced it.

    Args:
        mode: ``simulated`` or ``real``.
        bindings: the device table.
        house_name: which survey the simulated devices come from.
        encryption_key: the site's noise PSK, for real mode.
        connect: real mode only. False builds the clients without touching the
            network, which is what the preflight wants: it can then report the
            plan on a bench with no house attached.
        api_factory: test seam; see :class:`RealDeviceClient`.

    Raises:
        HardwareModeError: naming the device that could not be built or reached.
    """
    mode = _validate_mode(mode, "build_clients")
    if mode == SIMULATED:
        return _simulated_clients(house_name)

    clients: Dict[str, Any] = {}
    for binding in bindings:
        client = RealDeviceClient(
            binding, encryption_key=encryption_key, api_factory=api_factory
        )
        if connect:
            client.connect()
            client.enable_auto_reconnect()
        clients[binding.device] = client
    return clients


def _simulated_clients(house_name: str) -> Dict[str, Any]:
    """The harness's clients for a scenario set in this house."""
    from sim.harness import SCENARIOS_DIR, Harness, load_scenario  # noqa: PLC0415

    for path in sorted(SCENARIOS_DIR.glob("*.yaml")):
        scenario = load_scenario(path)
        if scenario.house == house_name:
            return dict(Harness(scenario).clients)
    raise HardwareModeError(
        f"no scenario in sim/scenarios/ is set in the house {house_name!r}, so "
        "the simulator cannot build its devices. Real mode does not need one; "
        "simulated mode does."
    )


# -------------------------------------------------------------- fingerprint


@dataclass(frozen=True)
class Fingerprint:
    """A digest over every source file, for the "nothing changed" claim."""

    files: int
    digest: str


def source_fingerprint() -> Fingerprint:
    """Hash every source file the two modes share.

    The deliverable is that no source file differs between simulated and real.
    A claim like that is worth exactly as much as its evidence, so this is the
    evidence: a SHA-256 over the sorted (path, content) of every ``.py``,
    ``.sh`` and ``.yaml`` under the trees that carry behaviour.
    """
    digest = hashlib.sha256()
    count = 0
    for root in SOURCE_ROOTS:
        base = REPO / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
                continue
            if path.name in SOURCE_EXCLUDED_NAMES:
                continue
            if "__pycache__" in path.parts or ".esphome" in path.parts:
                continue
            digest.update(str(path.relative_to(REPO)).encode())
            digest.update(path.read_bytes())
            count += 1
    return Fingerprint(files=count, digest=digest.hexdigest()[:16])


# ------------------------------------------------------------------ checks


@dataclass
class CheckResult:
    """One preflight check: did it pass, and what does the installer read."""

    name: str
    status: str  # PASS | FAIL | WARN | SKIP
    summary: str
    lines: List[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.status == "FAIL"


@dataclass
class Report:
    checks: List[CheckResult] = field(default_factory=list)
    mode: str = SIMULATED

    def add(self, check: CheckResult) -> CheckResult:
        self.checks.append(check)
        return check

    @property
    def failed(self) -> bool:
        return any(check.failed for check in self.checks)

    @property
    def warned(self) -> bool:
        return any(check.status == "WARN" for check in self.checks)


def check_mode(choice: ModeChoice, expect: Optional[str]) -> CheckResult:
    """Which transport the configuration selects, and whether that is the ask."""
    if expect and choice.mode != expect:
        return CheckResult(
            "mode",
            "FAIL",
            f"configuration selects {choice.mode}, and {expect} was asked for",
            [
                f"selected by: {choice.source}"
                + (f" ({choice.detail})" if choice.detail else ""),
                f"To switch: tools/hardware_mode.py "
                f"{'enable' if expect == REAL else 'disable'}",
            ],
        )
    return CheckResult("mode", "PASS", str(choice))


def check_switch_is_config_only(bindings: Sequence[NodeBinding]) -> CheckResult:
    """The flip changes configuration and nothing else.

    Fingerprint, plan both ways, fingerprint again. If the two digests differ,
    something in this tool wrote to the tree while deciding a mode, and the
    project's central claim -- develop against the simulator, ship the same code
    to a house -- would be false.
    """
    before = source_fingerprint()
    simulated = plan(SIMULATED, bindings)
    real = plan(REAL, bindings)
    after = source_fingerprint()

    lines = [f"{before.files} source files, fingerprint {before.digest}"]
    if before != after:
        return CheckResult(
            "switch",
            "FAIL",
            "planning a mode changed a source file",
            lines + [f"after planning both modes: {after.digest}"],
        )
    if not bindings:
        return CheckResult("switch", "FAIL", "no devices to switch", lines)

    changed = [
        (s.device, s.transport, r.transport)
        for s, r in zip(simulated, real)
        if s.transport != r.transport
    ]
    if len(changed) != len(bindings):
        unchanged = sorted(
            {b.device for b in bindings} - {device for device, _, _ in changed}
        )
        return CheckResult(
            "switch",
            "FAIL",
            f"{len(unchanged)} device(s) do not change transport: {', '.join(unchanged)}",
            lines,
        )
    return CheckResult(
        "switch",
        "PASS",
        f"all {len(bindings)} devices flip {changed[0][1]} -> {changed[0][2]}",
        lines + ["identical fingerprint after planning both modes: nothing was written"],
    )


def check_bindings(
    bindings: Sequence[NodeBinding], problems: Sequence[str]
) -> CheckResult:
    """Every survey device maps to one firmware config and one hostname."""
    lines = [
        f"{b.device:16s} {b.device_type:10s} firmware/devices/{b.firmware}.yaml"
        f"  ->  {b.endpoint}"
        for b in bindings
    ]
    if problems:
        return CheckResult(
            "bindings",
            "FAIL",
            f"{len(problems)} device(s) do not bind to firmware",
            [f"{problem}" for problem in problems] + lines,
        )
    return CheckResult(
        "bindings", "PASS", f"{len(bindings)} device(s) bound", lines
    )


def check_entities(
    config: Mapping[str, Any],
    bindings: Sequence[NodeBinding],
    *,
    source: str = "simulator",
) -> CheckResult:
    """Every entity the hub names is one a node of that type publishes.

    This is the check that matters most on the day the switch is thrown, because
    it is the one failure real mode can have that looks like nothing at all: a
    hub reading an entity no node publishes sees UNAVAILABLE forever, reports a
    working house as unknown, and never logs an error.
    """
    references, device_refs = entity_references(config)
    by_device = {b.device: b for b in bindings}
    manifests: Dict[str, Set[str]] = {}
    failures: List[str] = []
    advisories: List[str] = []

    for name in device_refs:
        if name not in by_device:
            failures.append(
                f"the hub's config names the node {name!r}, which is not a device "
                f"in this house; it has {sorted(by_device)}"
            )

    for reference in sorted(references, key=lambda r: (r.device, r.object_id)):
        binding = by_device.get(reference.device)
        if binding is None:
            failures.append(
                f"{reference.key} ({reference.where}): {reference.device!r} is not "
                f"a device in this house"
            )
            continue
        if binding.device_type not in manifests:
            manifests[binding.device_type] = manifest_for(
                binding.device_type, source=source
            )
        manifest = manifests[binding.device_type]
        if reference.object_id in manifest:
            continue
        message = (
            f"{reference.key} ({reference.where}): no {binding.device_type} entity "
            f"is called {reference.object_id!r}"
        )
        if reference.where.endswith("hold_entity"):
            # What actually happens, checked against the hub rather than
            # assumed: RuleEngine.is_held() answers *not held* for a key the
            # node never published (`return key in entities` on the unknown
            # branch), and Guardian._held() delegates to it. So the load is not
            # stuck -- it automates with no hold at all, and the wall-plate hold
            # this reference was supposed to honour can never stop it. Silence
            # in the direction of acting is why this is worth a line.
            message += (
                " -- the hub can never read a hold on this channel: is_held() "
                "reports not-held for an entity no node publishes, so an "
                "automation here runs unheld and a customer's hold cannot stop it"
            )
            (advisories if reference.advisory else failures).append(message)
        else:
            failures.append(message)

    where = "compiled firmware" if source == "firmware" else "the simulator's manifest"
    checked = len(references)
    if failures:
        return CheckResult(
            "entities",
            "FAIL",
            f"{len(failures)} of {checked} entity reference(s) name nothing on the node",
            failures + advisories,
        )
    if advisories:
        return CheckResult(
            "entities",
            "WARN",
            f"{checked - len(advisories)} of {checked} references resolve against {where}",
            advisories,
        )
    return CheckResult(
        "entities", "PASS", f"all {checked} references resolve against {where}"
    )


def check_credentials(
    credential: Optional[Credential], mode: str, *, bench: bool = False
) -> CheckResult:
    """The API key resolves, and is not the one printed in this repository.

    ``bench`` is ``tools/flash.sh --bench``, and means the same thing: this board
    is not going into a customer's house, so the template key is a warning
    rather than a refusal. It is a separate word from ``--offline`` because they
    are separate claims -- one is about the network, this one is about who gets
    hurt if the key leaks.
    """
    if credential is None:
        status = "FAIL" if mode == REAL else "WARN"
        return CheckResult(
            "credentials",
            status,
            "no API encryption key anywhere",
            [
                "Looked in: $VEYVIZ_API_KEY, "
                + ", ".join(str(p.relative_to(REPO)) for p in SECRETS_FILES),
                "cp firmware/secrets.example.yaml firmware/packages/secrets.yaml "
                "and fill it in -- the same file the nodes are flashed from, so "
                "the hub and the boards cannot end up holding different keys.",
            ],
        )
    lines = [f"source: {credential.source}", f"fingerprint: {credential.fingerprint}"]
    if credential.template:
        note = (
            "It is printed in this repository, so every install that kept it "
            "shares one key with every reader of the git history. Generate a "
            "site key: openssl rand -base64 32"
        )
        if bench:
            return CheckResult(
                "credentials",
                "WARN",
                "template key, --bench given. Bench board only.",
                lines + [note],
            )
        return CheckResult(
            "credentials",
            "FAIL" if mode == REAL else "WARN",
            "the key is the template one from secrets.example.yaml",
            lines + [note],
        )
    if not credential.valid_length:
        return CheckResult(
            "credentials",
            "FAIL",
            "the key is not 32 bytes of base64",
            lines
            + ["ESPHome's noise PSK is exactly 32 bytes: openssl rand -base64 32"],
        )
    return CheckResult(
        "credentials", "PASS", f"one site key, {credential.source}", lines
    )


def check_library(mode: str) -> CheckResult:
    """Real mode's dependency imports on the interpreter that will run the hub."""
    if mode != REAL:
        return CheckResult(
            "library", "SKIP", "simulated mode needs no native-API library"
        )
    try:
        import aioesphomeapi  # noqa: PLC0415
    except ImportError:
        return CheckResult(
            "library",
            "FAIL",
            f"aioesphomeapi is not importable by {sys.executable}",
            [
                "python3 -m pip install aioesphomeapi",
                "The copy in .venv-esphome belongs to the firmware compiler and "
                "is not on the hub's path.",
            ],
        )
    import importlib.metadata  # noqa: PLC0415

    try:
        version = importlib.metadata.version("aioesphomeapi")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - odd install
        version = "version unknown"
    return CheckResult(
        "library", "PASS", f"aioesphomeapi {version}", [aioesphomeapi.__file__]
    )


def probe(address: str, port: int, timeout: float = 2.0) -> Optional[str]:
    """None if something answers on that port, else why it did not.

    The three answers are different problems and the installer's next move
    differs for each, so they are not collapsed into "unreachable".
    """
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return None
    except socket.gaierror:
        return (
            "the name does not resolve -- the node never joined this WiFi, or "
            "this machine has no mDNS for .local names"
        )
    except socket.timeout:
        return "timed out -- the address resolves but nothing answered"
    except ConnectionRefusedError:
        return "connection refused -- something is there but not the ESPHome API"
    except OSError as exc:
        return _short(exc)


def check_reachability(
    bindings: Sequence[NodeBinding], mode: str, *, offline: bool, timeout: float = 2.0
) -> CheckResult:
    """Every node answers on tcp/6053. The one check that needs the house.

    Nothing here is faked when there is no hardware: with ``--offline`` it is
    SKIPPED and says so, and without it every node is genuinely dialled and the
    ones that do not answer are named.
    """
    if mode != REAL:
        return CheckResult(
            "reachability", "SKIP", "simulated mode: the devices are in this process"
        )
    if offline:
        return CheckResult(
            "reachability",
            "SKIP",
            "--offline: no node was dialled, so nothing here is evidence about hardware",
        )
    failures: List[str] = []
    lines: List[str] = []
    for binding in bindings:
        reason = probe(binding.address, binding.port, timeout)
        if reason is None:
            lines.append(f"{binding.device:16s} {binding.endpoint:34s} answered")
        else:
            failures.append(
                f"{binding.device:16s} {binding.node} at {binding.endpoint}: {reason}"
            )
    if failures:
        return CheckResult(
            "reachability",
            "FAIL",
            f"{len(failures)} of {len(bindings)} node(s) did not answer",
            failures + lines,
        )
    return CheckResult(
        "reachability", "PASS", f"all {len(bindings)} node(s) answered", lines
    )


# --------------------------------------------------------------- the preflight


def load_survey(house: str = "default", path: Optional[Path] = None) -> Mapping[str, Any]:
    """The install survey: a real site's file, or the reference house.

    On a site this is ``/config/survey.yaml``, the same document
    ``veyviz_agent.site.build_agent`` commissions from. In this repository it
    defaults to ``sim/world/houses/default.yaml``, which *is* an install survey
    -- that is the whole reason the hub can be commissioned against the
    simulator at all.
    """
    if path is not None:
        target = Path(path)
        if not target.exists():
            raise HardwareModeError(f"no survey at {target}")
        try:
            raw = yaml.safe_load(target.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise HardwareModeError(f"cannot read the survey {target}: {exc}") from None
        if not isinstance(raw, Mapping):
            raise HardwareModeError(f"{target}: a survey must be a mapping")
        return raw
    from sim.world.house import load_house  # noqa: PLC0415

    try:
        return load_house(house)
    except Exception as exc:  # noqa: BLE001 - the loader's own message is the useful one
        raise HardwareModeError(
            f"cannot load the house {house!r}: {_short(exc)}. "
            f"Houses in {HOUSES_DIR.relative_to(REPO)}: "
            f"{sorted(p.stem for p in HOUSES_DIR.glob('*.yaml'))}"
        ) from None


def commissioned_config(survey: Mapping[str, Any], site_name: str) -> Mapping[str, Any]:
    """What the hub would commission itself into from this survey.

    Calls the hub's own :func:`veyviz_agent.site.site_config`, not a copy of it.
    A preflight that checked a reimplementation of the commissioning would be
    checking the wrong document, and would pass on the day the real one broke.
    """
    try:
        from veyviz_agent.site import site_config  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - a tree with no hub in it
        raise HardwareModeError(
            f"cannot import the hub from {HUB_DIR}: {_short(exc)}"
        ) from None
    try:
        return site_config(survey, site=site_name)
    except Exception as exc:  # noqa: BLE001 - SiteConfigurationError and friends
        raise HardwareModeError(
            f"the hub refuses to commission this survey: {_short(exc)}"
        ) from None


def preflight(
    *,
    mode: Optional[str] = None,
    house: str = "default",
    survey_path: Optional[Path] = None,
    site_path: Optional[Path] = None,
    expect: Optional[str] = None,
    source: str = "simulator",
    offline: bool = False,
    bench: bool = False,
    timeout: float = 2.0,
) -> Report:
    """Run every check that can be run, and say which ones were not.

    Returns:
        The :class:`Report`. Nothing in here connects to a device except
        :func:`check_reachability`, and that one is honest about being skipped.
    """
    site = load_site_file(site_path)
    survey = load_survey(house, survey_path)
    choice = resolve_mode(mode=mode, site=site, survey=survey, site_path=site_path)
    report = Report(mode=choice.mode)

    report.add(check_mode(choice, expect))

    bindings, problems = bind_devices(survey, site=site)
    report.add(check_bindings(bindings, problems))
    report.add(check_switch_is_config_only(bindings))

    config = commissioned_config(survey, house)
    report.add(check_entities(config, bindings, source=source))

    report.add(check_credentials(resolve_credential(), choice.mode, bench=bench))
    report.add(check_library(choice.mode))
    report.add(check_reachability(bindings, choice.mode, offline=offline, timeout=timeout))
    return report


# ------------------------------------------------------------------- output


_STATUS_WIDTH = 7


def render(report: Report, *, verbose: bool = False, stream: Any = None) -> None:
    """Print the report the way the rest of tools/ prints one."""
    out = stream or sys.stdout
    for check in report.checks:
        print(f"  {check.status:<{_STATUS_WIDTH}}{check.name:14s}{check.summary}", file=out)
        show = check.lines if (verbose or check.status in ("FAIL", "WARN")) else []
        for line in show:
            print(f"      {line}", file=out)
    print(file=out)


#: What a passing check licenses you to say. Nothing more: a claim that outran
#: its check is exactly the failure this tool is written against.
_CLAIMS = {
    "mode": "the configuration selects the real transport",
    "switch": "the flip is configuration only -- no source file differs between modes",
    "bindings": "every device binds to one firmware config and one node",
    "entities": "every entity name the hub uses exists on the node that publishes it",
    "credentials": "the site's API key resolves and is not the template one",
    "library": "the native-API library imports on this interpreter",
    "reachability": "every node answered on tcp/6053",
}


def epilogue(report: Report, *, stream: Any = None) -> None:
    """Say what was proven and what was not. Especially what was not.

    Assembled from the checks that actually passed rather than written out in
    advance, so a warning cannot be quietly summarised as a proof.
    """
    out = stream or sys.stdout
    if report.mode != REAL:
        print(
            "This was a simulated-mode run: it says the switch is ready, not that it "
            "has\nbeen thrown. `tools/hardware_mode.py enable` throws it.",
            file=out,
        )
        return

    proven = [_CLAIMS[c.name] for c in report.checks if c.status == "PASS" and c.name in _CLAIMS]
    if proven:
        print("Proven by this run:", file=out)
        for claim in proven:
            print(f"  - {claim}", file=out)
    # Always non-empty: the last line is true of every run that has not been
    # followed by a commissioning, which is every run this tool can make.
    unproven = [
        f"{c.name}: {c.summary}" for c in report.checks if c.status in ("FAIL", "WARN", "SKIP")
    ]
    unproven.append(
        "that a relay closed. Nothing in this tool commands a load, and nothing\n"
        "    should: see docs/hardware-switch.md §6 for the commissioning steps that\n"
        "    do, in the order that is safe."
    )
    print("NOT proven:", file=out)
    for item in unproven:
        print(f"  - {item}", file=out)


# ---------------------------------------------------------------------- CLI


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--house", default="default", help="which survey (default: default)")
    parser.add_argument("--survey", type=Path, help="a survey file, for a real site")
    parser.add_argument("--site-file", type=Path, help="override the site file path")
    parser.add_argument(
        "--against",
        choices=("simulator", "firmware"),
        default="simulator",
        help="check entity names against the simulator's manifest (fast) or the "
        "compiled ESPHome config (authoritative, needs make firmware-toolchain)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="do not dial any node; every hardware statement is then skipped, loudly",
    )
    parser.add_argument(
        "--bench",
        action="store_true",
        help="this is a bench board, not a house: the template API key becomes a "
        "warning instead of a refusal (same word, same meaning, as tools/flash.sh)",
    )
    parser.add_argument("--timeout", type=float, default=2.0, help="probe timeout, seconds")
    parser.add_argument("-v", "--verbose", action="store_true")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hardware_mode.py", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="command")

    status = sub.add_parser("status", help="what mode is selected, and from where")
    status.add_argument("--site-file", type=Path)
    status.add_argument("--house", default="default")
    status.add_argument("--survey", type=Path)

    devices = sub.add_parser("devices", help="the binding table")
    _add_common(devices)
    devices.add_argument("--mode", choices=MODES)

    check = sub.add_parser("check", help="the preflight")
    _add_common(check)
    check.add_argument("--mode", choices=MODES, help="check as if this mode were selected")

    enable = sub.add_parser("enable", help="select real hardware, then preflight")
    _add_common(enable)
    enable.add_argument(
        "--no-check", action="store_true", help="write the mode and stop"
    )

    disable = sub.add_parser("disable", help="go back to simulated devices")
    disable.add_argument("--site-file", type=Path)

    args = parser.parse_args(argv)
    command = args.command or "status"

    try:
        return _dispatch(command, args)
    except HardwareModeError as exc:
        print(f"hardware-mode: {exc}", file=sys.stderr)
        return 1


def _dispatch(command: str, args: argparse.Namespace) -> int:
    site_path = getattr(args, "site_file", None)

    if command == "status":
        # Reached with a bare `hardware_mode.py` too, where argparse has left a
        # namespace with nothing in it but the command, so nothing here may
        # assume an attribute exists.
        site = load_site_file(site_path)
        survey = load_survey(
            getattr(args, "house", None) or "default", getattr(args, "survey", None)
        )
        choice = resolve_mode(site=site, survey=survey, site_path=site_path)
        resolved = site_file_path(site_path)
        print(f"  transport   {choice}")
        print(f"  site file   {resolved}{'' if resolved.exists() else '  (does not exist)'}")
        credential = resolve_credential()
        print(
            f"  api key     {credential.source} ({credential.fingerprint})"
            if credential
            else "  api key     not set"
        )
        return 0

    if command == "disable":
        path, previous = write_mode(SIMULATED, site_path)
        print(f"  transport   simulated (was {previous or 'unset'})")
        print(f"  written     {path}")
        print("  The hub is handed sim/harness.py's clients again. No source file changed.")
        return 0

    if command == "devices":
        site = load_site_file(site_path)
        survey = load_survey(args.house, args.survey)
        choice = resolve_mode(mode=args.mode, site=site, survey=survey, site_path=site_path)
        bindings, problems = bind_devices(survey, site=site)
        print(f"  mode        {choice}")
        print()
        print(f"  {'device':16s} {'type':10s} {'transport':38s} endpoint")
        for row in plan(choice.mode, bindings):
            print(f"  {row}")
        for problem in problems:
            print(f"  UNBOUND  {problem}")
        return 1 if problems else 0

    if command in ("check", "enable"):
        if command == "enable":
            path, previous = write_mode(REAL, site_path)
            print(f"  transport   real (was {previous or 'unset'})")
            print(f"  written     {path}")
            print()
            if args.no_check:
                return 0
        report = preflight(
            mode=getattr(args, "mode", None),
            house=args.house,
            survey_path=args.survey,
            site_path=site_path,
            expect=REAL if command == "enable" else None,
            source=args.against,
            offline=args.offline,
            bench=args.bench,
            timeout=args.timeout,
        )
        render(report, verbose=args.verbose)
        epilogue(report)
        if report.failed:
            print()
            print("hardware-mode: preflight FAILED. Nothing was commanded.")
            return 1
        return 0

    raise HardwareModeError(f"unknown command {command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
