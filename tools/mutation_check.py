#!/usr/bin/env python3
"""Prove the safety scenarios can actually fail.

A green test that cannot go red is worse than no test: it retires the
engineer's attention without buying anything.  Every rule in this file is one
the product promises out loud, so each one gets deliberately broken and the
scenario that guards it has to notice.

Each mutation is a literal source substitution applied to a throwaway copy of
the tree.  If the substitution does not match, the check reports NOT-APPLIED
rather than passing quietly -- a mutation that silently failed to apply would
look exactly like a scenario doing its job.

Usage:
    python3 tools/mutation_check.py [-v]
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List

REPO = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Mutation:
    """One deliberate defect and the scenario expected to catch it."""

    name: str
    file: str
    old: str
    new: str
    scenario: str
    promise: str


MUTATIONS: List[Mutation] = [
    Mutation(
        name="geyser_self_starts_after_outage",
        file="sim/devices/base.py",
        old="        if self.restore_mode is RestoreMode.ALWAYS_OFF:\n            self.physical_state = False",
        new="        if self.restore_mode is RestoreMode.ALWAYS_OFF:\n            pass",
        scenario="power_outage_and_restore",
        promise="a geyser must never re-energise itself when power returns",
    ),
    Mutation(
        name="wall_switch_needs_the_hub",
        file="sim/devices/base.py",
        old="        if not self.device.powered:\n            # No supply, no reflex.",
        new="        if not self.device.powered or not self.device.api.client_count:\n            # No supply, no reflex.",
        scenario="hub_offline_wall_switch_still_works",
        promise="the wall switch works with hub, router and internet all down",
    ),
    Mutation(
        name="pump_runs_dry",
        file="sim/devices/utility_node.py",
        old='self.log_event("pump.dry_run_blocked", load=self.pump_load)',
        new='pass  # mutation: dry-run interlock removed',
        scenario="geyser_dry_run_attempt",
        promise="the pump refuses to run against a dry source",
    ),
    Mutation(
        name="pump_overflows_the_tank",
        file="sim/devices/utility_node.py",
        old='                    "pump.overflow_blocked",',
        new='                    "pump.overflow_blocked_MUTATED",',
        scenario="tank_overflow_prevention",
        promise="the pump stops before the tank overflows",
    ),
    Mutation(
        name="meter_trusts_a_modified_sine_wave",
        file="sim/devices/metering.py",
        old="        if not grid.rms_voltage_valid:",
        new="        if False:",
        scenario="inverter_modified_sine",
        promise="RMS voltage and power are unavailable on a modified sine wave, "
        "never estimated silently",
    ),
    Mutation(
        name="barrier_stops_but_does_not_reverse",
        file="sim/devices/gate_node.py",
        old='        self._release_pulse("barrier_close")\n        self.open_barrier(source="photocell")',
        new='        self._release_pulse("barrier_close")',
        scenario="gate_photocell_reopens_barrier",
        promise="a beam broken while the arm is coming down sends the arm back "
        "UP -- stopping leaves steel at head height over whoever is under it",
    ),
    Mutation(
        name="radar_never_bleeds_through_a_partition",
        file="sim/devices/presence_node.py",
        old="        for other in occupancy.radar_rooms(self.room_name, bleed_rooms=self.bleed_rooms):",
        new="        for other in occupancy.radar_rooms(self.room_name, bleed_rooms=[]):",
        scenario="mmwave_neighbour_bleed_through",
        promise="neighbour bleed-through is reproducible, which is why PIR must "
        "confirm before any turn-on",
    ),
]


def run_scenario(tree: Path, scenario: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "sim.runner", "--scenario", scenario],
        cwd=tree,
        capture_output=True,
        text=True,
        timeout=300,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    print(f"Mutation check: {len(MUTATIONS)} safety rules\n")
    failures: List[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "tree"
        shutil.copytree(
            REPO,
            base,
            ignore=shutil.ignore_patterns(
                ".git", "__pycache__", "*.pyc", ".pytest_cache", "node_modules"
            ),
        )

        for mutation in MUTATIONS:
            target = base / mutation.file
            pristine = target.read_text()

            if mutation.old not in pristine:
                print(f"  NOT-APPLIED  {mutation.name}")
                print(f"               pattern absent from {mutation.file}")
                failures.append(f"{mutation.name}: mutation no longer applies")
                continue

            target.write_text(pristine.replace(mutation.old, mutation.new, 1))
            try:
                result = run_scenario(base, mutation.scenario)
            finally:
                target.write_text(pristine)

            # A mutated tree must make the guarding scenario fail. Exit code 0
            # means the scenario stayed green with the rule broken.
            caught = result.returncode != 0
            status = "CAUGHT  " if caught else "MISSED  "
            print(f"  {status} {mutation.name}")
            print(f"           -> {mutation.scenario}")
            if not caught:
                failures.append(
                    f"{mutation.name}: {mutation.scenario} passed with the rule broken"
                )
                print(f"           !! {mutation.promise}")
            if args.verbose:
                for line in (result.stdout or "").splitlines()[:6]:
                    print(f"           | {line}")

    print()
    if failures:
        print(f"{len(failures)} mutation(s) not caught:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(f"All {len(MUTATIONS)} safety rules are guarded by a scenario that fails "
          "when the rule is broken.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
