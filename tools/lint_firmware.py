#!/usr/bin/env python3
"""Validate every ESPHome device config in firmware/devices/.

Two questions, both of which have to be answered before a board is flashed:

  1. Does every device config still compile? ``esphome config`` runs the real
     schema validation, substitution and package machinery, so a pin that moved
     or a component key that changed under us fails here rather than at 11pm on
     a ladder.

  2. Is every device config still being diffed against the simulator? The whole
     platform is developed against simulated devices, and tools/entity_diff.py
     is what keeps that honest -- but it only checks the stems listed in its
     DEVICE_TYPE_OF map. A new device file that nobody added to that map looks
     green forever while its entity names drift away from the simulator. So a
     device file the differ does not know about is a lint failure here.

A contributor without the ESPHome toolchain gets told how to install it and the
run is SKIPPED, not crashed -- the Python side of this repo is useful without a
compiler toolchain. CI must not take that exit: pass --require-toolchain (or set
VEYVIZ_REQUIRE_ESPHOME=1) and a missing toolchain becomes a failure.

Usage:
    python3 tools/lint_firmware.py [--require-toolchain] [-v]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

REPO = Path(__file__).resolve().parent.parent
DEVICES_DIR = REPO / "firmware" / "devices"
ESPHOME = REPO / ".venv-esphome" / "bin" / "esphome"

#: Not device configs. secrets.yaml lives in the config directory because that
#: is where ESPHome's !secret resolver looks; it has no `esphome:` block and
#: would fail validation if we handed it to the compiler.
NOT_A_DEVICE = {"secrets.yaml"}

INSTALL_HINT = (
    "ESPHome toolchain not found at .venv-esphome/\n"
    "  Install it with:  make firmware-toolchain\n"
    "  (it must be a venv: the system setuptools is Debian-patched and breaks\n"
    "   the legacy setup.py builds some ESPHome dependencies still use)"
)

#: How much of a failed run to show. Enough to name the file, the line and the
#: rule; not so much that the real error scrolls off a CI log.
EXCERPT_LINES = 25


def device_files() -> List[Path]:
    return sorted(p for p in DEVICES_DIR.glob("*.yaml") if p.name not in NOT_A_DEVICE)


def known_stems() -> Dict[str, str]:
    """The stems tools/entity_diff.py will actually diff against the simulator."""
    sys.path.insert(0, str(REPO / "tools"))
    from entity_diff import DEVICE_TYPE_OF  # noqa: PLC0415

    return dict(DEVICE_TYPE_OF)


def excerpt(result: subprocess.CompletedProcess) -> str:
    """The part of a failed `esphome config` run that says what is wrong.

    ESPHome prints the offending config back out before the error, so the tail
    is the useful end. Fall back to the whole thing when it is short.
    """
    text = (result.stderr or "") + (result.stdout or "")
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    tail = lines[-EXCERPT_LINES:]
    return "\n".join(f"      {line}" for line in tail) or "      (no output)"


def validate(device: Path, verbose: bool) -> bool:
    result = subprocess.run(
        [str(ESPHOME), "config", device.name],
        cwd=device.parent,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode == 0:
        print(f"  PASS    {device.stem}")
        if verbose:
            print(f"      {ESPHOME.name} config {device.name} -> valid")
        return True
    print(f"  FAIL    {device.stem}  (esphome config exited {result.returncode})")
    print(excerpt(result))
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-toolchain",
        action="store_true",
        default=os.environ.get("VEYVIZ_REQUIRE_ESPHOME") == "1",
        help="fail instead of skipping when ESPHome is not installed (use in CI)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    if not DEVICES_DIR.is_dir():
        print(f"lint-firmware: no {DEVICES_DIR.relative_to(REPO)}/ directory")
        return 1

    devices = device_files()
    if not devices:
        print("lint-firmware: no device configs in firmware/devices/")
        return 1

    failures: List[str] = []

    # Coverage first: it needs no toolchain, so a contributor without ESPHome
    # still gets the one answer that costs nothing to compute.
    try:
        diffed = known_stems()
    except Exception as exc:  # pragma: no cover - import shape, not logic
        print(f"lint-firmware: cannot read tools/entity_diff.py ({exc})")
        return 1

    undiffed = [d.stem for d in devices if d.stem not in diffed]
    if undiffed:
        print("  FAIL    entity_diff coverage")
        for stem in undiffed:
            print(f"      firmware/devices/{stem}.yaml is not in DEVICE_TYPE_OF")
        print("      A device nobody diffs drifts from the simulator in silence.")
        print("      Add it to DEVICE_TYPE_OF in tools/entity_diff.py.")
        failures.append("entity_diff coverage")
    else:
        print(f"  PASS    entity_diff coverage ({len(devices)} device(s) mapped)")

    # A mapping with no file is not a failure -- entity_diff skips it, and a
    # device planned before it is written is a normal state of the tree.
    orphans = [stem for stem in sorted(diffed) if not (DEVICES_DIR / f"{stem}.yaml").exists()]
    for stem in orphans:
        print(f"  NOTE    entity_diff maps {stem}, which has no device file yet")

    if not ESPHOME.exists():
        print()
        print(INSTALL_HINT)
        if args.require_toolchain:
            print("lint-firmware: FAILED -- toolchain required (--require-toolchain)")
            return 1
        print(f"lint-firmware: SKIPPED validation of {len(devices)} device config(s)")
        return 1 if failures else 0

    print()
    for device in devices:
        if not validate(device, args.verbose):
            failures.append(device.stem)

    print()
    if failures:
        print(f"lint-firmware: {len(failures)} failure(s): {', '.join(failures)}")
        return 1
    print(f"lint-firmware: {len(devices)} device config(s) valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
