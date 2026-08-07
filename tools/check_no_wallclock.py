#!/usr/bin/env python3
"""Fail the build if the simulator, the hub or the cloud reaches for time wrongly.

Rule 1 of the Veyviz build contract says every instant in the simulator comes
from :class:`sim.clock.VirtualClock` and every random draw comes from a seeded
:class:`random.Random`.  That rule is not a style preference: a scenario that
sleeps takes ninety real days to simulate ninety days, and a scenario that reads
``datetime.now()`` passes in June and fails in December.  Either one turns a
regression test into a coin toss, and a coin toss cannot gate a release.

The same rule governs ``hub/``, for a different reason and with a stricter
allowance.  The hub schedules four-week appliance baselines, thirty-day billing
cycles and three-day vacancy timers; a module that read wall time could not be
tested at all, because the test would take four weeks.  Everything below
``agent.clock`` / ``agent.every()`` therefore runs on an injected clock, and the
one place in the hub permitted to read the host's clock is
:class:`veyviz_agent.clock.RealClock` -- the adapter whose entire job is to be
that boundary.

THE CLOUD IS A DIFFERENT ARGUMENT, NOT AN EXEMPTION
---------------------------------------------------
``cloud/`` is the one tree in this repository that legitimately *is* the real
world's clock.  A guest pass expires at a real instant; an invoice is issued on a
real date; a hub has been silent for a real number of seconds.  Banning
``datetime.now()`` there would be cargo-culting the simulator's rule into a
service where it means nothing, so the cloud gets its own profile -- narrower,
and aimed at the three ways a real-time service actually gets time and randomness
wrong:

* **``datetime.now()`` with no argument, ``datetime.utcnow()``, ``date.today()``.**
  All three produce a *naive* datetime.  Every timestamp column in
  ``cloud/migrations`` is ``timestamptz``, so a naive value is either a
  ``TypeError`` when it meets an aware one or -- much worse -- silently
  reinterpreted in the server's local zone.  The row that decides whether a
  Guest's window is still open is compared against one of these, and being wrong
  by five and a half hours there is a door that opens for somebody who should
  have been locked out.  ``datetime.now(timezone.utc)`` is correct and is
  deliberately *not* flagged: the rule is about the missing argument, not about
  reading the clock.
* **``time.sleep()``.**  Every request handler here runs on a worker; a handler
  that sleeps is a worker that is not serving anybody.  In a test it is worse
  still -- a suite that waits for a real second is a suite whose runtime is a
  budget rather than a measurement.
* **Anything from :mod:`random`.**  This service mints hub credentials, WireGuard
  keys, session tokens and tunnel secrets.  :mod:`random` is a Mersenne Twister:
  observing a few hundred outputs recovers its state and therefore predicts every
  later one.  ``secrets`` is the module for material an attacker must not guess,
  and the difference between the two is not a style question.  Unlike the
  simulator, a *seeded* generator earns no exemption here -- a reproducible token
  is exactly the defect.

Everything else about real time is left alone under ``cloud/``: ``time.time()``,
``time.monotonic()`` and a timezone-aware ``now`` are all ordinary tools for a
service whose job includes knowing what time it is.

THE ESCAPE HATCH DOES NOT REACH THE HUB
---------------------------------------
``# noqa: wallclock`` is honoured under ``sim/`` and ``cloud/``, where an
occasional deliberate exception is a judgement call worth making visible in a
diff -- the migration runner's retry backoff is the only one in the tree today.
It is *not* honoured under ``hub/``.  A per-line opt-out is exactly how "no wall
clock in the hub" becomes "no wall clock in the hub except in the seven places
somebody was in a hurry", and each of those places is a timer that cannot be
tested.  The hub's allowance is structural instead: see
:data:`WALLCLOCK_ALLOWED`, which names one class in one file and nothing else.

The check is syntactic, done with :mod:`ast` rather than with a regular
expression, so ``time.sleep`` inside a docstring or a comment is not a hit and
``t.sleep`` behind ``import time as t`` is.  Import aliases are resolved, so all
of these are caught::

    import time; time.sleep(1)
    import time as t; t.sleep(1)
    from time import sleep; sleep(1)
    from datetime import datetime; datetime.now()
    import datetime; datetime.datetime.utcnow()
    from datetime import date; date.today()
    import random; random.random()

What is deliberately *not* flagged:

* ``random.Random(seed)`` -- constructing a seeded generator is the sanctioned
  way to get randomness.  ``random.Random()`` with no seed still is a hit,
  because an unseeded generator reproduces nothing.
* Anything under ``tools/``.  This directory is developer tooling that runs on a
  real machine at a real moment; it is not part of the simulation.
* Anything inside a class named in :data:`WALLCLOCK_ALLOWED` for its file.
* Any line carrying ``# noqa: wallclock``, in a tree where the hatch applies.

Usage::

    python tools/check_no_wallclock.py [PATH ...]

Exits 0 when clean, 1 when anything is flagged or a file will not parse.
"""

from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "Violation",
    "Profile",
    "NOQA_MARKER",
    "STRICT_PROFILE",
    "CLOUD_PROFILE",
    "PROFILES",
    "profile_for",
    "check_source",
    "check_file",
    "check_paths",
    "main",
]

#: Repository root, derived from this file so the checker works from any cwd.
REPO_ROOT = Path(__file__).resolve().parent.parent

#: Directories scanned when no paths are given on the command line.  ``hub`` is
#: here because a hub that read wall time would be a hub whose four-week
#: baselines could only be tested in four weeks; ``cloud`` is here under the
#: narrower profile described in the module docstring.
DEFAULT_ROOTS: Tuple[str, ...] = ("sim", "hub", "cloud", "tools")

#: Directories whose findings are reported but not treated as failures.  Tooling
#: legitimately runs in real time; neither the simulator nor the hub does.
EXEMPT_DIRS: Tuple[str, ...] = ("tools",)

#: Suppression marker.  Must appear on one of the lines the call spans.
NOQA_MARKER = "# noqa: wallclock"

#: Trees where :data:`NOQA_MARKER` is honoured.  ``hub`` is deliberately absent:
#: a per-line opt-out would turn the hub's ban into a suggestion, and every use
#: of it would be a timer nobody can test.  The hub gets
#: :data:`WALLCLOCK_ALLOWED` instead, which is a whitelist of one.
NOQA_ROOTS: Tuple[str, ...] = ("sim", "cloud")

#: ``repo-relative path -> class names inside it that may read the host clock``.
#:
#: ``RealClock`` is the hub's production clock: wrapping ``datetime.now`` and
#: ``sched`` is its entire purpose, and it is never constructed in a test -- the
#: simulator's :class:`sim.clock.VirtualClock` satisfies the same protocol.
#: Naming the class rather than the file is what keeps the allowance honest: a
#: second class added to ``clock.py`` that reads wall time is still a failure.
WALLCLOCK_ALLOWED: Dict[str, Tuple[str, ...]] = {
    "hub/veyviz_agent/clock.py": ("RealClock",),
}

#: Directory names never worth walking into.
SKIP_DIRS = frozenset(
    {"__pycache__", ".git", ".venv", "venv", "node_modules", ".pytest_cache"}
)

#: ``(owner, attribute)`` pairs that read real time.  Matched against the *last
#: two* segments of the fully resolved dotted name, so ``datetime.datetime.now``
#: and ``datetime.now`` are the same finding.
BANNED_PAIRS: Dict[Tuple[str, str], str] = {
    ("time", "sleep"): "blocks the process; advance the VirtualClock instead",
    ("time", "time"): "reads the wall clock; use clock.now / clock.monotonic",
    ("time", "monotonic"): "reads the host clock; use clock.monotonic",
    ("time", "monotonic_ns"): "reads the host clock; use clock.monotonic",
    ("time", "time_ns"): "reads the wall clock; use clock.now",
    ("time", "perf_counter"): "reads the host clock; use clock.monotonic",
    ("datetime", "now"): "reads the wall clock; use clock.now",
    ("datetime", "utcnow"): "reads the wall clock; use clock.now",
    ("datetime", "today"): "reads the wall clock; use clock.now",
    ("date", "today"): "reads the wall calendar; use clock.now.date()",
}

#: The cloud's much shorter list.  Only the calls that produce a *naive*
#: datetime, plus the one that stops a worker.  ``time.time()``,
#: ``time.monotonic()`` and ``datetime.now(tz)`` are all fine here -- see the
#: module docstring for why this tree gets a different rule rather than an
#: exemption.
CLOUD_BANNED_PAIRS: Dict[Tuple[str, str], str] = {
    ("time", "sleep"): (
        "parks a request worker; await, or let the scheduler's interval do the "
        "waiting"
    ),
    ("datetime", "utcnow"): (
        "returns a naive datetime; every column here is timestamptz, so use "
        "datetime.now(timezone.utc)"
    ),
    ("datetime", "today"): (
        "returns a naive local datetime; use datetime.now(timezone.utc)"
    ),
    ("date", "today"): (
        "reads the server's local calendar; derive the date from an aware "
        "datetime.now(timezone.utc)"
    ),
}

#: Why a bare ``datetime.now()`` is flagged under the cloud profile even though
#: reading the clock is exactly what this service is supposed to do.
NAIVE_NOW_REASON = (
    "datetime.now() with no timezone returns a naive datetime; compared against "
    "a timestamptz it is either a TypeError or a silent local-zone "
    "reinterpretation, and a role assignment's expiry is one of the things it is "
    "compared against. Pass timezone.utc"
)

#: Why :mod:`random` is refused outright in the cloud, seeded or not.
CLOUD_RANDOM_REASON = (
    "random is a Mersenne Twister and its output is predictable from a few "
    "hundred samples; credentials, tunnel keys and session tokens come from "
    "secrets"
)

#: The only member of :mod:`random` a simulation module may call directly.
ALLOWED_RANDOM_ATTR = "Random"


@dataclass(frozen=True)
class Profile:
    """The rule applied to one tree.  A tree gets a rule, never an exemption.

    Attributes:
        name: what to call this tree in a message.
        banned_pairs: ``(owner, attribute) -> why``, matched against the last two
            segments of the resolved dotted name.
        flag_naive_now: flag ``datetime.now()`` when it is called with no
            arguments.  Only useful where an *aware* ``now`` is allowed; the
            simulator and the hub ban ``datetime.now`` outright and never reach
            this.
        random_rule: ``"seeded"`` accepts ``random.Random(seed)`` and refuses
            everything else in the module; ``"forbidden"`` refuses the module
            entirely, because a reproducible secret is the defect rather than the
            goal.
    """

    name: str
    banned_pairs: Dict[Tuple[str, str], str]
    flag_naive_now: bool = False
    random_rule: str = "seeded"


#: Applied to ``sim/``, ``hub/``, ``tools/`` and anything outside the repository.
#: Outside-the-repo files keep this profile so the CI self-test, which writes a
#: violating module into a scratch directory, exercises the ordinary path.
STRICT_PROFILE = Profile(
    name="simulated time",
    banned_pairs=BANNED_PAIRS,
    flag_naive_now=False,
    random_rule="seeded",
)

#: Applied to ``cloud/``.
CLOUD_PROFILE = Profile(
    name="real time, used correctly",
    banned_pairs=CLOUD_BANNED_PAIRS,
    flag_naive_now=True,
    random_rule="forbidden",
)

#: ``top-level directory -> profile``.  Anything not named here is strict, which
#: is the safe default: a new tree is held to the simulator's rule until somebody
#: writes down an argument for why it should not be.
PROFILES: Dict[str, Profile] = {
    "cloud": CLOUD_PROFILE,
}


@dataclass(frozen=True)
class Violation:
    """One flagged call site."""

    path: Path
    line: int
    col: int
    expression: str
    reason: str

    def render(self, root: Optional[Path] = None) -> str:
        """``path:line:col: <call> -- <reason>``, the shape editors jump to."""
        shown: Path | str = self.path
        if root is not None:
            try:
                shown = self.path.relative_to(root)
            except ValueError:
                shown = self.path
        return f"{shown}:{self.line}:{self.col + 1}: {self.expression} -- {self.reason}"


def _dotted_name(node: ast.AST) -> Optional[str]:
    """``a.b.c`` for a Name/Attribute chain, or ``None`` for anything else.

    A call on a subscript or a function result (``clients[0].now()``) has no
    static dotted name, and guessing one would produce false positives on code
    that never touched the module in question.
    """
    parts: List[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _relative(path: Path) -> Optional[str]:
    """Repo-relative POSIX path, or None for a file outside the tree."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return None


def _root_of(path: Path) -> Optional[str]:
    """The top-level directory a file sits under, or None if it is outside."""
    relative = _relative(path)
    if relative is None:
        return None
    head, _, tail = relative.partition("/")
    return head if tail else None


def _noqa_applies(path: Path) -> bool:
    """May ``# noqa: wallclock`` suppress a finding in this file?

    Files outside the repository keep the hatch so the CI self-test -- which
    writes a violating module into a scratch directory -- exercises the ordinary
    path rather than a special case.
    """
    root = _root_of(path)
    return root is None or root in NOQA_ROOTS


def _allowed_classes(path: Path) -> Tuple[str, ...]:
    """Classes in this file whose bodies may read the host clock."""
    relative = _relative(path)
    if relative is None:
        return ()
    return WALLCLOCK_ALLOWED.get(relative, ())


def profile_for(path: Path) -> Profile:
    """Which rule this file is held to.  Strict unless a tree argues otherwise."""
    root = _root_of(path)
    if root is None:
        return STRICT_PROFILE
    return PROFILES.get(root, STRICT_PROFILE)


class _Checker(ast.NodeVisitor):
    """Collects import aliases, then judges every call against them."""

    def __init__(
        self, path: Path, lines: Sequence[str], profile: Optional[Profile] = None
    ) -> None:
        self.path = path
        self.lines = lines
        self.profile = profile if profile is not None else profile_for(path)
        self.violations: List[Violation] = []
        #: local name -> canonical dotted path it stands for.
        self.aliases: Dict[str, str] = {}
        self.noqa_applies = _noqa_applies(path)
        self.allowed_classes = _allowed_classes(path)
        #: Enclosing class names, outermost first.  Only the outermost matters:
        #: a nested helper class inside ``RealClock`` is still ``RealClock``'s
        #: code, and a class defined inside a function is not the allowance.
        self._classes: List[str] = []

    # ------------------------------------------------------------- classes

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._classes.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self._classes.pop()

    # ------------------------------------------------------------- imports

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            target = alias.name if alias.asname else alias.name.split(".")[0]
            self.aliases[local] = target
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        # A relative import cannot reach the stdlib, so it is never interesting.
        if node.level == 0 and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                self.aliases[local] = f"{node.module}.{alias.name}"
        self.generic_visit(node)

    # --------------------------------------------------------------- calls

    def visit_Call(self, node: ast.Call) -> None:
        dotted = _dotted_name(node.func)
        if dotted is not None:
            canonical = self._canonicalise(dotted)
            self._judge(node, dotted, canonical)
        self.generic_visit(node)

    def _canonicalise(self, dotted: str) -> str:
        """Rewrite the leading segment through the import aliases."""
        head, _, tail = dotted.partition(".")
        target = self.aliases.get(head)
        if target is None:
            return dotted
        return f"{target}.{tail}" if tail else target

    def _judge(self, node: ast.Call, written: str, canonical: str) -> None:
        segments = canonical.split(".")
        expression = f"{written}(...)"

        if len(segments) >= 2:
            pair = (segments[-2], segments[-1])
            reason = self.profile.banned_pairs.get(pair)
            if reason is not None:
                self._flag(node, expression, reason)
                return
            # Only reachable under a profile that permits an *aware* now: the
            # strict profile has ("datetime", "now") in its banned pairs and has
            # already returned above.
            if (
                self.profile.flag_naive_now
                and pair == ("datetime", "now")
                and not node.args
                and not node.keywords
            ):
                self._flag(node, expression, NAIVE_NOW_REASON)
                return

        if segments[0] == "random" and len(segments) >= 2:
            if self.profile.random_rule == "forbidden":
                self._flag(node, expression, CLOUD_RANDOM_REASON)
                return
            attribute = segments[1]
            if attribute != ALLOWED_RANDOM_ATTR:
                self._flag(
                    node,
                    expression,
                    "uses the shared unseeded random module; draw from "
                    "world.rng (a seeded random.Random) instead",
                )
            elif not node.args and not node.keywords:
                self._flag(
                    node,
                    expression,
                    "constructs an unseeded Random; pass an explicit seed so the "
                    "run reproduces",
                )

    # -------------------------------------------------------------- output

    def _flag(self, node: ast.Call, expression: str, reason: str) -> None:
        if self._in_allowed_class():
            return
        if self.noqa_applies and self._suppressed(node):
            return
        self.violations.append(
            Violation(
                path=self.path,
                line=node.lineno,
                col=node.col_offset,
                expression=expression,
                reason=reason,
            )
        )

    def _in_allowed_class(self) -> bool:
        """Is this call inside a class the file is allowed to have?"""
        return bool(self._classes) and self._classes[0] in self.allowed_classes

    def _suppressed(self, node: ast.Call) -> bool:
        """Does any line this call spans carry the escape hatch?"""
        first = node.lineno
        last = node.end_lineno or node.lineno
        for number in range(first, last + 1):
            if 1 <= number <= len(self.lines):
                if NOQA_MARKER in self.lines[number - 1]:
                    return True
        return False


def check_source(
    source: str, path: Path, profile: Optional[Profile] = None
) -> List[Violation]:
    """Every violation in one module's source text.

    Args:
        source: the module text.
        path: where it lives.  Decides which :class:`Profile` applies and whether
            the escape hatch is honoured.
        profile: override the profile ``path`` would select.  For tests of this
            checker; production callers pass nothing.

    Raises:
        SyntaxError: if the source will not parse.  A file that cannot be parsed
            cannot be cleared, so the caller must treat it as a failure rather
            than as an empty result.
    """
    tree = ast.parse(source, filename=str(path))
    checker = _Checker(path, source.splitlines(), profile)
    checker.visit(tree)
    return checker.violations


def _is_exempt(path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return bool(relative.parts) and relative.parts[0] in EXEMPT_DIRS


def check_file(path: Path) -> Tuple[List[Violation], Optional[str]]:
    """``(violations, error)`` for one file.  Exempt files report nothing."""
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [], f"{path}: cannot read: {exc}"
    try:
        found = check_source(source, path)
    except SyntaxError as exc:
        return [], f"{path}:{exc.lineno}: will not parse: {exc.msg}"
    if _is_exempt(path):
        return [], None
    return found, None


def _python_files(target: Path) -> List[Path]:
    if target.is_file():
        return [target] if target.suffix == ".py" else []
    found: List[Path] = []
    for candidate in sorted(target.rglob("*.py")):
        if SKIP_DIRS.isdisjoint(candidate.parts):
            found.append(candidate)
    return found


def check_paths(targets: Sequence[Path]) -> Tuple[List[Violation], List[str], int]:
    """``(violations, errors, files_scanned)`` across every target."""
    violations: List[Violation] = []
    errors: List[str] = []
    scanned = 0
    for target in targets:
        if not target.exists():
            errors.append(f"{target}: no such file or directory")
            continue
        for path in _python_files(target):
            scanned += 1
            found, error = check_file(path)
            violations.extend(found)
            if error is not None:
                errors.append(error)
    return violations, errors, scanned


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_no_wallclock",
        description=(
            "Ban wall-clock reads, sleeps and unseeded randomness from the "
            "simulator and the hub, so every scenario is reproducible and every "
            "hub timer is testable in virtual time; and ban naive datetimes, "
            "sleeps and predictable randomness from the cloud, where the clock "
            "is real but a naive timestamp or a guessable token is not."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help=f"files or directories to scan (default: {' '.join(DEFAULT_ROOTS)})",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="print nothing when the tree is clean",
    )
    args = parser.parse_args(argv)

    targets = list(args.paths) or [REPO_ROOT / name for name in DEFAULT_ROOTS]
    violations, errors, scanned = check_paths(targets)

    for error in errors:
        print(f"check_no_wallclock: {error}", file=sys.stderr)
    for violation in violations:
        print(violation.render(REPO_ROOT), file=sys.stderr)

    if violations or errors:
        in_hub = any(_root_of(v.path) == "hub" for v in violations)
        in_cloud = any(_root_of(v.path) == "cloud" for v in violations)
        remedy = (
            f"If an exception is genuinely correct, put {NOQA_MARKER!r} on the "
            "line and say why in a comment."
        )
        if in_cloud and not in_hub:
            # The cloud's rule is not "do not read the clock" and saying so would
            # send somebody looking for an injected clock that does not exist
            # here. It is: read it correctly, and take secrets from `secrets`.
            remedy = (
                "Under cloud/ the clock is real and reading it is fine -- what is "
                "banned is reading it *naively*. Use "
                "datetime.now(timezone.utc), not datetime.now() or "
                "datetime.utcnow(); take credentials and tokens from `secrets`, "
                f"never from `random`. If an exception is genuinely correct, put "
                f"{NOQA_MARKER!r} on the line and say why in a comment."
            )
        if in_hub:
            # Saying "add a noqa" to somebody holding a hub violation would be
            # advice that does not work, and worse, advice that sounds like the
            # ban is negotiable. It is not: the hub's timers run for weeks.
            allowed = ", ".join(
                f"{path}::{name}"
                for path, names in sorted(WALLCLOCK_ALLOWED.items())
                for name in names
            )
            remedy = (
                f"{NOQA_MARKER!r} does not apply under hub/. Every instant in "
                "the hub comes from the injected clock -- agent.clock and "
                "agent.every() -- so that a four-week appliance baseline can be "
                "tested in a second instead of in four weeks. The only code "
                f"permitted to read the host clock is: {allowed}."
            )
        # The one-line statement of the rule differs by tree, and printing the
        # simulator's version at somebody holding a cloud violation would send
        # them looking for a VirtualClock that is not there.
        if in_cloud and not in_hub:
            principle = (
                "The cloud reads the real clock, and must read it as an aware "
                "UTC instant -- a naive datetime meets a timestamptz column and "
                "is either an error or a silent five-and-a-half-hour lie. "
                "Anything an attacker must not guess comes from `secrets`."
            )
        else:
            principle = (
                "All simulated time comes from sim.clock.VirtualClock, all hub "
                "time from the injected Clock, and all randomness from a seeded "
                "random.Random -- code that sleeps or reads the host clock is "
                "neither reproducible nor testable."
            )
        print(
            f"\ncheck_no_wallclock: {len(violations)} violation(s) and "
            f"{len(errors)} unreadable file(s) across {scanned} file(s).\n"
            + principle
            + "\n"
            + remedy,
            file=sys.stderr,
        )
        return 1

    if not args.quiet:
        print(f"check_no_wallclock: {scanned} file(s) clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
