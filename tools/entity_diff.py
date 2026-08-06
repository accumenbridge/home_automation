#!/usr/bin/env python3
"""Diff the simulator's entity manifest against real compiled ESPHome configs.

This is the Phase 2 acceptance test. The whole platform is developed against
simulated devices, which is only honest if a simulated device exposes exactly
what the real one will. One renamed sensor and the hub's rules quietly stop
matching on hardware -- and that divergence would surface on a customer's wall,
not on a bench.

The firmware is the source of truth. ESPHome has no ``object_id:`` key: the id
is derived from the entity's ``name``, so the name a customer sees *is* the wire
identity. Where the two disagree, the simulator is what changes.

Usage:
    python3 tools/entity_diff.py [--device sw-living] [-v]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import yaml

REPO = Path(__file__).resolve().parent.parent
DEVICES_DIR = REPO / "firmware" / "devices"
ESPHOME = REPO / ".venv-esphome" / "bin" / "esphome"

sys.path.insert(0, str(REPO))
from sim.esphome_api import esphome_object_id  # noqa: E402

#: Config keys that hold entity lists, mapped to the simulator's EntityKind.
ENTITY_DOMAINS = {
    "sensor": "sensor",
    "binary_sensor": "binary_sensor",
    "text_sensor": "text_sensor",
    "switch": "switch",
    "button": "button",
    "number": "number",
    "select": "select",
    "light": "light",
    "climate": "climate",
    "lock": "lock",
    "cover": "cover",
    "valve": "valve",
}

#: firmware/devices stem -> the simulator device_type it must match.
DEVICE_TYPE_OF = {
    "sw-living": "switch4",
    "sw-bed1": "switch4",
    "db-main": "db_module",
    "presence-living": "presence",
    "presence-bed1": "presence",
    "utility-pump": "utility",
    "gate-main": "gate",
}


class DiffError(RuntimeError):
    pass


class _TagTolerantLoader(yaml.SafeLoader):
    """Parses ESPHome's resolved config, tags and all.

    ``esphome config`` leaves ``!secret`` in place rather than expanding it,
    which is the right call -- it means credentials never reach this tool's
    output or a CI log. We only need entity names, so unknown tags collapse to
    their scalar and are ignored.
    """


def _ignore_unknown_tag(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_TagTolerantLoader.add_multi_constructor("", _ignore_unknown_tag)


def esphome_entities(device_file: Path) -> Set[Tuple[str, str]]:
    """Resolve a device config through ESPHome and return its (kind, object_id).

    Uses ``esphome config``, which runs the real validation and substitution
    machinery, so what comes back is what the firmware would actually register.
    """
    if not ESPHOME.exists():
        raise DiffError(
            f"ESPHome not found at {ESPHOME}. Run: make firmware-toolchain"
        )
    result = subprocess.run(
        [str(ESPHOME), "config", device_file.name],
        cwd=device_file.parent,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise DiffError(
            f"{device_file.name}: esphome config failed\n{result.stdout}\n{result.stderr}"
        )
    # esphome prints INFO lines before the YAML document.
    body = "\n".join(
        line for line in result.stdout.splitlines() if not line.startswith("INFO ")
    )
    config = yaml.load(body, Loader=_TagTolerantLoader)

    found: Set[Tuple[str, str]] = set()
    for key, kind in ENTITY_DOMAINS.items():
        for entry in config.get(key) or []:
            if isinstance(entry, dict):
                found.update((kind, oid) for oid in _named_entities(entry))
    return found


def _named_entities(entry: Dict[str, Any], _depth: int = 0) -> List[str]:
    """Collect every entity object_id declared in one platform entry.

    Hub-style platforms nest their entities rather than listing them flat: a
    single ``- platform: bl0940`` carries voltage, current, power and energy as
    sub-mappings, and ld2410 does the same. Reading only the top level would
    silently miss them and report a clean match against a simulator that has
    four sensors the firmware never registers.

    ``disabled_by_default`` is the marker: ESPHome's validation stamps it onto
    every real entity, so it distinguishes an entity config from an incidental
    mapping that happens to carry a ``name``.

    INTERNAL ENTITIES ARE NOT ENTITIES HERE. An entity declared without a
    ``name:`` is internal -- it exists on the chip and never reaches the API,
    which is how ``grid_adc`` feeds ``ct_clamp`` and how the gate's limit
    switches feed ``barrier_state`` without either becoming something a hub
    rule could be written against. ESPHome's validation still stamps a ``name:``
    onto them, derived from the ``id:``, alongside ``internal: true``. Matching
    on the name alone therefore reported a divergence for every internal entity
    in the tree, and the only way to clear it would have been to add entities to
    the simulator that the real device never puts on the wire -- i.e. to make
    the simulator less faithful in order to make its acceptance test pass. This
    compares what crosses the API, so it skips what ESPHome marks internal.
    """
    out: List[str] = []
    name = entry.get("name")
    if (
        isinstance(name, str)
        and name
        and "disabled_by_default" in entry
        and entry.get("internal") is not True
    ):
        out.append(esphome_object_id(name))
    if _depth < 3:
        for value in entry.values():
            if isinstance(value, dict):
                out.extend(_named_entities(value, _depth + 1))
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        out.extend(_named_entities(item, _depth + 1))
    return out


def sim_entities(device_type: str) -> Set[Tuple[str, str]]:
    """Build one of each simulated device type and return its (kind, object_id)."""
    from sim.harness import Harness, load_scenario

    harness = Harness(load_scenario(str(REPO / "sim/scenarios/power_outage_and_restore.yaml")))
    for device in harness.devices.values():
        if device.device_type == device_type:
            return {(e["kind"], e["object_id"]) for e in device.entity_manifest()}

    # Not in the default house -- build it from whichever house declares it.
    for scenario in sorted((REPO / "sim/scenarios").glob("*.yaml")):
        harness = Harness(load_scenario(str(scenario)))
        for device in harness.devices.values():
            if device.device_type == device_type:
                return {(e["kind"], e["object_id"]) for e in device.entity_manifest()}
    raise DiffError(f"no simulated device of type {device_type!r} in any scenario")


def render(entries: List[Tuple[str, str]]) -> str:
    return "\n".join(f"      {kind:14s} {oid}" for kind, oid in sorted(entries))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", help="check a single firmware/devices stem")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    stems = [args.device] if args.device else sorted(DEVICE_TYPE_OF)
    failures: List[str] = []
    checked = 0

    for stem in stems:
        device_file = DEVICES_DIR / f"{stem}.yaml"
        if not device_file.exists():
            print(f"  SKIP    {stem:18s} (no firmware/devices/{stem}.yaml yet)")
            continue
        device_type = DEVICE_TYPE_OF[stem]
        try:
            firmware = esphome_entities(device_file)
            simulated = sim_entities(device_type)
        except DiffError as exc:
            print(f"  ERROR   {stem:18s} {exc}")
            failures.append(stem)
            continue

        checked += 1
        only_firmware = sorted(firmware - simulated)
        only_sim = sorted(simulated - firmware)

        if not only_firmware and not only_sim:
            print(f"  MATCH   {stem:18s} {len(firmware):3d} entities == sim/{device_type}")
            continue

        failures.append(stem)
        print(f"  DIFFER  {stem:18s} firmware={len(firmware)} sim={len(simulated)}")
        if only_firmware:
            print(f"    in firmware, missing from the simulator:")
            print(render(only_firmware))
        if only_sim:
            print(f"    in the simulator, missing from firmware:")
            print(render(only_sim))

    print()
    if failures:
        print(f"{len(failures)} device(s) diverge: {', '.join(failures)}")
        print("The firmware is the source of truth. Change the simulator to match.")
        return 1
    print(f"All {checked} device type(s) expose an identical entity set.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
