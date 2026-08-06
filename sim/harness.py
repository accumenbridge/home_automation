"""Scenario loading, execution and assertion.

A scenario is a YAML file that describes a story about a house: what happens,
when, and what must be true afterwards.  This module turns one of those files
into a running world with virtual devices in it, and checks the story.

Three decisions here are worth stating outright, because they are what separate
this from a log-replay test rig:

* **Actions and assertions merge into one time-ordered schedule.**  An assertion
  written ``at: "08:01"`` is evaluated at exactly 08:01 of virtual time, with the
  house in the state it is actually in at that instant.  It is not re-derived at
  the end of the run from a recorded log, because a log only contains what
  somebody thought to record; the live world contains everything.

* **``because:`` is mandatory.**  An assertion with no stated reason is not a
  specification -- it is a number somebody observed once and froze.  A scenario
  missing one fails to *load*, loudly, before a single second of virtual time
  passes.

* **Everything is validated up front.**  Action names are checked against the
  registry, their parameters against the function signatures, and every
  assertion subject is resolved against the built world before the clock moves.
  A typo is a startup error listing the valid alternatives, never a surprise
  ninety simulated days in.

Entity references resolve three ways, tried in order: a load alias from the
house config (``geyser``), an explicit ``device.entity`` (``db.relay1``), or a
bare object_id if exactly one device has it (``tank_level``).  A bare id that
several devices carry is an error naming the candidates -- silently taking the
first match would make an assertion about the wrong room look like a pass.
"""

from __future__ import annotations

import bisect
import inspect
import math
import re
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from sim.clock import DEFAULT_START, VirtualClock, parse_when
from sim.controller import Controller, NullController
from sim.devices import DEVICE_TYPES
from sim.devices.presence_node import (
    VirtualPresenceNode,
    coolix_words,
    decode_ir_code,
    encode_ir_code,
)
from sim.esphome_api import UNAVAILABLE, APIClient, APIError, Entity
from sim.world import World, load_alias_map
from sim.world.house import house_names

__all__ = [
    "SCENARIOS_DIR",
    "ScenarioError",
    "ScenarioLoadError",
    "EntityResolutionError",
    "ActionError",
    "MetricError",
    "Status",
    "Scenario",
    "TimelineAction",
    "AssertionSpec",
    "AssertionResult",
    "ScenarioResult",
    "Harness",
    "ACTIONS",
    "METRICS",
    "action",
    "parse_duration",
    "load_scenario",
    "load_scenario_mapping",
    "discover_scenarios",
    "run_scenario",
    "KNOWN_REQUIREMENTS",
]

#: Where the shipped scenarios live.  ``name`` must equal the file stem.
SCENARIOS_DIR = Path(__file__).resolve().parent / "scenarios"

#: Capabilities a scenario may declare in ``requires:``.  Phase 1 satisfies
#: none of them, so any scenario naming one reports PENDING.
KNOWN_REQUIREMENTS = frozenset({"hub"})

#: Events shown next to a failing assertion.  Fifteen is enough to see the
#: action that set up the failure without burying it.
EVENT_TAIL = 15

#: How often the metric recorder samples every load's cumulative counters.
#: Metrics are computed from these samples -- from what was *observed* -- and
#: never from the parameters that generated the behaviour.
METRIC_SAMPLE_PERIOD_S = 3600.0

#: Default comparison window for the windowed metrics.
DEFAULT_DUTY_WINDOW_S = 7 * 86400.0
DEFAULT_CYCLE_WINDOW_S = 86400.0


class ScenarioError(RuntimeError):
    """Base class for every harness failure."""


class ScenarioLoadError(ScenarioError):
    """A scenario file is malformed, incomplete or names something unknown."""


class EntityResolutionError(ScenarioError):
    """An entity reference matched nothing, or matched too much."""


class ActionError(ScenarioError):
    """An action could not be carried out against this house."""


class MetricError(ScenarioError):
    """A metric could not be computed from the history recorded so far."""


# --------------------------------------------------------------------- helpers


_DURATION_PATTERN = re.compile(r"([0-9]*\.?[0-9]+)\s*(ms|s|m|h|d|w)?", re.IGNORECASE)
_DURATION_UNITS = {
    "ms": 0.001,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}


def parse_duration(value: Any) -> float:
    """Seconds from ``"300ms"``, ``"90s"``, ``"1h30m"``, ``7`` or ``"7d"``.

    Distinct from :func:`sim.clock.parse_when`, which resolves an *instant*.
    This resolves a *length*, which is what ``interval:`` and the metric windows
    are, and it understands milliseconds because a wall switch bounces faster
    than a second.
    """
    if isinstance(value, bool):
        raise ValueError(f"{value!r} is not a duration")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"duration must be finite and >= 0, got {value!r}")
        return seconds

    text = str(value).strip().lower()
    if not text:
        raise ValueError("empty duration")
    total = 0.0
    position = 0
    matched = False
    while position < len(text):
        match = _DURATION_PATTERN.match(text, position)
        if match is None:
            raise ValueError(f"bad duration {value!r}")
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2) or "s"]
        position = match.end()
        matched = True
        while position < len(text) and text[position] in " \t":
            position += 1
    if not matched:
        raise ValueError(f"bad duration {value!r}")
    return total


_TRUE_WORDS = {"on", "true", "yes", "1", "closed_contact"}
_FALSE_WORDS = {"off", "false", "no", "0"}


def _as_bool(value: Any) -> Optional[bool]:
    """Coerce a YAML scalar to a bool, or ``None`` if it is not one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_WORDS:
            return True
        if text in _FALSE_WORDS:
            return False
    return None


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _loose_equal(observed: Any, expected: Any) -> bool:
    """Compare a YAML literal against a live state without being pedantic.

    ``state: "off"`` has to match a switch's ``False``, and ``count: 1`` has to
    match an ``int``.  Nothing here coerces across categories: a string only
    matches a bool if it is one of the words for one.
    """
    if isinstance(observed, bool) or isinstance(expected, bool):
        left, right = _as_bool(observed), _as_bool(expected)
        return left is not None and right is not None and left == right
    left_n, right_n = _as_number(observed), _as_number(expected)
    if left_n is not None and right_n is not None:
        return abs(left_n - right_n) < 1e-9
    return str(observed) == str(expected)


def _render(value: Any, *, boolean_words: Tuple[str, str] = ("on", "off")) -> str:
    """Human-readable rendering used in every expected/observed line."""
    if value is UNAVAILABLE:
        return "unavailable"
    if isinstance(value, bool):
        return boolean_words[0] if value else boolean_words[1]
    if isinstance(value, float):
        return f"{value:.6g}"
    if isinstance(value, str):
        return repr(value)
    return str(value)


def _fields_match(fields: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    _missing = object()
    for key, expected in where.items():
        observed = fields.get(key, _missing)
        if observed is _missing:
            return False
        if not _loose_equal(observed, expected):
            return False
    return True


# ------------------------------------------------------------ action registry


@dataclass(frozen=True)
class ActionSpec:
    """One registered action and the parameters it accepts."""

    name: str
    fn: Callable[..., None]

    @property
    def doc(self) -> str:
        return (self.fn.__doc__ or "").strip().splitlines()[0] if self.fn.__doc__ else ""

    def parameters(self) -> Dict[str, inspect.Parameter]:
        """Declared parameters, excluding the leading harness argument."""
        items = list(inspect.signature(self.fn).parameters.items())
        return dict(items[1:])

    def validate_params(self, params: Mapping[str, Any], where: str) -> None:
        """Raise :class:`ScenarioLoadError` if ``params`` do not fit the action.

        Checked at load time so a misspelled parameter is a startup error with
        the accepted names listed, rather than a ``TypeError`` raised in the
        middle of a fifty-six day run.
        """
        declared = self.parameters()
        accepts_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in declared.values()
        )
        named = {
            name
            for name, parameter in declared.items()
            if parameter.kind
            not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        }
        required = {
            name
            for name in named
            if declared[name].default is inspect.Parameter.empty
        }
        missing = sorted(required - set(params))
        unknown = [] if accepts_kwargs else sorted(set(params) - named)
        # Both halves are reported together because the common cause is one
        # typo, and being told only "missing: target" while ``targett`` sits
        # right there sends the reader looking for the wrong bug.
        problems: List[str] = []
        if missing:
            problems.append(f"missing required parameter(s) {missing}")
        if unknown:
            problems.append(f"unknown parameter(s) {unknown}")
        if problems:
            raise ScenarioLoadError(
                f"{where}: action {self.name!r} has {' and '.join(problems)}; "
                f"it accepts {sorted(named)}"
            )


#: Every action a timeline may name.  Populated by the :func:`action` decorator.
ACTIONS: Dict[str, ActionSpec] = {}


def action(name: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Register a timeline action under ``name``.

    The wrapped function takes the :class:`Harness` as its first argument and
    the scenario's parameters as keyword arguments.  Its signature *is* the
    schema: :meth:`ActionSpec.validate_params` reads it back at load time.
    """

    def decorate(fn: Callable[..., None]) -> Callable[..., None]:
        if name in ACTIONS:  # pragma: no cover - programmer error
            raise ValueError(f"duplicate action {name!r}")
        ACTIONS[name] = ActionSpec(name=name, fn=fn)
        return fn

    return decorate


# ----------------------------------------------------------- scenario schema


_TOP_LEVEL_KEYS = frozenset(
    {
        "name",
        "description",
        "house",
        "start",
        "tick",
        "seed",
        "requires",
        "overrides",
        "timeline",
        "assertions",
    }
)

_TIMELINE_KEYS = frozenset({"at", "action"})

SUBJECT_KEYS: Tuple[str, ...] = ("entity", "world", "event", "metric", "alert")
PREDICATE_KEYS: Tuple[str, ...] = (
    "state",
    "unavailable",
    "available",
    "min",
    "max",
    "approx",
    "count",
    "never",
)
_ASSERTION_KEYS = (
    frozenset({"at", "because", "tol", "where"})
    | frozenset(SUBJECT_KEYS)
    | frozenset(PREDICATE_KEYS)
)

#: Which predicates make sense against which subject.  Enforced at load time so
#: ``entity: geyser, count: 1`` is rejected as meaningless rather than silently
#: ignored -- an ignored predicate is an assertion that cannot fail.
_ALLOWED_PREDICATES: Dict[str, frozenset] = {
    "entity": frozenset({"state", "unavailable", "available", "min", "max", "approx"}),
    "world": frozenset({"state", "min", "max", "approx"}),
    "event": frozenset({"count", "never", "min", "max"}),
    "metric": frozenset({"min", "max", "approx"}),
    "alert": frozenset({"count", "never", "min", "max"}),
}
_ALLOWS_WHERE = frozenset({"event", "alert"})


@dataclass(frozen=True)
class TimelineAction:
    """One thing that happens, at one instant."""

    at: Any
    name: str
    params: Dict[str, Any]
    index: int

    def __str__(self) -> str:  # pragma: no cover - formatting aid
        detail = " ".join(f"{k}={v!r}" for k, v in self.params.items())
        return f"{self.name} {detail}".rstrip()


@dataclass(frozen=True)
class AssertionSpec:
    """One thing that must be true, at one instant, for one stated reason."""

    at: Any
    subject: str
    target: Any
    predicates: Dict[str, Any]
    because: str
    where: Dict[str, Any]
    index: int

    def describe_subject(self) -> str:
        return f"{self.subject} {self.target!r}"


@dataclass(frozen=True)
class Scenario:
    """A loaded, validated scenario."""

    name: str
    description: str
    house: str
    start: datetime
    tick: float
    seed: int
    requires: Tuple[str, ...]
    overrides: Dict[str, Any]
    timeline: Tuple[TimelineAction, ...]
    assertions: Tuple[AssertionSpec, ...]
    path: Optional[Path] = None

    @property
    def pending(self) -> bool:
        """Does this scenario need something Phase 1 does not have?"""
        return bool(self.requires)


def load_scenario_mapping(
    raw: Mapping[str, Any], *, name: Optional[str] = None, path: Optional[Path] = None
) -> Scenario:
    """Validate one scenario mapping into a :class:`Scenario`.

    Every problem is raised as a :class:`ScenarioLoadError` naming the offending
    entry, because the alternative -- a scenario that loads and then quietly
    asserts nothing -- is indistinguishable from a scenario that passes.
    """
    where = f"scenario {name or raw.get('name') or path or '<inline>'}"
    if not isinstance(raw, Mapping):
        raise ScenarioLoadError(f"{where}: must be a mapping, got {type(raw).__name__}")

    unknown = sorted(set(raw) - _TOP_LEVEL_KEYS)
    if unknown:
        raise ScenarioLoadError(
            f"{where}: unknown key(s) {unknown}; a scenario has "
            f"{sorted(_TOP_LEVEL_KEYS)}"
        )

    scenario_name = str(raw.get("name") or name or "")
    if not scenario_name:
        raise ScenarioLoadError(f"{where}: needs a 'name'")
    if name is not None and scenario_name != name:
        raise ScenarioLoadError(
            f"{where}: name {scenario_name!r} does not match the file stem "
            f"{name!r}; the runner selects scenarios by stem, so the two must agree"
        )

    house = str(raw.get("house") or "default")
    if house not in house_names():
        raise ScenarioLoadError(
            f"{where}: unknown house {house!r}; have {house_names()}"
        )

    start_value = raw.get("start")
    if start_value is None:
        start = DEFAULT_START
    else:
        try:
            start = parse_when(start_value, reference=DEFAULT_START, origin=DEFAULT_START)
        except (ValueError, TypeError) as exc:
            raise ScenarioLoadError(f"{where}: bad 'start' {start_value!r}: {exc}") from None

    try:
        tick = float(raw.get("tick", 1.0))
    except (TypeError, ValueError):
        raise ScenarioLoadError(f"{where}: 'tick' must be a number") from None
    if not math.isfinite(tick) or tick <= 0.0:
        raise ScenarioLoadError(f"{where}: 'tick' must be a positive number, got {tick!r}")

    try:
        seed = int(raw.get("seed", 0))
    except (TypeError, ValueError):
        raise ScenarioLoadError(f"{where}: 'seed' must be an integer") from None

    requires_raw = raw.get("requires") or []
    if not isinstance(requires_raw, (list, tuple)):
        raise ScenarioLoadError(f"{where}: 'requires' must be a list")
    requires = tuple(str(item) for item in requires_raw)
    unknown_requirements = sorted(set(requires) - KNOWN_REQUIREMENTS)
    if unknown_requirements:
        raise ScenarioLoadError(
            f"{where}: unknown requirement(s) {unknown_requirements}; "
            f"known requirements are {sorted(KNOWN_REQUIREMENTS)}"
        )

    overrides = raw.get("overrides") or {}
    if not isinstance(overrides, Mapping):
        raise ScenarioLoadError(f"{where}: 'overrides' must be a mapping")

    timeline = _load_timeline(raw.get("timeline") or [], where)
    assertions = _load_assertions(raw.get("assertions") or [], where)
    if not assertions:
        raise ScenarioLoadError(
            f"{where}: has no assertions. A scenario that asserts nothing cannot "
            "fail, and a test that cannot fail is not a test."
        )

    return Scenario(
        name=scenario_name,
        description=str(raw.get("description") or ""),
        house=house,
        start=start,
        tick=tick,
        seed=seed,
        requires=requires,
        overrides=dict(overrides),
        timeline=timeline,
        assertions=assertions,
        path=path,
    )


def _load_timeline(entries: Any, where: str) -> Tuple[TimelineAction, ...]:
    if not isinstance(entries, list):
        raise ScenarioLoadError(f"{where}: 'timeline' must be a list")
    out: List[TimelineAction] = []
    for index, entry in enumerate(entries):
        label = f"{where} timeline[{index}]"
        if not isinstance(entry, Mapping):
            raise ScenarioLoadError(f"{label}: must be a mapping")
        if "at" not in entry:
            raise ScenarioLoadError(f"{label}: needs an 'at'")
        name = entry.get("action")
        if not name:
            raise ScenarioLoadError(f"{label}: needs an 'action'")
        name = str(name)
        if name not in ACTIONS:
            raise ScenarioLoadError(
                f"{label}: unknown action {name!r}; valid actions are "
                f"{sorted(ACTIONS)}"
            )
        params = {
            key: value for key, value in entry.items() if key not in _TIMELINE_KEYS
        }
        ACTIONS[name].validate_params(params, label)
        _check_time_expression(entry["at"], label)
        out.append(
            TimelineAction(at=entry["at"], name=name, params=params, index=index)
        )
    return tuple(out)


def _load_assertions(entries: Any, where: str) -> Tuple[AssertionSpec, ...]:
    if not isinstance(entries, list):
        raise ScenarioLoadError(f"{where}: 'assertions' must be a list")
    out: List[AssertionSpec] = []
    for index, entry in enumerate(entries):
        label = f"{where} assertions[{index}]"
        if not isinstance(entry, Mapping):
            raise ScenarioLoadError(f"{label}: must be a mapping")

        unknown = sorted(set(entry) - _ASSERTION_KEYS)
        if unknown:
            raise ScenarioLoadError(
                f"{label}: unknown key(s) {unknown}; an assertion has "
                f"{sorted(_ASSERTION_KEYS)}"
            )
        if "at" not in entry:
            raise ScenarioLoadError(f"{label}: needs an 'at'")
        _check_time_expression(entry["at"], label)

        because = entry.get("because")
        if not because or not str(because).strip():
            raise ScenarioLoadError(
                f"{label}: has no 'because'. Every assertion must state why it is "
                "true -- an assertion with no stated reason is not a specification, "
                "it is a number somebody once observed."
            )

        subjects = [key for key in SUBJECT_KEYS if key in entry]
        if len(subjects) != 1:
            raise ScenarioLoadError(
                f"{label}: needs exactly one of {list(SUBJECT_KEYS)}, got "
                f"{subjects or 'none'}"
            )
        subject = subjects[0]

        predicates = {key: entry[key] for key in PREDICATE_KEYS if key in entry}
        if not predicates:
            raise ScenarioLoadError(
                f"{label}: states a subject but nothing about it; add one of "
                f"{list(PREDICATE_KEYS)}"
            )
        illegal = sorted(set(predicates) - _ALLOWED_PREDICATES[subject])
        if illegal:
            raise ScenarioLoadError(
                f"{label}: predicate(s) {illegal} mean nothing about a "
                f"{subject!r} subject; it accepts "
                f"{sorted(_ALLOWED_PREDICATES[subject])}"
            )
        if "approx" in predicates:
            if "tol" not in entry:
                raise ScenarioLoadError(
                    f"{label}: 'approx' needs a 'tol'. An approximate comparison "
                    "with an unstated tolerance is an exact one wearing a disguise."
                )
            if _as_number(entry["tol"]) is None:
                raise ScenarioLoadError(f"{label}: 'tol' must be a number")
            predicates["tol"] = float(entry["tol"])
        elif "tol" in entry:
            raise ScenarioLoadError(f"{label}: 'tol' only means something with 'approx'")

        where_clause = entry.get("where") or {}
        if where_clause and subject not in _ALLOWS_WHERE:
            raise ScenarioLoadError(
                f"{label}: 'where' filters event fields, so it only applies to "
                f"{sorted(_ALLOWS_WHERE)} subjects, not {subject!r}"
            )
        if not isinstance(where_clause, Mapping):
            raise ScenarioLoadError(f"{label}: 'where' must be a mapping")

        if subject == "metric":
            _check_metric_spec(str(entry[subject]), label)

        out.append(
            AssertionSpec(
                at=entry["at"],
                subject=subject,
                target=entry[subject],
                predicates=predicates,
                because=str(because).strip(),
                where=dict(where_clause),
                index=index,
            )
        )
    return tuple(out)


def _check_time_expression(value: Any, label: str) -> None:
    try:
        parse_when(value, reference=DEFAULT_START, origin=DEFAULT_START)
    except (ValueError, TypeError) as exc:
        raise ScenarioLoadError(f"{label}: bad 'at' {value!r}: {exc}") from None


def load_scenario(path: Path) -> Scenario:
    """Load and validate one scenario file.  The stem is the scenario name."""
    path = Path(path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except OSError as exc:
        raise ScenarioLoadError(f"cannot read {path}: {exc}") from None
    except yaml.YAMLError as exc:
        raise ScenarioLoadError(f"{path} is not valid YAML: {exc}") from None
    if raw is None:
        raise ScenarioLoadError(f"{path} is empty")
    if not isinstance(raw, Mapping):
        raise ScenarioLoadError(f"{path} must contain a mapping")
    return load_scenario_mapping(raw, name=path.stem, path=path)


def discover_scenarios(directory: Optional[Path] = None) -> List[Path]:
    """Every scenario file under ``directory``, in a stable order."""
    root = Path(directory or SCENARIOS_DIR)
    return sorted(root.glob("*.yaml"))


# ------------------------------------------------------------------- metrics


class MetricRecorder:
    """Samples every load's cumulative counters onto a history.

    Metrics are computed from this history and from nothing else.  A duty-cycle
    baseline read back out of the parameter that generated the duty proves only
    that the parameter exists; measuring it from recorded runtime is the same
    arithmetic the hub will do against a real fridge.
    """

    def __init__(self, world: World, *, period: float = METRIC_SAMPLE_PERIOD_S) -> None:
        self.world = world
        self.period = float(period)
        self._times: Dict[str, List[float]] = {}
        self._runtime: Dict[str, List[float]] = {}
        self._energy: Dict[str, List[float]] = {}
        self._starts: Dict[str, List[int]] = {}
        for name in world.loads:
            self._times[name] = []
            self._runtime[name] = []
            self._energy[name] = []
            self._starts[name] = []
        self.sample()

    def sample(self) -> None:
        now = self.world.clock.monotonic()
        for name, load in self.world.loads.items():
            times = self._times[name]
            if times and now <= times[-1]:
                continue
            times.append(now)
            self._runtime[name].append(load.runtime_s)
            self._energy[name].append(load.energy_wh)
            self._starts[name].append(load.start_count)

    def start(self) -> None:
        self.world.clock.every(self.period, self.sample, name="metric-recorder")

    # ----------------------------------------------------------------- queries

    def _series(self, load: str, table: Dict[str, List[Any]]) -> List[Any]:
        try:
            return table[load]
        except KeyError:
            raise MetricError(
                f"no load {load!r}; have {sorted(self._times)}"
            ) from None

    def _at(self, load: str, table: Dict[str, List[Any]], when: float) -> float:
        """Cumulative counter at virtual second ``when``, linearly interpolated."""
        times = self._series(load, self._times)
        values = self._series(load, table)
        if not times:  # pragma: no cover - recorder always samples at build
            raise MetricError(f"no history recorded for {load!r}")
        if when <= times[0]:
            return float(values[0])
        if when >= times[-1]:
            return float(values[-1])
        index = bisect.bisect_right(times, when) - 1
        t0, t1 = times[index], times[index + 1]
        v0, v1 = float(values[index]), float(values[index + 1])
        if t1 <= t0:  # pragma: no cover - identical samples
            return v0
        return v0 + (v1 - v0) * (when - t0) / (t1 - t0)

    def duty_between(self, load: str, t0: float, t1: float) -> float:
        if t1 <= t0:
            raise MetricError(f"duty window for {load!r} has no length")
        run = self._at(load, self._runtime, t1) - self._at(load, self._runtime, t0)
        return max(0.0, min(1.0, run / (t1 - t0)))

    def runtime_between(self, load: str, t0: float, t1: float) -> float:
        return max(
            0.0, self._at(load, self._runtime, t1) - self._at(load, self._runtime, t0)
        )

    def energy_between(self, load: str, t0: float, t1: float) -> float:
        return max(
            0.0, self._at(load, self._energy, t1) - self._at(load, self._energy, t0)
        )

    def starts_between(self, load: str, t0: float, t1: float) -> float:
        return max(
            0.0, self._at(load, self._starts, t1) - self._at(load, self._starts, t0)
        )


MetricFn = Callable[["Harness", str, Optional[float]], float]
METRICS: Dict[str, MetricFn] = {}


def _metric(name: str) -> Callable[[MetricFn], MetricFn]:
    def decorate(fn: MetricFn) -> MetricFn:
        METRICS[name] = fn
        return fn

    return decorate


@_metric("duty_cycle_change")
def _duty_cycle_change(harness: "Harness", load: str, window: Optional[float]) -> float:
    """Fractional rise in measured duty against the run's first window.

    ``0.20`` means "the compressor is running twenty percent longer than it did
    in the first week", which is the vitals signal a worn door seal produces.
    Both halves are measured off the recorder, so this number is what a hub
    watching the same appliance would compute.
    """
    span = window or DEFAULT_DUTY_WINDOW_S
    recorder = harness.metrics
    now = harness.clock.monotonic()
    if now < 2.0 * span:
        raise MetricError(
            f"duty_cycle_change:{load} needs two full windows of history "
            f"({2.0 * span:.0f} s); the run is only {now:.0f} s old"
        )
    baseline = recorder.duty_between(load, 0.0, span)
    current = recorder.duty_between(load, now - span, now)
    if baseline <= 0.0:
        raise MetricError(
            f"duty_cycle_change:{load}: the baseline window recorded no runtime, "
            "so there is nothing to compare against"
        )
    return current / baseline - 1.0


@_metric("cycles_per_hour")
def _cycles_per_hour(harness: "Harness", load: str, window: Optional[float]) -> float:
    """Compressor starts per hour over the trailing window (default 24 h)."""
    now = harness.clock.monotonic()
    span = min(window or DEFAULT_CYCLE_WINDOW_S, now)
    if span <= 0.0:
        raise MetricError(f"cycles_per_hour:{load}: the run has no elapsed time yet")
    return harness.metrics.starts_between(load, now - span, now) * 3600.0 / span


@_metric("energy_kwh")
def _energy_kwh(harness: "Harness", load: str, window: Optional[float]) -> float:
    """Energy the load consumed, over the trailing window or the whole run."""
    now = harness.clock.monotonic()
    start = 0.0 if window is None else max(0.0, now - window)
    return harness.metrics.energy_between(load, start, now) / 1000.0


@_metric("runtime_s")
def _runtime_s(harness: "Harness", load: str, window: Optional[float]) -> float:
    """Seconds the load actually ran, over the trailing window or the run."""
    now = harness.clock.monotonic()
    start = 0.0 if window is None else max(0.0, now - window)
    return harness.metrics.runtime_between(load, start, now)


def _parse_metric_spec(spec: str) -> Tuple[str, str, Optional[float]]:
    parts = str(spec).split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ScenarioLoadError(
            f"metric {spec!r} must be '<name>:<load>' or '<name>:<load>:<window>'; "
            f"names are {sorted(METRICS)}"
        )
    family, load = parts[0].strip(), parts[1].strip()
    if family not in METRICS:
        raise ScenarioLoadError(
            f"unknown metric {family!r} in {spec!r}; valid metrics are {sorted(METRICS)}"
        )
    window: Optional[float] = None
    if len(parts) == 3:
        try:
            window = parse_duration(parts[2])
        except ValueError as exc:
            raise ScenarioLoadError(f"metric {spec!r}: bad window: {exc}") from None
    return family, load, window


def _check_metric_spec(spec: str, label: str) -> None:
    try:
        _parse_metric_spec(spec)
    except ScenarioLoadError as exc:
        raise ScenarioLoadError(f"{label}: {exc}") from None


# ------------------------------------------------------------------- results


class Status(str, Enum):
    """How a scenario finished."""

    PASS = "PASS"
    FAIL = "FAIL"
    PENDING = "PENDING"
    ERROR = "ERROR"


@dataclass
class AssertionResult:
    """One evaluated assertion, and everything needed to explain a failure."""

    spec: AssertionSpec
    at: datetime
    ok: bool
    expected: str
    observed: str
    events: Tuple[str, ...] = ()

    def report(self, scenario: str) -> str:
        """The block printed for a failing assertion.

        Deliberately self-contained: scenario, virtual timestamp, what was
        expected, what was seen, why it was supposed to be true, and the last
        few things that happened in the house.  Somebody reading only this
        should not have to open the YAML to know what broke.
        """
        lines = [
            f"FAIL {scenario}",
            f"  at        {self.at:%Y-%m-%d %H:%M:%S.%f} ({self.at.tzname()})",
            f"  expected  {self.expected}",
            f"  observed  {self.observed}",
            f"  because   {self.spec.because}",
        ]
        if self.events:
            lines.append(f"  last {len(self.events)} world events:")
            lines.extend(f"    {line}" for line in self.events)
        return "\n".join(lines)


@dataclass
class ScenarioResult:
    """The outcome of running (or declining to run) one scenario."""

    scenario: Scenario
    status: Status
    checks: List[AssertionResult] = field(default_factory=list)
    error: Optional[str] = None
    virtual_span_s: float = 0.0

    @property
    def failures(self) -> List[AssertionResult]:
        return [check for check in self.checks if not check.ok]

    @property
    def name(self) -> str:
        return self.scenario.name

    def summary_line(self) -> str:
        if self.status is Status.PENDING:
            detail = f"requires {list(self.scenario.requires)} -- not available in Phase 1"
        elif self.status is Status.ERROR:
            first = (self.error or "").strip().splitlines()
            detail = first[-1] if first else "errored"
        elif self.status is Status.FAIL:
            detail = f"{len(self.failures)} of {len(self.checks)} assertions failed"
        else:
            detail = (
                f"{len(self.checks)} assertions over "
                f"{_span_text(self.virtual_span_s)} of virtual time"
            )
        return f"{self.status.value:<7} {self.scenario.name:<42} {detail}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.scenario.name,
            "status": self.status.value,
            "description": self.scenario.description,
            "requires": list(self.scenario.requires),
            "assertions": len(self.checks),
            "failed": len(self.failures),
            "virtual_span_s": round(self.virtual_span_s, 3),
            "error": self.error,
            "failures": [
                {
                    "at": check.at.isoformat(),
                    "expected": check.expected,
                    "observed": check.observed,
                    "because": check.spec.because,
                }
                for check in self.failures
            ],
        }


def _span_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


# ------------------------------------------------------------------- harness


@dataclass(frozen=True)
class _Step:
    """One entry of the merged schedule."""

    at: datetime
    order: Tuple[int, int]
    action: Optional[TimelineAction] = None
    assertion: Optional[AssertionSpec] = None


class Harness:
    """One scenario, one world, one clock, run to completion.

    Args:
        scenario: the loaded scenario.
        controller: the controller to attach.  Phase 1 attaches
            :class:`~sim.controller.NullController`, which is a positive
            statement: whatever the scenario proves, it proves about the devices
            alone.
    """

    def __init__(
        self,
        scenario: Scenario,
        *,
        controller: Optional[Controller] = None,
    ) -> None:
        self.scenario = scenario
        self.controller: Controller = controller or NullController()
        self.clock = VirtualClock(start=scenario.start, max_step=scenario.tick)

        overrides = dict(scenario.overrides)
        # The scenario's tick is the world's physics tick and the clock's
        # max_step at once; a world integrating faster or slower than the clock
        # steps would make a long scenario and a short one describe different
        # houses.
        overrides["tick"] = scenario.tick
        self.world = World.from_house(
            scenario.house, self.clock, seed=scenario.seed, overrides=overrides
        )
        self.aliases = load_alias_map(self.world.config)

        self.devices: Dict[str, Any] = {}
        self.clients: Dict[str, APIClient] = {}
        #: Devices a scenario has deliberately cut the supply to, so the
        #: mains-follows-supply sync does not helpfully switch them back on.
        self._forced_off: set = set()
        #: Open caretaker visits, keyed by person, for ``nfc.tap``.
        self._nfc_open: Dict[str, datetime] = {}

        self.world.start()
        self._build_devices()
        self.metrics = MetricRecorder(self.world)
        self.metrics.start()
        self._connect_clients()
        self.clock.every(
            scenario.tick, self._sync_device_power, name="harness-supply-sync"
        )
        self.controller.attach(self.world, self.clients)

    # ------------------------------------------------------------------ build

    def _build_devices(self) -> None:
        for name, spec in (self.world.config.get("devices") or {}).items():
            spec = dict(spec or {})
            device_type = spec.get("type")
            factory = DEVICE_TYPES.get(str(device_type))
            if factory is None:
                raise ScenarioError(
                    f"{self.scenario.name}: device {name!r} has type "
                    f"{device_type!r}; known types are {sorted(DEVICE_TYPES)}"
                )
            device = factory(name, self.world, config=spec)
            self.world.register_device(device)
            self.devices[name] = device

    def _connect_clients(self) -> None:
        """Give every device a native-API client, as a live hub would.

        Connected up front and left to reconnect on its own: a scenario that
        drops the radio is then dropping a *real* connection rather than
        arranging for one never to have existed, and the reconnect backoff a
        drop scenario measures is the one aioesphomeapi actually uses.
        """
        for name, device in self.devices.items():
            client = APIClient(device.api, clock=self.clock)
            client.enable_auto_reconnect()
            try:
                client.connect()
            except APIError:  # pragma: no cover - a device built with no radio
                pass
            self.clients[name] = client

    def _sync_device_power(self) -> None:
        """Follow the house supply with every node's own power rail.

        The nodes are powered from the circuits they switch.  A KSEB cut takes
        the ESP32s with it, and that is the whole reason a post-outage relay
        policy exists; a simulator that left them running would have the
        contactor hold its command straight through the outage and the geyser
        scenario would prove nothing.  A node the scenario has explicitly cut
        (its own MCB tripped) is left alone.
        """
        supply = self.world.grid.supply_present
        for name, device in self.devices.items():
            wanted = supply and name not in self._forced_off
            if wanted and not device.powered:
                device.power_restore()
            elif not wanted and device.powered:
                device.power_loss()

    # -------------------------------------------------------------- resolving

    def device(self, name: str) -> Any:
        try:
            return self.devices[name]
        except KeyError:
            raise EntityResolutionError(
                f"no device {name!r} in house {self.scenario.house!r}; "
                f"have {sorted(self.devices)}"
            ) from None

    def resolve_entity(self, reference: str) -> Tuple[Any, Entity]:
        """Resolve an entity reference to ``(device, entity)``.

        Tried in order: a load alias from the house config, an explicit
        ``device.entity``, then a bare object_id.  A bare id carried by more
        than one device raises rather than picking one -- ``relay1`` exists on
        every switch module in the house, and silently taking the first would
        make an assertion about the wrong room read as a pass.
        """
        text = str(reference).strip()
        if not text:
            raise EntityResolutionError("empty entity reference")

        alias = self.aliases.get(text)
        if alias is not None:
            device_name, object_id = alias
            device = self.device(device_name)
            return device, self._entity_of(device, object_id, text)

        if "." in text:
            device_name, _, object_id = text.partition(".")
            device = self.device(device_name)
            return device, self._entity_of(device, object_id, text)

        matches = [
            (device, device.api.entities[text])
            for device in self.devices.values()
            if text in device.api.entities
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise EntityResolutionError(
                f"cannot resolve entity {text!r}: it is not a load alias "
                f"({sorted(self.aliases)}), not a 'device.entity' reference, and no "
                f"device has an entity with that object_id"
            )
        candidates = sorted(f"{device.name}.{text}" for device, _ in matches)
        raise EntityResolutionError(
            f"entity {text!r} is ambiguous -- {len(candidates)} devices carry it: "
            f"{candidates}. Name the device explicitly."
        )

    def _entity_of(self, device: Any, object_id: str, reference: str) -> Entity:
        try:
            return device.api.entity(object_id)
        except KeyError:
            raise EntityResolutionError(
                f"cannot resolve entity {reference!r}: device {device.name!r} has no "
                f"entity {object_id!r}; it has {sorted(device.api.entities)}"
            ) from None

    def resolve_channel_device(self, reference: str) -> Tuple[Any, Entity]:
        """Resolve a reference that must name a switchable entity."""
        device, entity = self.resolve_entity(reference)
        if entity.command_handler is None:
            raise ActionError(
                f"{reference!r} resolves to {device.name}.{entity.object_id}, which "
                "accepts no commands"
            )
        return device, entity

    def _device_targets(self, target: str) -> List[Any]:
        if str(target).strip().lower() in ("all", "*"):
            return list(self.devices.values())
        return [self.device(str(target))]

    def metric(self, spec: str) -> float:
        family, load, window = _parse_metric_spec(spec)
        if load not in self.world.loads:
            raise MetricError(
                f"metric {spec!r}: no load {load!r}; have {sorted(self.world.loads)}"
            )
        # Take a sample now so the window's near end is this instant rather than
        # the last hourly point.  Without it a metric read two minutes into a run
        # would interpolate against a single sample taken at t=0 and report zero.
        self.metrics.sample()
        return METRICS[family](self, load, window)

    # -------------------------------------------------------------- preflight

    def preflight(self) -> None:
        """Resolve every assertion subject before the clock moves.

        A misspelled entity or world path is a defect in the scenario, and the
        only useful moment to say so is before the run rather than eight
        simulated weeks into it.
        """
        for spec in self.scenario.assertions:
            label = f"{self.scenario.name} assertions[{spec.index}]"
            if spec.subject == "entity":
                try:
                    self.resolve_entity(str(spec.target))
                except EntityResolutionError as exc:
                    raise ScenarioLoadError(f"{label}: {exc}") from None
            elif spec.subject == "world":
                try:
                    self.world.resolve(str(spec.target))
                except KeyError as exc:
                    raise ScenarioLoadError(f"{label}: {exc}") from None
            elif spec.subject == "metric":
                family, load, _window = _parse_metric_spec(str(spec.target))
                if load not in self.world.loads:
                    raise ScenarioLoadError(
                        f"{label}: metric {spec.target!r} names no load {load!r}; "
                        f"have {sorted(self.world.loads)}"
                    )

    # ----------------------------------------------------------------- running

    def schedule(self) -> List[_Step]:
        """Merge timeline and assertions into one time-ordered schedule.

        Times resolve against a running reference within each block, so ``+90s``
        means ninety seconds after the previous entry in that block and
        ``"D14 06:00"`` means day fourteen of the scenario.  At the same instant
        the timeline runs first: an action written at 08:01 happens *at* 08:01,
        and an assertion written at 08:01 reads the house after it.
        """
        steps: List[_Step] = []

        reference = self.clock.start
        for entry in self.scenario.timeline:
            reference = parse_when(
                entry.at, reference=reference, origin=self.clock.start
            )
            steps.append(_Step(at=reference, order=(0, entry.index), action=entry))

        reference = self.clock.start
        for spec in self.scenario.assertions:
            reference = parse_when(
                spec.at, reference=reference, origin=self.clock.start
            )
            steps.append(_Step(at=reference, order=(1, spec.index), assertion=spec))

        steps.sort(key=lambda step: (step.at, step.order))
        return steps

    def run(self) -> ScenarioResult:
        """Execute the merged schedule and return the result."""
        self.preflight()
        checks: List[AssertionResult] = []
        for step in self.schedule():
            self.clock.advance_to(step.at)
            if step.action is not None:
                self._perform(step.action)
            else:
                assert step.assertion is not None
                checks.append(self._check(step.assertion))

        status = Status.FAIL if any(not check.ok for check in checks) else Status.PASS
        return ScenarioResult(
            scenario=self.scenario,
            status=status,
            checks=checks,
            virtual_span_s=self.clock.elapsed,
        )

    def _perform(self, entry: TimelineAction) -> None:
        spec = ACTIONS[entry.name]
        self.world.log_event("action", name=entry.name, **entry.params)
        try:
            spec.fn(self, **entry.params)
        except ScenarioError:
            raise
        except Exception as exc:
            raise ActionError(
                f"{self.scenario.name}: action {entry.name} "
                f"{entry.params} failed: {type(exc).__name__}: {exc}"
            ) from exc

    def close(self) -> None:
        self.controller.detach()
        self.world.stop()

    # -------------------------------------------------------------- assertion

    def _check(self, spec: AssertionSpec) -> AssertionResult:
        # Integrate the partial interval since the last physics tick so the
        # assertion reads the house at this instant rather than as it was at the
        # last whole tick.
        self.world.integrate_now()
        try:
            ok, expected, observed = self._evaluate(spec)
        except (MetricError, EntityResolutionError, KeyError) as exc:
            ok = False
            expected = f"{spec.describe_subject()} {dict(spec.predicates)}"
            observed = f"could not be evaluated: {exc}"
        return AssertionResult(
            spec=spec,
            at=self.clock.now,
            ok=ok,
            expected=expected,
            observed=observed,
            events=() if ok else tuple(str(e) for e in self.world.recent_events(EVENT_TAIL)),
        )

    def _evaluate(self, spec: AssertionSpec) -> Tuple[bool, str, str]:
        if spec.subject == "entity":
            device, entity = self.resolve_entity(str(spec.target))
            label = f"entity {spec.target!r} ({device.name}.{entity.object_id})"
            return self._check_value(spec, label, entity.state, ("on", "off"))
        if spec.subject == "world":
            value = self.world.resolve(str(spec.target))
            label = f"world {spec.target!r}"
            return self._check_value(spec, label, value, ("true", "false"))
        if spec.subject == "metric":
            value = self.metric(str(spec.target))
            label = f"metric {spec.target!r}"
            return self._check_value(spec, label, value, ("true", "false"))
        if spec.subject == "event":
            matched = [
                event
                for event in self.world.events_of(str(spec.target))
                if _fields_match(event.fields, spec.where)
            ]
            return self._check_count(spec, f"event {spec.target!r}", matched)
        if spec.subject == "alert":
            matched = [
                alert
                for alert in self.controller.alerts()
                if _loose_equal(alert.get("type", alert.get("kind")), spec.target)
                and _fields_match(alert, spec.where)
            ]
            return self._check_count(spec, f"alert {spec.target!r}", matched)
        raise ScenarioError(f"unknown subject {spec.subject!r}")  # pragma: no cover

    def _check_value(
        self,
        spec: AssertionSpec,
        label: str,
        observed: Any,
        words: Tuple[str, str],
    ) -> Tuple[bool, str, str]:
        expectations: List[str] = []
        ok = True
        notes: List[str] = []
        predicates = spec.predicates

        if "unavailable" in predicates:
            want = bool(predicates["unavailable"])
            expectations.append("unavailable" if want else "available")
            if (observed is UNAVAILABLE) != want:
                ok = False
        if "available" in predicates:
            want = bool(predicates["available"])
            expectations.append("available" if want else "unavailable")
            if (observed is not UNAVAILABLE) != want:
                ok = False
        if "state" in predicates:
            expectations.append(f"state == {_render(predicates['state'], boolean_words=words)}")
            if observed is UNAVAILABLE or not _loose_equal(observed, predicates["state"]):
                ok = False

        numeric_keys = [key for key in ("min", "max", "approx") if key in predicates]
        if numeric_keys:
            number = _as_number(observed)
            if number is None:
                ok = False
                notes.append(
                    "not a number"
                    if observed is not UNAVAILABLE
                    else "unavailable, so no bound can be checked"
                )
            for key in numeric_keys:
                bound = float(predicates[key])
                if key == "min":
                    expectations.append(f">= {bound:g}")
                    if number is None or number < bound:
                        ok = False
                elif key == "max":
                    expectations.append(f"<= {bound:g}")
                    if number is None or number > bound:
                        ok = False
                else:
                    tol = float(predicates.get("tol", 0.0))
                    expectations.append(f"== {bound:g} +/- {tol:g}")
                    if number is None or abs(number - bound) > tol:
                        ok = False

        expected = f"{label} {' and '.join(expectations)}"
        rendered = _render(observed, boolean_words=words)
        if notes:
            rendered = f"{rendered} ({'; '.join(notes)})"
        return ok, expected, rendered

    def _check_count(
        self, spec: AssertionSpec, label: str, matched: Sequence[Any]
    ) -> Tuple[bool, str, str]:
        count = len(matched)
        expectations: List[str] = []
        ok = True
        predicates = spec.predicates

        if "never" in predicates:
            want_never = bool(predicates["never"])
            expectations.append("never happens" if want_never else "happens at least once")
            if want_never != (count == 0):
                ok = False
        if "count" in predicates:
            wanted = int(predicates["count"])
            expectations.append(f"count == {wanted}")
            if count != wanted:
                ok = False
        if "min" in predicates:
            expectations.append(f"count >= {int(predicates['min'])}")
            if count < int(predicates["min"]):
                ok = False
        if "max" in predicates:
            expectations.append(f"count <= {int(predicates['max'])}")
            if count > int(predicates["max"]):
                ok = False

        where = f" where {spec.where}" if spec.where else ""
        expected = f"{label}{where} {' and '.join(expectations)}"
        observed = f"{count} occurrence(s)"
        if matched:
            shown = [str(item) for item in matched[-3:]]
            observed += ": " + "; ".join(shown)
        return ok, expected, observed


# ------------------------------------------------------------------ the actions
#
# Every action logs an ``action`` event before it runs (see ``Harness._perform``)
# so the event tail printed beside a failure reads back as the story the
# scenario was telling.


@action("switch.turn_on")
def _switch_turn_on(harness: Harness, target: str) -> None:
    """Command a switch entity on."""
    _send(harness, target, state=True)


@action("switch.turn_off")
def _switch_turn_off(harness: Harness, target: str) -> None:
    """Command a switch entity off."""
    _send(harness, target, state=False)


@action("switch.toggle")
def _switch_toggle(harness: Harness, target: str) -> None:
    """Toggle a switch entity."""
    _send(harness, target, toggle=True)


def _send(harness: Harness, target: str, **command: Any) -> None:
    device, entity = harness.resolve_channel_device(target)
    if not device.wifi_up:
        # There is no path to the entity: the radio is the only way in, and a
        # harness that reached past it would let a scenario "prove" a command
        # arrived over a link that was not there.
        raise ActionError(
            f"cannot command {device.name}.{entity.object_id}: the node's radio is "
            "down. Only the wall switch reaches a node with no network."
        )
    device.api.send_command(entity.object_id, **command)


@action("device.entity_command")
def _entity_command(harness: Harness, device: str, entity: str, **command: Any) -> None:
    """Send an arbitrary domain command to one entity on one device."""
    node = harness.device(device)
    if not node.wifi_up:
        raise ActionError(
            f"cannot command {device}.{entity}: the node's radio is down"
        )
    node.api.send_command(entity, **command)


@action("wall.flip")
def _wall_flip(
    harness: Harness, target: str, times: int = 1, interval: Any = "300ms"
) -> None:
    """Move a wall switch, ``times`` times, ``interval`` apart.

    Time advances between flips and once after the last one, so the GPIO
    debounce has settled by the time the action returns and an assertion at the
    same instant reads the relay's answer rather than the moment before it.  An
    interval shorter than the debounce coalesces the edges, which is exactly
    what a bouncing switch does.
    """
    device, entity = harness.resolve_entity(target)
    wall = _wall_for(device, entity, target)
    gap = parse_duration(interval)
    for _ in range(max(1, int(times))):
        wall.flip()
        harness.clock.advance(gap)


def _wall_for(device: Any, entity: Entity, reference: str) -> Any:
    for wall in getattr(device, "wall_switches", {}).values():
        if wall.channel.entity is entity:
            return wall
    raise ActionError(
        f"{reference!r} resolves to {device.name}.{entity.object_id}, which has no "
        f"wall switch wired to it; this device has "
        f"{sorted(getattr(device, 'wall_switches', {}))}"
    )


@action("power.outage")
def _power_outage(harness: Harness) -> None:
    """Lose the utility supply for the whole house."""
    harness.world.power_outage()
    harness._sync_device_power()


@action("power.restore")
def _power_restore(harness: Harness) -> None:
    """The utility supply comes back."""
    harness.world.power_restore()
    harness._sync_device_power()


@action("power.inverter_on")
def _inverter_on(harness: Harness) -> None:
    """Bring the inverter online to carry the house."""
    harness.world.inverter_on()
    harness._sync_device_power()


@action("power.inverter_off")
def _inverter_off(harness: Harness) -> None:
    """Take the inverter off line."""
    harness.world.inverter_off()
    harness._sync_device_power()


@action("wifi.drop")
def _wifi_drop(
    harness: Harness,
    target: str = "all",
    duration: Any = None,
    reason: str = "ap lost",
) -> None:
    """Lose the radio on one device or the whole house, optionally for a while."""
    devices = harness._device_targets(target)
    for device in devices:
        device.wifi_down(reason)
    if duration is None:
        return
    names = [device.name for device in devices]

    def _restore() -> None:
        for name in names:
            harness.devices[name].wifi_restore()

    harness.clock.after(parse_duration(duration), _restore, name="wifi-restore")


@action("wifi.restore")
def _wifi_restore(harness: Harness, target: str = "all") -> None:
    """The radio comes back."""
    for device in harness._device_targets(target):
        device.wifi_restore()


@action("device.reboot")
def _device_reboot(harness: Harness, target: str, reason: str = "scenario") -> None:
    """Warm-restart a node while its supply stays up."""
    for device in harness._device_targets(target):
        device.reboot(reason=reason)


@action("device.power_loss")
def _device_power_loss(harness: Harness, target: str) -> None:
    """Cut one node's own supply -- its MCB tripped, the house is fine."""
    for device in harness._device_targets(target):
        harness._forced_off.add(device.name)
        device.power_loss()


@action("device.power_restore")
def _device_power_restore(harness: Harness, target: str) -> None:
    """Give a node its supply back."""
    for device in harness._device_targets(target):
        harness._forced_off.discard(device.name)
        if harness.world.grid.supply_present:
            device.power_restore()


@action("person.arrive")
def _person_arrive(harness: Harness, who: str, room: str) -> None:
    """Somebody comes into the house, into ``room``."""
    harness.world.room(room)
    harness.world.person(who).move_to(room, at=harness.clock.now)


@action("person.leave")
def _person_leave(harness: Harness, who: str) -> None:
    """Somebody leaves the house entirely."""
    harness.world.person(who).move_to(None, at=harness.clock.now)


@action("person.move")
def _person_move(harness: Harness, who: str, to: str) -> None:
    """Somebody walks from one room to another."""
    harness.world.room(to)
    harness.world.person(who).move_to(to, at=harness.clock.now)


@action("person.stationary")
def _person_stationary(harness: Harness, who: str) -> None:
    """Mark the instant somebody stopped moving."""
    harness.world.person(who).settle(at=harness.clock.now)


@action("person.stir")
def _person_stir(harness: Harness, who: str) -> None:
    """Somebody moves about without leaving the room they are in."""
    harness.world.person(who).stir(at=harness.clock.now)


@action("door.open")
def _door_open(harness: Harness, which: str) -> None:
    """Open a door, by aperture name or by room."""
    harness.world.open_door(which, True)


@action("door.close")
def _door_close(harness: Harness, which: str) -> None:
    """Close a door."""
    harness.world.open_door(which, False)


@action("window.open")
def _window_open(harness: Harness, which: str) -> None:
    """Open a window, by aperture name or by room."""
    harness.world.open_window(which, True)


@action("window.close")
def _window_close(harness: Harness, which: str) -> None:
    """Close a window."""
    harness.world.open_window(which, False)


@action("tank.set_level")
def _tank_set_level(harness: Harness, pct: float) -> None:
    """Set the overhead tank's contents, as a percentage of capacity."""
    harness.world.tank.set_level_pct(float(pct))
    harness.world.log_event("tank.level_set", pct=round(float(pct), 2))


@action("tank.draw")
def _tank_draw(harness: Harness, lpm: float) -> None:
    """Set household consumption from the overhead tank, litres per minute."""
    harness.world.tank.draw_lpm = float(lpm)


@action("tank.source_dry")
def _tank_source_dry(harness: Harness) -> None:
    """The sump runs out: there is nothing for the pump to lift."""
    harness.world.tank.set_source(False)
    harness.world.log_event("tank.source_dry")


@action("tank.source_refill")
def _tank_source_refill(harness: Harness) -> None:
    """The sump has water again."""
    harness.world.tank.set_source(True)
    harness.world.log_event("tank.source_refill")


@action("weather.set")
def _weather_set(
    harness: Harness,
    temperature: Optional[float] = None,
    humidity: Optional[float] = None,
    cloud_cover: Optional[float] = None,
) -> None:
    """Pin outdoor conditions until they are cleared."""
    harness.world.weather.override(
        temperature=temperature, humidity=humidity, cloud_cover=cloud_cover
    )
    harness.world.log_event(
        "weather.set",
        temperature=temperature,
        humidity=humidity,
        cloud_cover=cloud_cover,
    )


@action("weather.clear")
def _weather_clear(harness: Harness) -> None:
    """Release every pinned outdoor reading back to the diurnal model."""
    harness.world.weather.clear_override()


@action("ir.block")
def _ir_block(harness: Harness, target: str) -> None:
    """Put something in front of the blaster's line of sight to an AC."""
    harness.world.ac(target).block_ir(True)
    harness.world.log_event("ir.blocked", ac=target)


@action("ir.unblock")
def _ir_unblock(harness: Harness, target: str) -> None:
    """Clear the blaster's line of sight."""
    harness.world.ac(target).block_ir(False)
    harness.world.log_event("ir.unblocked", ac=target)


@action("ac.command")
def _ac_command(
    harness: Harness,
    target: str,
    power: Optional[bool] = None,
    mode: Optional[str] = None,
    setpoint: Optional[float] = None,
    fan: Optional[str] = None,
) -> None:
    """Command an AC the only way anything can: over IR, open loop.

    Routed through the presence node in the AC's room rather than poked into the
    unit directly, because the whole interesting failure -- a blocked blaster,
    a command that vanishes with nothing to say so -- lives in that link.
    """
    unit = harness.world.ac(target)
    blaster = None
    for device in harness.devices.values():
        if isinstance(device, VirtualPresenceNode) and device.room_name == unit.room:
            blaster = device
            break
    if blaster is None:
        raise ActionError(
            f"no IR blaster in room {unit.room!r}, so nothing can command AC "
            f"{target!r}; presence nodes are the blasters"
        )
    code = encode_ir_code(power=power, mode=mode, setpoint=setpoint, fan=fan)
    if not code:
        raise ActionError(f"ac.command for {target!r} carries no settings to send")
    # The readable form above exists so a failing scenario reads as
    # "power=on;mode=cool;setpoint=24" rather than as two hex words.  It stops
    # here: what crosses the API is the pair of integers the firmware's
    # `send_ir_coolix` action takes, because a Phase 3 rule written against a
    # readable payload would have nothing to send to real hardware.
    code_first, code_second = coolix_words(decode_ir_code(code))
    blaster.api.execute_service(
        "send_ir_coolix", code_first=code_first, code_second=code_second
    )


@action("load.degrade")
def _load_degrade(harness: Harness, target: str, health: float) -> None:
    """Age a load -- a worn door seal, a tired motor."""
    load = harness.world.load(target)
    load.degrade(float(health))
    harness.world.log_event("load.degraded", load=target, health=round(float(health), 3))


@action("sensor.fault")
def _sensor_fault(
    harness: Harness, device: str, entity: str, mode: Optional[str] = None
) -> None:
    """Break a sensor the way the real part breaks.

    ``mode`` is ``out_of_range``, ``stuck``, ``disconnect``, or empty to clear.
    """
    node = harness.device(device)
    injector = getattr(node, "inject_sensor_fault", None)
    if injector is None:
        raise ActionError(f"device {device!r} has no injectable sensors")
    if mode is not None and str(mode).lower() in ("none", "clear", ""):
        mode = None
    injector(entity, mode)


@action("gate.present_tag")
def _gate_present_tag(harness: Harness, uid: str, target: Optional[str] = None) -> None:
    """Hold a fob against the reader."""
    _gate_node(harness, target).present_tag(str(uid))


@action("gate.loop")
def _gate_loop(harness: Harness, occupied: bool, target: Optional[str] = None) -> None:
    """A vehicle rolls onto (or off) the inductive loop."""
    _gate_node(harness, target).set_loop(bool(occupied))


@action("gate.photocell")
def _gate_photocell(
    harness: Harness, blocked: Optional[bool] = None, target: Optional[str] = None
) -> None:
    """Force the safety beam, or hand it back to the gateway."""
    _gate_node(harness, target).set_photocell(blocked)


def _gate_node(harness: Harness, target: Optional[str]) -> Any:
    if target is not None:
        return harness.device(str(target))
    gates = [
        device for device in harness.devices.values() if device.device_type == "gate"
    ]
    if len(gates) == 1:
        return gates[0]
    if not gates:
        raise ActionError(f"house {harness.scenario.house!r} has no gate node")
    raise ActionError(
        f"house {harness.scenario.house!r} has several gate nodes "
        f"({sorted(g.name for g in gates)}); name one with 'target'"
    )


@action("nfc.tap")
def _nfc_tap(harness: Harness, who: str) -> None:
    """A caretaker taps in, or taps back out.

    The first tap opens a visit; the second closes it and logs the duration.
    A visit with no duration is a doorbell press -- the point of recording one
    at all is being able to say how long somebody was inside.
    """
    now = harness.clock.now
    opened = harness._nfc_open.pop(str(who), None)
    if opened is None:
        harness._nfc_open[str(who)] = now
        harness.world.log_event("nfc.tap", who=str(who), phase="in")
        return
    harness.world.log_event("nfc.tap", who=str(who), phase="out")
    harness.world.log_event(
        "caretaker.visit",
        who=str(who),
        started=opened.isoformat(),
        duration_s=round((now - opened).total_seconds(), 1),
    )


@action("log.mark")
def _log_mark(harness: Harness, text: str) -> None:
    """Write a note into the event log, to make a failure readable."""
    harness.world.log_event("log.mark", text=str(text))


# ------------------------------------------------------------------- top level


def run_scenario(
    scenario: Scenario,
    *,
    controller: Optional[Controller] = None,
) -> ScenarioResult:
    """Run one scenario and return its result.

    A scenario declaring a requirement Phase 1 cannot satisfy is reported
    PENDING and not run.  Attaching a stub controller to make it pass would
    create a second source of truth for hub policy, which is exactly what the
    Phase 1/Phase 3 split exists to prevent.

    A pending scenario is still *built and preflighted*, and that is not
    ceremony.  The runner calls these "written, validated, and waiting on a
    hub"; without this they are only written.  A hub scenario naming an entity
    that does not exist would otherwise sit green-ish in the report for the
    whole of Phase 2 and surface as a mystery on the day somebody finally
    attaches a controller -- which is the worst possible moment to discover a
    typo.  Preflight resolves every subject against a real world and reports
    ERROR if any of them does not exist, without running a single action.
    """
    if scenario.pending and controller is None:
        return _preflight_only(scenario)

    harness: Optional[Harness] = None
    try:
        harness = Harness(scenario, controller=controller)
        return harness.run()
    except Exception:
        return ScenarioResult(
            scenario=scenario,
            status=Status.ERROR,
            error=traceback.format_exc(),
        )
    finally:
        if harness is not None:
            try:
                harness.close()
            except Exception:  # pragma: no cover - teardown must never mask
                pass


def _preflight_only(scenario: Scenario) -> ScenarioResult:
    """Build a pending scenario's world and resolve its subjects, then stop."""
    harness: Optional[Harness] = None
    try:
        harness = Harness(scenario)
        harness.preflight()
        return ScenarioResult(scenario=scenario, status=Status.PENDING)
    except Exception:
        return ScenarioResult(
            scenario=scenario, status=Status.ERROR, error=traceback.format_exc()
        )
    finally:
        if harness is not None:
            try:
                harness.close()
            except Exception:  # pragma: no cover - teardown must never mask
                pass
