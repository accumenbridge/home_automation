"""``python -m sim.runner`` -- run every scenario headless.

This is what ``make sim`` runs and what CI gates on.  It discovers
``sim/scenarios/*.yaml``, builds each one a fresh world, runs it, and prints one
line per scenario followed by a summary.

Four statuses, and the distinction between the last two is the point:

``PASS``
    Every assertion held.
``FAIL``
    An assertion did not hold.  The failure block prints the scenario, the
    virtual timestamp, what was expected, what was observed, the ``because``
    text and the last fifteen world events -- enough to diagnose without
    opening the YAML.
``PENDING``
    The scenario declared ``requires: [hub]`` and Phase 1 has no hub.  It is
    *not* run: a stub controller that made it pass would be a second source of
    truth for policy that must live in exactly one place.  Phase 1 does not fail
    on PENDING, but every one is listed loudly at the end so the debt stays
    visible.  Setting ``VEYVIZ_REQUIRE_ALL=1`` promotes PENDING to a failure,
    which is what Phase 3 turns on.
``ERROR``
    The scenario could not be loaded or blew up while running.  A scenario that
    cannot run is worse than one that fails, so it exits non-zero too.

Nothing here reads the wall clock.  Durations are reported in *virtual* time,
which is the only time the simulation has and the only one that is reproducible.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from sim.harness import (
    SCENARIOS_DIR,
    Scenario,
    ScenarioLoadError,
    ScenarioResult,
    Status,
    discover_scenarios,
    load_scenario,
    run_scenario,
)

__all__ = ["main", "run", "exit_code_for", "require_all_enabled"]

#: Set to ``1`` to make a PENDING scenario fail the run.  Phase 3 turns this on
#: in CI, which is what stops the hub-dependent scenarios from being deferred
#: forever.
REQUIRE_ALL_ENV = "VEYVIZ_REQUIRE_ALL"

_TRUTHY = {"1", "true", "yes", "on"}


def require_all_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """Is ``VEYVIZ_REQUIRE_ALL`` set to something meaning yes?"""
    env = os.environ if environ is None else environ
    return str(env.get(REQUIRE_ALL_ENV, "")).strip().lower() in _TRUTHY


def exit_code_for(results: Sequence[ScenarioResult], *, require_all: bool = False) -> int:
    """1 if anything failed or errored (and, under ``require_all``, pended)."""
    bad = {Status.FAIL, Status.ERROR}
    if require_all:
        bad = bad | {Status.PENDING}
    return 1 if any(result.status in bad for result in results) else 0


def _load_all(paths: Iterable[Path]) -> List[tuple]:
    """``(path, scenario_or_None, error_or_None)`` for each path."""
    loaded = []
    for path in paths:
        try:
            loaded.append((path, load_scenario(path), None))
        except ScenarioLoadError as exc:
            loaded.append((path, None, str(exc)))
    return loaded


def run(
    paths: Optional[Sequence[Path]] = None,
    *,
    directory: Optional[Path] = None,
    names: Optional[Sequence[str]] = None,
    stream=None,
    verbose: bool = False,
) -> List[ScenarioResult]:
    """Run scenarios and print the human report.

    Args:
        paths: explicit scenario files.  Discovered from ``directory`` if omitted.
        directory: where to look for ``*.yaml``; defaults to ``sim/scenarios``.
        names: restrict to these scenario stems.
        stream: where to print; defaults to stdout.
        verbose: also print every passing assertion.
    """
    out = stream if stream is not None else sys.stdout
    candidates = list(paths) if paths is not None else discover_scenarios(directory)
    if names:
        wanted = set(names)
        found = {path.stem for path in candidates}
        missing = sorted(wanted - found)
        if missing:
            raise SystemExit(
                f"no scenario named {missing} in "
                f"{directory or SCENARIOS_DIR}; have {sorted(found)}"
            )
        candidates = [path for path in candidates if path.stem in wanted]

    results: List[ScenarioResult] = []
    for path, scenario, load_error in _load_all(candidates):
        if load_error is not None:
            placeholder = _unloadable(path)
            results.append(
                ScenarioResult(
                    scenario=placeholder, status=Status.ERROR, error=load_error
                )
            )
            print(f"ERROR   {path.stem:<42} will not load", file=out)
            print(f"  {load_error}", file=out)
            continue

        assert scenario is not None
        result = run_scenario(scenario)
        results.append(result)
        print(result.summary_line(), file=out)
        for check in result.failures:
            print(check.report(scenario.name), file=out)
        if result.status is Status.ERROR and result.error:
            print(_indent(result.error), file=out)
        if verbose:
            for check in result.checks:
                if check.ok:
                    print(
                        f"  ok  {check.at:%H:%M:%S} {check.expected}", file=out
                    )

    _print_summary(results, out)
    return results


def _unloadable(path: Path) -> Scenario:
    """A stand-in scenario for a file that would not parse.

    A file that cannot be loaded still has to appear in the report -- silently
    skipping it would let a broken scenario vanish from CI, which is the one
    outcome worse than it failing.
    """
    from sim.clock import DEFAULT_START

    return Scenario(
        name=path.stem,
        description="",
        house="default",
        start=DEFAULT_START,
        tick=1.0,
        seed=0,
        requires=(),
        overrides={},
        timeline=(),
        assertions=(),
        path=path,
    )


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.rstrip().splitlines())


def _print_summary(results: Sequence[ScenarioResult], out) -> None:
    counts = {status: 0 for status in Status}
    for result in results:
        counts[result.status] += 1
    total = len(results)
    print("", file=out)
    print(
        f"{total} scenario(s): "
        f"{counts[Status.PASS]} PASS, {counts[Status.FAIL]} FAIL, "
        f"{counts[Status.ERROR]} ERROR, {counts[Status.PENDING]} PENDING",
        file=out,
    )
    pending = [r for r in results if r.status is Status.PENDING]
    if pending:
        print(
            f"\n{len(pending)} scenario(s) PENDING -- written, validated, and waiting "
            "on a hub:",
            file=out,
        )
        for result in pending:
            print(
                f"  {result.name:<42} requires {list(result.scenario.requires)}",
                file=out,
            )
        if require_all_enabled():
            print(
                f"\n{REQUIRE_ALL_ENV} is set: PENDING counts as a failure.", file=out
            )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sim.runner",
        description="Run the Veyviz device scenarios headless.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        metavar="NAME",
        help="run only this scenario (file stem); may be repeated",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help=f"scenario directory (default {SCENARIOS_DIR})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable results instead of the human report",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="list the discovered scenarios and exit",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print every assertion, not only the failures",
    )
    args = parser.parse_args(argv)

    if args.list:
        for path in discover_scenarios(args.dir):
            print(path.stem)
        return 0

    if args.json:
        # The human report would corrupt the document, so it is suppressed
        # rather than interleaved.
        import io

        sink = io.StringIO()
        results = run(
            directory=args.dir,
            names=args.scenario,
            stream=sink,
            verbose=False,
        )
        json.dump(
            {
                "scenarios": [result.as_dict() for result in results],
                "counts": {
                    status.value: sum(
                        1 for result in results if result.status is status
                    )
                    for status in Status
                },
                "require_all": require_all_enabled(),
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
    else:
        results = run(directory=args.dir, names=args.scenario, verbose=args.verbose)

    return exit_code_for(results, require_all=require_all_enabled())


if __name__ == "__main__":  # pragma: no cover - entry point
    raise SystemExit(main())
