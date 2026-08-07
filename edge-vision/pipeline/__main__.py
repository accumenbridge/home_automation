"""`python -m pipeline` -- run, validate, or audit.

Three subcommands, because three different people need this on a bad day:

* ``run`` -- the service the box starts on boot.
* ``check`` -- validate a site config without touching a camera. What an
  installer runs after drawing zones, before leaving the house.
* ``licences`` -- print the licence audit for the environment this box is
  actually running, which is the question a customer's lawyer asks.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from typing import List, Optional, Sequence

from pipeline.build import build_site, load_tuning
from pipeline.config import ConfigError, load_site
from pipeline.licensing import installed_licences


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        site = load_site(args.config)
    except ConfigError as exc:
        print(f"config invalid: {exc}", file=sys.stderr)
        return 2
    for camera in site.cameras:
        zones = ", ".join(z.name for z in camera.zones) or "-"
        lines = ", ".join(l.name for l in camera.lines) or "-"
        print(
            f"{camera.camera_id}: {camera.source.width}x{camera.source.height}"
            f"@{camera.source.fps} detector={camera.detector.backend} "
            f"zones=[{zones}] lines=[{lines}]"
        )
        # An installer who cannot see the till and retail sections echoed back
        # cannot tell a typo'd key from a section that was read and applied.
        if camera.till is not None:
            print(
                f"    till {camera.till.till_id}: scan line "
                f"{camera.till.points[0]} -> {camera.till.points[1]} "
                f"direction={camera.till.direction} labels={camera.till.labels}"
            )
        for section, shape in camera.retail.shapes():
            print(f"    retail {section}: {shape.name} ({len(shape.points)} points)")

    print(f"site: {site.site_id}")
    try:
        tuning = load_tuning(site)
    except Exception as exc:  # noqa: BLE001 - the reason is the whole message
        print(f"tuning invalid: {exc}", file=sys.stderr)
        return 2
    source = site.tuning_path or "built-in defaults"
    state = "advisory" if tuning.non_scan.advisory_only else "LIVE, names cashiers"
    print(
        f"tuning: {source} (revision {tuning.revision}, "
        f"fingerprint {tuning.fingerprint}) -- {state}"
    )
    print(f"{len(site.cameras)} camera(s) OK")
    return 0


def _cmd_licences(args: argparse.Namespace) -> int:
    packages = installed_licences()
    offenders = [p for p in packages if p.agpl]
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "name": p.name,
                        "version": p.version,
                        "licence": p.expression,
                        "evidence": p.evidence,
                        "agpl": p.agpl,
                    }
                    for p in packages
                ],
                indent=2,
            )
        )
    else:
        for package in packages:
            marker = "AGPL " if package.agpl else "     "
            print(f"{marker}{package.describe()}")
    if offenders:
        names = ", ".join(p.name for p in offenders)
        print(f"\nAGPL packages present: {names}", file=sys.stderr)
        return 1
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        site = load_site(args.config)
    except ConfigError as exc:
        print(f"config invalid: {exc}", file=sys.stderr)
        return 2
    pairs = build_site(site)
    threads: List[threading.Thread] = []
    for pipeline, source in pairs:
        # One thread per camera: each CameraPipeline is single-threaded and
        # shares only the event sink, which is append-only.
        thread = threading.Thread(
            target=pipeline.run, args=(source,), name=f"camera-{pipeline.camera_id}"
        )
        thread.daemon = False
        threads.append(thread)
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:  # pragma: no cover - operator interrupt
        for pipeline, source in pairs:
            source.close()
        for thread in threads:
            thread.join(timeout=5)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="pipeline", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the pipeline for every configured camera")
    run.add_argument("--config", required=True)
    run.set_defaults(func=_cmd_run)

    check = sub.add_parser("check", help="validate a site config and exit")
    check.add_argument("--config", required=True)
    check.set_defaults(func=_cmd_check)

    licences = sub.add_parser("licences", help="audit installed package licences")
    licences.add_argument("--json", action="store_true")
    licences.set_defaults(func=_cmd_licences)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover - entry point
    raise SystemExit(main())
