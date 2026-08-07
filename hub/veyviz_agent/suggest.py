"""Two weeks of watching, then a suggestion. Never an action.

WHAT IT WATCHES
---------------
Every time somebody switches a load on **by hand** -- at the wall or in the app,
but not because a rule fired -- this module writes down when it happened and
what the room was like at the time: the light level for a lamp, the temperature
for a fan. Fourteen days of that is enough to see a household's own thresholds
rather than the ones we shipped.

WHY THAT AND NOT SOMETHING CLEVERER
-----------------------------------
Because the useful thing to learn is not "at 18:40 they switch on the living
room light". It is "they switch on the living room light when the room reaches
about 180 lux" -- which is a *threshold*, and a threshold is the only thing the
policy table lets an automation move. A pattern detector that produced anything
else would be producing something the rule engine could not accept, and the
honest place to discover that is here rather than at approval time.

So a suggestion is always the same shape: **the shipped rule for that load, with
this household's own numbers in it.** It cannot invent a rule, it cannot target
a channel the survey did not describe, and it goes through
:func:`veyviz_agent.llm.propose` -- which means it is validated by the engine's
own rule builder before a customer ever sees it. A socket suggestion is not
filtered out; it cannot be constructed, and :func:`_consider` records the
refusal so the app can say "this socket is not automated, by design".

PROPOSES, NEVER ACTS
--------------------
There is no ``agent.command`` in this file and
``tests/test_suggest.py::test_suggest_never_actuates`` reads the AST to prove
it. A suggestion is announced as an INFORMATIONAL alert, which by
``notify.py``'s policy is logged in the app and never pushed -- a system that
interrupted a customer to ask permission to be helpful would be its own worst
argument.

:meth:`SuggestModule.approve` is the only path from a suggestion to a live rule,
it is called from the app when a person says yes, and it hands the rule to
``RuleEngine.add``. The rule it hands over is rebuilt from the proposal the
customer read, not from an object cached in between.

TIME
----
Every instant comes from ``agent.clock``. The rolling window, the pruning and
the refresh timer all run on it, which is what lets a fortnight of behaviour be
tested in a few milliseconds.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from veyviz_agent import llm
from veyviz_agent.llm import CannotAutomate, Draft, Vocabulary
from veyviz_agent.rules import LoadBinding, LoadKind, Rule
from veyviz_agent.types import Alert, AlertTier, Proposal

_LOG = logging.getLogger("veyviz.suggest")

__all__ = [
    "OBSERVATION_EVENT",
    "PROPOSAL_EVENT",
    "DECISION_EVENT",
    "DISMISSED_CONFIG_KEY",
    "Evidence",
    "Observation",
    "Pattern",
    "Suggestion",
    "SuggestModule",
]

#: Event kinds written to the store, so the window survives a reboot. A hub
#: that lost its fortnight every time it restarted would take a fortnight after
#: every power cut to have an opinion again, and Kerala has power cuts.
OBSERVATION_EVENT = "suggest.manual_on"
PROPOSAL_EVENT = "suggest.proposed"
DECISION_EVENT = "suggest.decided"

#: Loads the customer has said no to, and until when.
DISMISSED_CONFIG_KEY = "suggest.dismissed"

_DAY_S = 86400.0


class Evidence(str, Enum):
    """Why a load is being suggested. Changes the wording, not the rule."""

    #: Switched on by hand on most days of the window.
    HABIT = "habit"
    #: There is already a rule, but the household's own threshold differs enough
    #: from the shipped one to be worth offering.
    REFINEMENT = "refinement"


# -------------------------------------------------------------- observations


@dataclass(frozen=True)
class Observation:
    """One manual switch-on, and what the room was like at the time."""

    load: str
    at: datetime
    #: Lux for a light, degrees for a fan; None when the sensor had nothing to
    #: say. Never zero as a stand-in -- a missing lux reading recorded as 0
    #: would teach the house that people switch lamps on in pitch darkness only.
    ambient: Optional[float] = None
    room: str = ""

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"load": self.load, "at": self.at, "room": self.room}
        if self.ambient is not None:
            out["ambient"] = self.ambient
        return out


@dataclass(frozen=True)
class Pattern:
    """What a fortnight of observations adds up to for one load."""

    load: str
    kind: LoadKind
    room: str
    days_seen: int
    window_days: float
    observations: int
    #: Median of the ambient readings at switch-on, or None if none were usable.
    ambient: Optional[float] = None
    #: Earliest and latest switch-on, as a local time-of-day window.
    earliest: Optional[dtime] = None
    latest: Optional[dtime] = None

    @property
    def confidence(self) -> float:
        """Fraction of the window's days on which it happened, capped.

        Never 1.0. Fourteen days of agreement is strong evidence and is still
        not certainty, and a proposal that claimed certainty would be inviting
        an approval nobody read.
        """
        if self.window_days <= 0.0:
            return 0.0
        return min(0.95, self.days_seen / self.window_days)

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "load": self.load,
            "kind": self.kind.value,
            "room": self.room,
            "days_seen": self.days_seen,
            "window_days": self.window_days,
            "observations": self.observations,
            "confidence": round(self.confidence, 3),
        }
        if self.ambient is not None:
            out["ambient"] = round(self.ambient, 1)
        if self.earliest is not None:
            out["earliest"] = self.earliest.isoformat(timespec="minutes")
        if self.latest is not None:
            out["latest"] = self.latest.isoformat(timespec="minutes")
        return out


@dataclass(frozen=True)
class Suggestion:
    """A proposal plus the evidence behind it, awaiting a yes or a no."""

    #: The rule name, which is also the id the app answers with.
    id: str
    proposal: Proposal
    pattern: Pattern
    evidence: Evidence
    at: datetime

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "evidence": self.evidence.value,
            "title": self.proposal.title,
            "explanation": self.proposal.explanation,
            "confidence": self.proposal.confidence,
            "rule": self.proposal.rule,
            "pattern": self.pattern.as_dict(),
        }


# ------------------------------------------------------------------ helpers


def _truthy(value: Any) -> bool:
    """Interpret a switch state without guessing at an unknown one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"on", "true", "yes", "1"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _number(value: Any) -> Optional[float]:
    """A usable float, or None. UNAVAILABLE and NaN both land in None."""
    if value is None or isinstance(value, (bool, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _as_time(at: datetime) -> dtime:
    return dtime(at.hour, at.minute)


def _floor_to_five(at: dtime) -> dtime:
    """Round a learned time down to the nearest five minutes.

    A geyser window that started at 05:37:12 because that is when somebody
    happened to press a switch would be false precision, and false precision in
    a schedule reads as a bug the first time it is a minute out.
    """
    return dtime(at.hour, (at.minute // 5) * 5)


def _ceil_to_five(at: dtime) -> dtime:
    minute = ((at.minute + 4) // 5) * 5
    if minute >= 60:
        return dtime((at.hour + 1) % 24, 0)
    return dtime(at.hour, minute)


# ------------------------------------------------------------------- module


class SuggestModule:
    """Rolling two-week pattern detection over manual switch-ons.

    Args:
        vocabulary: the house's loads. Built from the site config; without one
            the module has nothing to reason about and simply does nothing.
        window_days: how far back the rolling window reaches.
        min_days: distinct days a load must be switched on by hand before it is
            worth suggesting anything. Five out of fourteen is roughly "most
            weekdays", which is a habit; two is a coincidence.
        refresh_s: how often patterns are re-derived.
        attribution_s: a switch-on within this long of the rule engine
            commanding that channel is attributed to the engine, not to a
            person. Learning from our own automations is how a threshold walks
            away from what the household actually wanted.
        refine_margin: relative difference from the live rule's threshold before
            a refinement is worth offering. Below this it is noise, and nagging
            about noise is how a suggestion feed gets muted.
        suppress_days: how long a dismissal lasts.
        max_pending: how many open suggestions to hold at once.
    """

    #: Injected by ``agent.register``.
    agent: Any = None

    def __init__(
        self,
        vocabulary: Optional[Vocabulary] = None,
        *,
        window_days: float = 14.0,
        min_days: int = 5,
        refresh_s: float = 6 * 3600.0,
        attribution_s: float = 15.0,
        refine_margin: float = 0.2,
        suppress_days: float = 60.0,
        max_pending: int = 5,
    ) -> None:
        self.vocabulary = vocabulary or Vocabulary()
        self.window_days = float(window_days)
        self.min_days = int(min_days)
        self.refresh_s = float(refresh_s)
        self.attribution_s = float(attribution_s)
        self.refine_margin = float(refine_margin)
        self.suppress_days = float(suppress_days)
        self.max_pending = int(max_pending)

        self._observations: List[Observation] = []
        self._suggestions: Dict[str, Suggestion] = {}
        self._dismissed: Dict[str, datetime] = {}
        #: Loads the policy table refuses, with the reason, so the app can show
        #: "not automated, by design" instead of leaving the customer to notice.
        self._refused: Dict[str, str] = {}
        self._last_state: Dict[str, bool] = {}
        self._targets: Dict[str, LoadBinding] = {}
        self._handle: Any = None
        self._rebuild_targets()

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> "SuggestModule":
        """Build from a site config's ``loads``/``sensors``/``suggest`` sections."""
        settings = dict(config.get("suggest") or {})
        settings.update(kwargs)
        return cls(Vocabulary.from_config(config), **settings)

    # ------------------------------------------------------- module protocol

    def start(self) -> None:
        """Restore the window from the store and start the refresh timer."""
        self._restore()
        if self.agent is not None and self._handle is None:
            self._handle = self.agent.every(self.refresh_s, self.refresh, name="suggest")

    def stop(self) -> None:
        if self._handle is not None and self.agent is not None:
            self.agent.clock.cancel(self._handle)
        self._handle = None

    def on_state(self, key: str, value: Any) -> None:
        """Watch the load channels for a rising edge.

        Only rising edges matter: switching something off is not evidence that
        you want it automated, and the off edge of every rule in the table is
        derived from its on edge anyway.
        """
        binding = self._targets.get(key)
        if binding is None:
            return
        now_on = _truthy(value)
        was_on = self._last_state.get(key, False)
        self._last_state[key] = now_on
        if now_on and not was_on:
            self._note_on(binding)

    def tick(self) -> None:
        self.refresh()

    # ------------------------------------------------------------ observing

    def _note_on(self, binding: LoadBinding) -> None:
        """Record a switch-on, unless we were the ones who did it."""
        now = self._now()
        if now is None:
            return
        if self._automated(binding.target, now):
            return
        observation = Observation(
            load=binding.load,
            at=now,
            ambient=self._ambient(binding),
            room=binding.room,
        )
        self._observations.append(observation)
        self._prune(now)
        self._log_event(
            OBSERVATION_EVENT,
            now,
            load=observation.load,
            room=observation.room,
            ambient=observation.ambient,
        )

    def _automated(self, target: str, now: datetime) -> bool:
        """Did the rule engine just command this channel?

        Duck-typed against whatever module exposes ``commands_to``, so this file
        does not import ``rules.py``'s engine and either can be tested with the
        other absent.
        """
        engine = self._engine()
        if engine is None or not hasattr(engine, "commands_to"):
            return False
        for firing in reversed(tuple(engine.commands_to(target))):
            at = getattr(firing, "at", None)
            if at is None:
                continue
            elapsed = abs((now - at).total_seconds())
            if elapsed <= self.attribution_s:
                return True
            # The log is oldest-first, so the first one outside the window ends
            # the search: everything before it is older still.
            break
        return False

    def _ambient(self, binding: LoadBinding) -> Optional[float]:
        """The reading this load's threshold is measured against, if any."""
        key = self._ambient_key(binding)
        if key is None or self.agent is None:
            return None
        return _number(self.agent.state_of(key))

    @staticmethod
    def _ambient_key(binding: LoadBinding) -> Optional[str]:
        if binding.kind is LoadKind.LIGHT:
            return binding.lux_key
        if binding.kind is LoadKind.FAN:
            return binding.temperature_key
        if binding.kind is LoadKind.PUMP:
            return binding.level_key
        return None

    def _prune(self, now: datetime) -> int:
        """Drop everything older than the window. Returns how many went.

        Rolling, not cumulative: a household that changed its habits in March
        should not still be argued with about February.
        """
        cutoff = now - timedelta(days=self.window_days)
        before = len(self._observations)
        self._observations = [o for o in self._observations if o.at > cutoff]
        return before - len(self._observations)

    # ------------------------------------------------------------- patterns

    def observations(self, load: Optional[str] = None) -> Tuple[Observation, ...]:
        """The current window, oldest first."""
        if load is None:
            return tuple(self._observations)
        return tuple(o for o in self._observations if o.load == load)

    def pattern(self, load: str) -> Optional[Pattern]:
        """What the window says about one load, or None if it says nothing."""
        binding = self.vocabulary.binding(load)
        if binding is None:
            return None
        rows = self.observations(load)
        if not rows:
            return None
        days = {o.at.date() for o in rows}
        ambients = [o.ambient for o in rows if o.ambient is not None]
        times = sorted(_as_time(o.at) for o in rows)
        return Pattern(
            load=load,
            kind=binding.kind,
            room=binding.room,
            days_seen=len(days),
            window_days=self.window_days,
            observations=len(rows),
            ambient=_median([a for a in ambients if a is not None]),
            earliest=times[0] if times else None,
            latest=times[-1] if times else None,
        )

    def patterns(self) -> Tuple[Pattern, ...]:
        """Every load with at least one observation, strongest evidence first."""
        loads = dict.fromkeys(o.load for o in self._observations)
        found = [p for p in (self.pattern(load) for load in loads) if p is not None]
        return tuple(sorted(found, key=lambda p: (-p.days_seen, p.load)))

    # ---------------------------------------------------------- suggesting

    def refresh(self) -> Tuple[Suggestion, ...]:
        """Re-derive suggestions. Returns the ones that are new this round.

        Called on the timer and callable by hand from the app's "look again"
        button. It proposes and announces; it does not switch anything, and
        there is no branch below where it could.
        """
        now = self._now()
        if now is None:
            return ()
        self._prune(now)
        self._expire_dismissals(now)

        fresh: List[Suggestion] = []
        for pattern in self.patterns():
            if len(self._suggestions) >= self.max_pending:
                break
            suggestion = self._consider(pattern, now)
            if suggestion is not None:
                self._suggestions[suggestion.id] = suggestion
                fresh.append(suggestion)
                self._announce(suggestion, now)
        return tuple(fresh)

    def _consider(self, pattern: Pattern, now: datetime) -> Optional[Suggestion]:
        """Turn one pattern into a suggestion, or decide not to.

        Every refusal path is silent-but-recorded rather than silent: a load the
        policy will never automate goes into :attr:`refusals` so the app can say
        so out loud, which is the difference between "we thought about your
        socket and will not automate it" and "we forgot about your socket".
        """
        if pattern.load in self._dismissed:
            return None
        if any(s.pattern.load == pattern.load for s in self._suggestions.values()):
            return None
        if pattern.days_seen < self.min_days:
            return None
        binding = self.vocabulary.binding(pattern.load)
        if binding is None:
            return None

        draft = self._draft(pattern, binding)
        try:
            proposal = llm.propose(
                draft,
                binding,
                thresholds=self.vocabulary.thresholds,
                source="suggest",
            )
        except CannotAutomate as exc:
            # Not an error. The policy table says no, and it says no for a
            # reason worth showing the customer rather than swallowing.
            self._refused[pattern.load] = exc.reason
            _LOG.info("not suggesting %s: %s", pattern.load, exc.reason)
            return None

        evidence, keep = self._evidence(proposal, draft, binding)
        if not keep:
            return None
        return Suggestion(
            id=str(proposal.rule.get("name") or pattern.load),
            proposal=proposal,
            pattern=pattern,
            evidence=evidence,
            at=now,
        )

    def _draft(self, pattern: Pattern, binding: LoadBinding) -> Draft:
        """The household's own numbers, expressed as a draft.

        Only quantities the policy table already exposes as thresholds appear
        here -- see :class:`veyviz_agent.llm.Draft`. There is nowhere in this
        function to express "and also switch the socket", which is the point.
        """
        fields: Dict[str, Any] = {}
        assumptions: List[str] = []
        if binding.kind is LoadKind.LIGHT and pattern.ambient is not None:
            fields["lux"] = round(pattern.ambient)
            assumptions.append(
                f"You usually reach for this light when the room is around "
                f"{pattern.ambient:.0f} lux, so that is the level I would use."
            )
        elif binding.kind is LoadKind.FAN and pattern.ambient is not None:
            fields["temperature_c"] = round(pattern.ambient, 1)
            assumptions.append(
                f"You usually want this fan at about {pattern.ambient:.1f} °C, "
                "so that is the temperature I would use rather than the "
                "standard one."
            )
        elif binding.kind is LoadKind.GEYSER and pattern.earliest is not None:
            start = _floor_to_five(pattern.earliest)
            end = _ceil_to_five(pattern.latest or pattern.earliest)
            if (end.hour * 60 + end.minute) <= (start.hour * 60 + start.minute):
                # A window that does not move forwards is not a window. Give it
                # an hour rather than dropping the suggestion entirely.
                end = dtime((start.hour + 1) % 24, start.minute)
            fields["start"] = start
            fields["end"] = end
            assumptions.append(
                f"Over the last fortnight the water was wanted between "
                f"{start:%H:%M} and {end:%H:%M}."
            )
        elif binding.kind is LoadKind.PUMP and pattern.ambient is not None:
            fields["tank_on_below_pct"] = round(pattern.ambient)
            assumptions.append(
                f"You usually start the pump at about {pattern.ambient:.0f}% "
                "tank level."
            )
        else:
            assumptions.append(
                "I have no household figure to improve on here, so this is the "
                "standard rule for this load."
            )

        assumptions.append(
            f"Seen on {pattern.days_seen} of the last "
            f"{int(pattern.window_days)} days."
        )
        return Draft(
            load=binding.load,
            kind=binding.kind,
            room=binding.room,
            utterance="",
            confidence=pattern.confidence,
            assumptions=tuple(assumptions),
            **fields,
        )

    def _evidence(
        self, proposal: Proposal, draft: Draft, binding: LoadBinding
    ) -> Tuple[Evidence, bool]:
        """Is this a new automation, a worthwhile refinement, or noise?

        Returns ``(evidence, worth_showing)``. A load with no rule yet is always
        worth showing. A load that already has one is only worth showing when
        the household's own threshold has moved far enough from the live one to
        change behaviour -- otherwise this becomes a feed of suggestions that
        change nothing, which is a feed nobody opens.
        """
        live = self._live_rule(str(proposal.rule.get("name") or ""))
        if live is None:
            return Evidence.HABIT, True
        shipped = self._threshold_of(live, binding.kind)
        proposed = self._drafted_threshold(draft, binding.kind)
        if shipped is None or proposed is None:
            return Evidence.REFINEMENT, False
        if shipped == 0.0:
            return Evidence.REFINEMENT, proposed != 0.0
        moved = abs(proposed - shipped) / abs(shipped)
        return Evidence.REFINEMENT, moved >= self.refine_margin

    @staticmethod
    def _drafted_threshold(draft: Draft, kind: LoadKind) -> Optional[float]:
        if kind is LoadKind.LIGHT:
            return draft.lux
        if kind is LoadKind.FAN:
            return draft.temperature_c
        if kind is LoadKind.PUMP:
            return draft.tank_on_below_pct
        if kind is LoadKind.GEYSER and draft.start is not None:
            return float(draft.start.hour * 60 + draft.start.minute)
        return None

    @staticmethod
    def _threshold_of(rule: Rule, kind: LoadKind) -> Optional[float]:
        """The live rule's version of the same number, read off its conditions."""
        for condition in rule.conditions:
            name = type(condition).__name__
            if kind is LoadKind.LIGHT and name == "LuxBelow":
                return float(getattr(condition, "value"))
            if kind is LoadKind.FAN and name == "TemperatureAbove":
                return float(getattr(condition, "value"))
            if kind is LoadKind.PUMP and name == "TankLevelBelow":
                return float(getattr(condition, "value"))
            if kind is LoadKind.GEYSER and name == "Between":
                start = getattr(condition, "start")
                return float(start.hour * 60 + start.minute)
        return None

    def _announce(self, suggestion: Suggestion, now: datetime) -> None:
        """Log it where the app will find it. Never a push.

        INFORMATIONAL by policy: a suggestion is by definition something that
        can wait, and a hub that interrupted a customer to offer help would burn
        the two notifications a month it is allowed on something nobody asked
        for.
        """
        self._log_event(
            PROPOSAL_EVENT,
            now,
            load=suggestion.pattern.load,
            proposal=suggestion.id,
            evidence=suggestion.evidence.value,
            confidence=suggestion.proposal.confidence,
        )
        if self.agent is None:
            return
        self.agent.raise_alert(
            Alert(
                type="suggestion",
                tier=AlertTier.INFORMATIONAL,
                message=f"{suggestion.proposal.title}. {suggestion.proposal.explanation}",
                at=now,
                room=suggestion.pattern.room or None,
                detail={
                    "proposal": suggestion.id,
                    "evidence": suggestion.evidence.value,
                },
            )
        )

    # -------------------------------------------------------------- answers

    def suggestions(self) -> Tuple[Suggestion, ...]:
        """Open suggestions, most confident first."""
        return tuple(
            sorted(self._suggestions.values(), key=lambda s: -s.proposal.confidence)
        )

    def suggestion(self, suggestion_id: str) -> Optional[Suggestion]:
        return self._suggestions.get(suggestion_id)

    def proposals(self) -> Tuple[Proposal, ...]:
        """Just the proposals, for a caller that only wants the cards."""
        return tuple(s.proposal for s in self.suggestions())

    @property
    def refusals(self) -> Dict[str, str]:
        """Loads considered and deliberately not automated, with the reason."""
        return dict(self._refused)

    def approve(self, suggestion_id: str) -> Rule:
        """A person said yes. Load the rule into the engine.

        The rule is rebuilt from the proposal the customer read -- see
        :func:`veyviz_agent.llm.rebuild` -- so what gets installed is derived
        from what was shown. If a rule of the same name is already loaded it is
        replaced, because two rules fighting over one relay is a light that
        flickers at 3am and a fault nobody can reproduce.

        Args:
            suggestion_id: the id from :meth:`suggestions`.

        Returns:
            The rule that was loaded.

        Raises:
            KeyError: no such open suggestion.
            CannotAutomate: the house has changed since the suggestion was made
                and the rule no longer validates. Refused rather than forced.
        """
        suggestion = self._suggestions.get(suggestion_id)
        if suggestion is None:
            raise KeyError(f"no open suggestion {suggestion_id!r}")
        rule = llm.rebuild(suggestion.proposal, self.vocabulary)
        engine = self._engine()
        if engine is not None:
            replaces = suggestion.proposal.rule.get("replaces")
            if replaces:
                engine.remove(str(replaces))
            engine.add(rule)
        self._suggestions.pop(suggestion_id, None)
        now = self._now()
        if now is not None:
            self._log_event(
                DECISION_EVENT,
                now,
                proposal=suggestion_id,
                decision="approved",
                load=suggestion.pattern.load,
            )
        return rule

    def dismiss(self, suggestion_id: str, *, reason: str = "") -> bool:
        """A person said no. Stop offering this load for a while.

        Args:
            suggestion_id: the id from :meth:`suggestions`.
            reason: what they said, kept for the record.

        Returns:
            Whether there was an open suggestion to dismiss.
        """
        suggestion = self._suggestions.pop(suggestion_id, None)
        if suggestion is None:
            return False
        now = self._now()
        if now is not None:
            self._dismissed[suggestion.pattern.load] = now + timedelta(
                days=self.suppress_days
            )
            self._persist_dismissals()
            self._log_event(
                DECISION_EVENT,
                now,
                proposal=suggestion_id,
                decision="dismissed",
                load=suggestion.pattern.load,
                why=reason,
            )
        return True

    def dismissed(self) -> Dict[str, datetime]:
        return dict(self._dismissed)

    def _expire_dismissals(self, now: datetime) -> None:
        expired = [load for load, until in self._dismissed.items() if until <= now]
        for load in expired:
            del self._dismissed[load]
        if expired:
            self._persist_dismissals()

    # -------------------------------------------------------------- reports

    def snapshot(self) -> Dict[str, Any]:
        """What the app shows on the suggestions page."""
        return {
            "window_days": self.window_days,
            "min_days": self.min_days,
            "observations": len(self._observations),
            "patterns": [p.as_dict() for p in self.patterns()],
            "suggestions": [s.as_dict() for s in self.suggestions()],
            "not_automated": self.refusals,
            "dismissed": {load: until for load, until in self._dismissed.items()},
        }

    # ------------------------------------------------------------- plumbing

    def _rebuild_targets(self) -> None:
        """Map every automatable channel back to its load.

        Sockets and pooja lamps are watched too. Their observations are never
        turned into a proposal -- ``llm.propose`` refuses -- but counting them
        is what lets the app say "you switch this socket on every evening, and
        we still will not automate it", which is a more honest answer than
        silence.
        """
        self._targets = {b.target: b for b in self.vocabulary.bindings}

    def _live_rule(self, name: str) -> Optional[Rule]:
        engine = self._engine()
        if engine is None or not name:
            return None
        for rule in tuple(getattr(engine, "rules", ()) or ()):
            if getattr(rule, "name", None) == name:
                return rule
        return None

    def _engine(self) -> Any:
        """The registered rule engine, found by shape rather than by import.

        Duck-typed on the three things this module needs from it, so
        ``suggest.py`` does not depend on ``rules.RuleEngine`` and either can be
        tested with the other absent. All three are required together: a module
        with an unrelated ``add`` method is not a rule engine.
        """
        modules = getattr(self.agent, "modules", None) or {}
        for module in modules.values():
            if module is self:
                continue
            if all(
                callable(getattr(module, name, None)) for name in ("add", "remove")
            ) and hasattr(module, "rules"):
                return module
        return None

    def _store(self) -> Any:
        return getattr(self.agent, "store", None)

    def _now(self) -> Optional[datetime]:
        """The injected clock, or None when this module is not registered yet.

        Returns None rather than reaching for wall time. A module with no agent
        has no business having an opinion about what time it is.
        """
        clock = getattr(self.agent, "clock", None)
        return None if clock is None else clock.now

    def _log_event(self, kind: str, at: datetime, **fields: Any) -> None:
        store = self._store()
        if store is None:
            return
        store.log_event(kind, at, **fields)

    def _persist_dismissals(self) -> None:
        store = self._store()
        if store is None:
            return
        store.put_config(
            DISMISSED_CONFIG_KEY,
            {load: until for load, until in self._dismissed.items()},
        )

    def _restore(self) -> None:
        """Rebuild the window and the dismissals from durable state."""
        store = self._store()
        now = self._now()
        if store is None or now is None:
            return
        stored = store.get_config(DISMISSED_CONFIG_KEY, None)
        if isinstance(stored, Mapping):
            for load, until in stored.items():
                if isinstance(until, datetime):
                    self._dismissed[str(load)] = until
        since = now - timedelta(days=self.window_days)
        known = {b.load for b in self.vocabulary.bindings}
        for row in store.events(OBSERVATION_EVENT, since=since):
            load = str(row.get("load") or "")
            at = row.get("at")
            if load not in known or not isinstance(at, datetime):
                continue
            self._observations.append(
                Observation(
                    load=load,
                    at=at,
                    ambient=_number(row.get("ambient")),
                    room=str(row.get("room") or ""),
                )
            )
        self._observations.sort(key=lambda o: o.at)
        self._expire_dismissals(now)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<SuggestModule observations={len(self._observations)} "
            f"open={len(self._suggestions)}>"
        )
