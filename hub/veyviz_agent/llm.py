"""Language in, proposals and prose out. Nothing in this file can switch anything.

WHAT THIS MODULE IS FOR
-----------------------
Two jobs, and only two:

1. Turn a spoken sentence -- "switch the bedroom fan on when it gets hot" --
   into a :class:`~veyviz_agent.types.Proposal`: a typed rule, as data, plus a
   plain-language rendering of it for a human to approve or reject.
2. Phrase the monthly report.

WHAT THIS MODULE CANNOT DO, BY CONSTRUCTION
-------------------------------------------
It cannot actuate. Not "does not"; cannot.

* It does not import :mod:`veyviz_agent.agent`, does not hold an agent, and is
  not registered as an agent module. There is no object reachable from this
  file that has a ``command`` method on it.
* It never calls ``Action.command()`` either -- rule serialisation goes through
  ``describe()`` and the dataclass fields, so this module does not even compute
  a command payload, let alone send one.
* :func:`apply` exists solely to raise
  :class:`~veyviz_agent.types.ActuationDenied` at the maintainer who comes
  looking for it, and to name the file where applying a proposal really happens.
* ``tests/test_llm.py::test_llm_cannot_actuate`` parses this file's AST and
  asserts all of the above. An import-level and AST-level proof, not a runtime
  one: a runtime test only covers the paths it happens to exercise, and the
  path that matters is the one a future maintainer adds next year.

The reason for all that ceremony is not a general distrust of language models.
It is that a model good enough to phrase a bill is good enough to be argued
into switching a geyser by a sentence in an email it was asked to summarise, and
the blast radius of that is a 3 kW element and a family's hot water. Approval is
the safety property, so the approval step must not be something the model can
route around.

HOW A PROPOSAL IS BUILT, AND WHY IT IS SAFE
-------------------------------------------
A sentence is parsed into a :class:`Draft` -- inert data naming a load and, at
most, a handful of numbers. The draft is then turned into a rule by
:func:`veyviz_agent.rules.default_rules`: **the engine's own rule builder, the
same one that builds the shipped policy**. The draft can only move the numbers
the policy already exposes as thresholds; it cannot invent a rule shape.

That is the whole trick. Whatever produced the draft -- this file's keyword
parser, a hosted model, a customer typing JSON -- the result is one of the nine
rows of the policy table with different constants in it. A socket rule is not
"rejected by a filter"; it is unrepresentable, and asking for one raises
:class:`CannotAutomate` with a sentence you can read back to the customer.

LANGUAGE
--------
Malayalam and English, plus the code-switched mixture people actually speak
("bedroom fan ഓൺ ചെയ്യണം"). The matcher is a documented keyword lexicon, not a
claim of natural-language understanding: it recognises a load, a room, and a few
quantities, and refuses anything it cannot place. A parser that guesses is worse
than one that asks, because a wrong guess here becomes an automation the
customer approved without reading.

TIME
----
No wall clock. Nothing here reads the current time at all -- a proposal is a
statement about what should happen, not about now, and the report is phrased
from figures it is handed.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
from enum import Enum
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from veyviz_agent.rules import (
    DEFAULT_THRESHOLDS,
    LoadBinding,
    LoadKind,
    Rule,
    RuleConfigurationError,
    Thresholds,
    default_rules,
    load_bindings,
)
from veyviz_agent.types import ActuationDenied, Proposal

_LOG = logging.getLogger("veyviz.llm")

__all__ = [
    "CannotAutomate",
    "Draft",
    "Vocabulary",
    "Interpreter",
    "Phraser",
    "TemplatePhraser",
    "build_rule",
    "propose",
    "interpret",
    "rule_as_dict",
    "render_proposal",
    "monthly_report_prose",
    "inr",
    "apply",
    "LOAD_WORDS",
    "ROOM_WORDS",
    "NEGATION_WORDS",
    "KIND_PRIORITY",
]


# ----------------------------------------------------------------- refusals


class CannotAutomate(ValueError):
    """This request will not become an automation, and here is why in words.

    The message is customer-facing on purpose: it is read back over TTS and
    shown in the app. "Unsupported intent" helps nobody; "a socket can have an
    immersion rod in it, so Veyviz never automates one" is an answer.
    """

    def __init__(self, reason: str, *, utterance: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.utterance = utterance


#: Why the two never-automated loads are never automated, in the customer's
#: language rather than the engine's. ``rules.py`` has the same refusal aimed at
#: an installer reading a stack trace; this one is aimed at a person who just
#: asked out loud and deserves a reason rather than an error.
REFUSAL_TEXT: Dict[LoadKind, str] = {
    LoadKind.SOCKET: (
        "I will not automate a socket. There is no way for me to know whether "
        "what is plugged into it today is a phone charger or an immersion rod, "
        "and switching the wrong one is not a mistake I can take back."
    ),
    LoadKind.POOJA_LAMP: (
        "I will not automate the pooja lamp. It stays on. A shrine going dark "
        "because a rule decided so is not a fault worth risking to save five "
        "watts."
    ),
}


# ------------------------------------------------------------------ lexicon


#: Spoken words to the row of the policy table they name. Both scripts, plus the
#: romanised forms people type into a phone keyboard. This is a lexicon, not a
#: language model: everything it does not recognise, it refuses.
LOAD_WORDS: Dict[str, LoadKind] = {
    # light
    "light": LoadKind.LIGHT,
    "lights": LoadKind.LIGHT,
    "lamp": LoadKind.LIGHT,
    "bulb": LoadKind.LIGHT,
    "tube": LoadKind.LIGHT,
    "ലൈറ്റ്": LoadKind.LIGHT,
    "വിളക്ക്": LoadKind.LIGHT,
    "vilakku": LoadKind.LIGHT,
    # corridor
    "corridor": LoadKind.CORRIDOR,
    "passage": LoadKind.CORRIDOR,
    "hallway": LoadKind.CORRIDOR,
    "landing": LoadKind.CORRIDOR,
    "ഇടനാഴി": LoadKind.CORRIDOR,
    # outdoor
    "outdoor": LoadKind.OUTDOOR,
    "outside": LoadKind.OUTDOOR,
    "porch": LoadKind.OUTDOOR,
    "veranda": LoadKind.OUTDOOR,
    "verandah": LoadKind.OUTDOOR,
    "compound": LoadKind.OUTDOOR,
    "gate": LoadKind.OUTDOOR,
    "പുറത്തെ": LoadKind.OUTDOOR,
    "മുറ്റത്തെ": LoadKind.OUTDOOR,
    # fan
    "fan": LoadKind.FAN,
    "ഫാൻ": LoadKind.FAN,
    "fanu": LoadKind.FAN,
    # socket -- present so the refusal can be specific rather than "I did not
    # understand", which would read like a bug the customer should retry.
    "socket": LoadKind.SOCKET,
    "sockets": LoadKind.SOCKET,
    "plug": LoadKind.SOCKET,
    "plugpoint": LoadKind.SOCKET,
    "outlet": LoadKind.SOCKET,
    "സോക്കറ്റ്": LoadKind.SOCKET,
    "പ്ലഗ്": LoadKind.SOCKET,
    # ac
    "ac": LoadKind.AC,
    "a/c": LoadKind.AC,
    "aircon": LoadKind.AC,
    "എസി": LoadKind.AC,
    "എ.സി": LoadKind.AC,
    # geyser
    "geyser": LoadKind.GEYSER,
    "heater": LoadKind.GEYSER,
    "waterheater": LoadKind.GEYSER,
    "ഗീസർ": LoadKind.GEYSER,
    "ചൂടുവെള്ളം": LoadKind.GEYSER,
    # pooja lamp
    "pooja": LoadKind.POOJA_LAMP,
    "puja": LoadKind.POOJA_LAMP,
    "shrine": LoadKind.POOJA_LAMP,
    "nilavilakku": LoadKind.POOJA_LAMP,
    "നിലവിളക്ക്": LoadKind.POOJA_LAMP,
    "പൂജ": LoadKind.POOJA_LAMP,
    # pump
    "pump": LoadKind.PUMP,
    "motor": LoadKind.PUMP,
    "borewell": LoadKind.PUMP,
    "പമ്പ്": LoadKind.PUMP,
    "മോട്ടോർ": LoadKind.PUMP,
}

#: Most specific first. "pooja lamp" contains "lamp", and resolving that to a
#: light rule would automate a shrine -- so specificity is not a nicety here.
KIND_PRIORITY: Tuple[LoadKind, ...] = (
    LoadKind.POOJA_LAMP,
    LoadKind.GEYSER,
    LoadKind.AC,
    LoadKind.PUMP,
    LoadKind.SOCKET,
    LoadKind.OUTDOOR,
    LoadKind.CORRIDOR,
    LoadKind.FAN,
    LoadKind.LIGHT,
)

#: Generic room words. A site's own room names are always synonyms of
#: themselves, so a house with rooms called ``annexe`` still works; this table
#: only covers the words people use instead of the installer's labels.
ROOM_WORDS: Dict[str, Tuple[str, ...]] = {
    "living": ("living", "livingroom", "hall", "sitting", "drawing", "ഹാൾ", "സ്വീകരണമുറി"),
    "kitchen": ("kitchen", "അടുക്കള"),
    "bed1": ("bed1", "bedroom", "master", "കിടപ്പുമുറി", "ബെഡ്റൂം"),
    "bed2": ("bed2", "guestroom", "guest"),
    "bath1": ("bath1", "bathroom", "bath", "കുളിമുറി"),
    "utility": ("utility", "workarea", "വർക്ക്ഏരിയ"),
    "outdoor": ("outdoor", "outside", "porch", "compound", "veranda", "പുറത്ത്", "മുറ്റം"),
}

#: What to say when somebody asks for something *not* to be automated. A hold
#: is the honest answer: it lives on the ESP32, so it keeps working with the hub
#: unplugged, which no rule of ours can promise.
_HOLD_ADVICE = (
    "That sounds like you want it left alone rather than automated. Flip the "
    "wall switch three times to put a hold on that channel -- a hold beats any "
    "rule I could write, and it does not need me to be running."
)

#: A sentence carrying one of these is asking for something *not* to happen.
#: The right answer to "never switch the corridor light on" is a manual hold,
#: not an inverted automation, so the module says so rather than inventing one.
NEGATION_WORDS: Tuple[str, ...] = (
    "never",
    "don't",
    "dont",
    "do not",
    "stop",
    "leave it alone",
    "വേണ്ട",
    "അരുത്",
)

#: Words that mean "when nobody is there", used to spot an off-only request.
_OFF_WORDS: Tuple[str, ...] = ("off", "switch off", "turn off", "ഓഫ്")

#: Punctuation split only. Malayalam clusters carry combining marks that are not
#: ``\w``, so a character-class tokeniser would shred ``വിളക്ക്`` into pieces.
_SPLIT_RE = re.compile(r"[\s,;:!?()\[\]\"'‘’“”]+")

_TEMP_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:°\s*c?|deg(?:ree)?s?\s*c?|celsius|ഡിഗ്രി|c\b)",
    re.IGNORECASE,
)
_LUX_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:lux|lx)\b", re.IGNORECASE)
_MINUTES_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:min\b|mins\b|minute|minutes|മിനിറ്റ്)", re.IGNORECASE
)
_SECONDS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:sec\b|secs\b|second|seconds)", re.IGNORECASE)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent|ശതമാനം)", re.IGNORECASE)
_CLOCK_RE = re.compile(r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?", re.IGNORECASE)
_HOUR_RE = re.compile(r"\b(\d{1,2})\s*(am|pm)\b", re.IGNORECASE)
_COMPARE_RE = re.compile(
    r"(?:above|over|below|under|more than|less than|hotter than|colder than|"
    r"darker than|brighter than)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _words(text: str) -> Tuple[str, ...]:
    """Lowercased tokens, punctuation stripped, Malayalam clusters intact."""
    return tuple(part for part in _SPLIT_RE.split(text.lower().strip()) if part)


def _mentions(text: str, words: Sequence[str], needles: Iterable[str]) -> bool:
    """Does the sentence carry any of these?

    Single needles must match a whole token -- ``"off"`` must not be found
    inside ``"office"``, and ``"on"`` must not be found inside ``"kitchen"``.
    Needles containing a space are matched against the raw text, because a
    phrase cannot be a token.
    """
    lowered = text.lower()
    token_set = set(words)
    for needle in needles:
        if " " in needle:
            if needle in lowered:
                return True
        elif needle in token_set:
            return True
    return False


# -------------------------------------------------------------------- drafts


@dataclass(frozen=True)
class Draft:
    """A parsed intent: which load, and which policy numbers to move.

    This is the entire surface a language model is allowed to produce. There is
    no field here for an entity to switch, a command to send, or a condition to
    invent -- only the load the customer named and thresholds the policy table
    already exposes. A draft that asked for something outside the table would
    have nowhere to put it.

    Every quantity is optional; ``None`` means "use the shipped default", which
    is what a sentence that did not mention a number means.
    """

    #: Site load name from the install survey, e.g. ``"fan_bed1"``.
    load: str
    kind: LoadKind
    room: str = ""
    #: Verbatim, so the approval screen can show what was actually said.
    utterance: str = ""
    lux: Optional[float] = None
    temperature_c: Optional[float] = None
    dwell_s: Optional[float] = None
    timeout_s: Optional[float] = None
    brightness: Optional[float] = None
    start: Optional[dtime] = None
    end: Optional[dtime] = None
    arrival_minutes: Optional[float] = None
    tank_on_below_pct: Optional[float] = None
    tank_off_above_pct: Optional[float] = None
    #: 0..1. How much of the sentence was actually understood, not how good the
    #: idea is. Shown next to the proposal so a shaky reading is visible.
    confidence: float = 0.0
    #: Human-readable notes about anything that was assumed rather than heard.
    assumptions: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        """JSON-shaped, so a draft can be stored and rebuilt exactly."""
        out: Dict[str, Any] = {
            "load": self.load,
            "kind": self.kind.value,
            "room": self.room,
            "utterance": self.utterance,
            "confidence": round(self.confidence, 3),
            "assumptions": list(self.assumptions),
        }
        for name in (
            "lux",
            "temperature_c",
            "dwell_s",
            "timeout_s",
            "brightness",
            "arrival_minutes",
            "tank_on_below_pct",
            "tank_off_above_pct",
        ):
            value = getattr(self, name)
            if value is not None:
                out[name] = float(value)
        for name in ("start", "end"):
            value = getattr(self, name)
            if value is not None:
                out[name] = value.isoformat(timespec="minutes")
        return out

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Draft":
        """Rebuild a draft from :meth:`to_dict`. The inverse, exactly."""
        kwargs: Dict[str, Any] = {
            "load": str(payload["load"]),
            "kind": LoadKind(str(payload["kind"])),
            "room": str(payload.get("room") or ""),
            "utterance": str(payload.get("utterance") or ""),
            "confidence": float(payload.get("confidence") or 0.0),
            "assumptions": tuple(payload.get("assumptions") or ()),
        }
        for name in (
            "lux",
            "temperature_c",
            "dwell_s",
            "timeout_s",
            "brightness",
            "arrival_minutes",
            "tank_on_below_pct",
            "tank_off_above_pct",
        ):
            if payload.get(name) is not None:
                kwargs[name] = float(payload[name])
        for name in ("start", "end"):
            raw = payload.get(name)
            if raw:
                hour, _, minute = str(raw).partition(":")
                kwargs[name] = dtime(int(hour), int(minute or 0))
        return cls(**kwargs)


# ---------------------------------------------------------------- vocabulary


@dataclass(frozen=True)
class Vocabulary:
    """What this house has, so a sentence can be resolved against it.

    Built from the site config's ``loads`` and ``sensors`` sections -- the same
    input :func:`veyviz_agent.rules.load_bindings` reads -- so the interpreter
    cannot name a load the house does not have.
    """

    bindings: Tuple[LoadBinding, ...] = ()
    thresholds: Thresholds = DEFAULT_THRESHOLDS
    #: Extra spoken-word aliases, ``{"amma's room": "bed2"}``, from the survey.
    room_aliases: Mapping[str, str] = dataclasses.field(default_factory=dict)
    load_aliases: Mapping[str, str] = dataclasses.field(default_factory=dict)

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any],
        *,
        thresholds: Optional[Thresholds] = None,
    ) -> "Vocabulary":
        """Read the site config. Raises if a load kind is unknown."""
        bindings = load_bindings(config)
        speech = dict(config.get("speech") or {})
        return cls(
            bindings=bindings,
            thresholds=thresholds or _thresholds_from_config(config),
            room_aliases={
                str(k).lower(): str(v) for k, v in (speech.get("rooms") or {}).items()
            },
            load_aliases={
                str(k).lower(): str(v) for k, v in (speech.get("loads") or {}).items()
            },
        )

    @property
    def rooms(self) -> Tuple[str, ...]:
        return tuple(dict.fromkeys(b.room for b in self.bindings if b.room))

    def binding(self, load: str) -> Optional[LoadBinding]:
        for candidate in self.bindings:
            if candidate.load == load:
                return candidate
        return None

    def room_of(self, words: Sequence[str]) -> Optional[str]:
        """Which room these words name, or None if they name none.

        Site-specific aliases win over the generic table, and an exact room name
        wins over both -- an installer who called a room ``hall`` should not be
        overruled by a synonym list written in a different house.
        """
        known = set(self.rooms)
        for word in words:
            if word in known:
                return word
            alias = self.room_aliases.get(word)
            if alias:
                return alias
        for word in words:
            for room, synonyms in ROOM_WORDS.items():
                if word in synonyms and room in known:
                    return room
        return None


def _thresholds_from_config(config: Mapping[str, Any]) -> Thresholds:
    """Site latitude and longitude, which the outdoor rule needs to exist."""
    site = config.get("site") or {}
    lat = site.get("latitude", config.get("latitude"))
    lon = site.get("longitude", config.get("longitude"))
    if lat is None or lon is None:
        return DEFAULT_THRESHOLDS
    return dataclasses.replace(
        DEFAULT_THRESHOLDS, latitude=float(lat), longitude=float(lon)
    )


# ------------------------------------------------------------ rule assembly


def _thresholds_for(
    draft: Draft, kind: LoadKind, base: Thresholds
) -> Thresholds:
    """Fold a draft's numbers into the shipped thresholds.

    Only fields that already exist on :class:`~veyviz_agent.rules.Thresholds`
    can be moved, which is the ceiling on what any drafting process -- keyword
    parser or hosted model -- can ask the engine to do.
    """
    overrides: Dict[str, Any] = {}
    if kind is LoadKind.LIGHT:
        if draft.lux is not None:
            overrides["lux"] = draft.lux
        if draft.timeout_s is not None:
            overrides["light_grace_s"] = draft.timeout_s
    elif kind is LoadKind.CORRIDOR:
        if draft.brightness is not None:
            overrides["corridor_brightness"] = draft.brightness
        if draft.timeout_s is not None:
            overrides["corridor_timeout_s"] = draft.timeout_s
    elif kind is LoadKind.FAN:
        if draft.temperature_c is not None:
            overrides["fan_temperature_c"] = draft.temperature_c
        if draft.dwell_s is not None:
            overrides["fan_dwell_s"] = draft.dwell_s
        if draft.timeout_s is not None:
            overrides["fan_off_after_s"] = draft.timeout_s
    elif kind is LoadKind.AC:
        if draft.arrival_minutes is not None:
            overrides["ac_arrival_minutes"] = draft.arrival_minutes
    elif kind is LoadKind.GEYSER:
        if draft.start is not None:
            overrides["geyser_start"] = draft.start
        if draft.end is not None:
            overrides["geyser_end"] = draft.end
    elif kind is LoadKind.PUMP:
        if draft.tank_on_below_pct is not None:
            overrides["pump_on_below_pct"] = draft.tank_on_below_pct
        if draft.tank_off_above_pct is not None:
            overrides["pump_off_above_pct"] = draft.tank_off_above_pct
    return dataclasses.replace(base, **overrides) if overrides else base


def _missing_sensor(binding: LoadBinding) -> Optional[str]:
    """Why this load cannot have a rule at all, in words, or None."""
    room = binding.room or "that room"
    if binding.kind is LoadKind.LIGHT and not binding.lux_key:
        return (
            f"There is no light-level sensor in the {room}, so I cannot promise "
            "the lamp would stay off in daylight. I would rather not offer the "
            "automation than offer one that switches a light on at noon."
        )
    if binding.kind is LoadKind.FAN and not binding.temperature_key:
        return (
            f"There is no temperature sensor in the {room}, so I have no way to "
            "tell whether it is hot enough to want the fan."
        )
    if binding.kind is LoadKind.PUMP and not binding.level_key:
        return (
            "There is no tank level sensor fitted, and a pump runs on tank "
            "level or it does not run at all."
        )
    return None


def build_rule(
    draft: Draft,
    binding: LoadBinding,
    *,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> Rule:
    """Turn a draft into a real :class:`~veyviz_agent.rules.Rule`.

    The rule is built by the engine's own builder, so a proposed automation is
    structurally identical to a shipped one -- same trigger, same conditions,
    same off-edge -- with only the constants the draft moved.

    Args:
        draft: the parsed intent.
        binding: what the house says is wired to that load.
        thresholds: shipped defaults, before the draft's overrides.

    Returns:
        A validated rule. Constructing it has already run
        :func:`veyviz_agent.rules.validate_rule`.

    Raises:
        CannotAutomate: the load is one of the two the engine refuses, the room
            lacks the sensor the policy needs, or the draft's numbers would
            produce a rule that fails validation.
    """
    if not binding.automatable:
        raise CannotAutomate(REFUSAL_TEXT[binding.kind], utterance=draft.utterance)
    reason = _missing_sensor(binding)
    if reason is not None:
        raise CannotAutomate(reason, utterance=draft.utterance)

    site_thresholds = _thresholds_for(draft, binding.kind, thresholds)
    try:
        built = default_rules([binding], thresholds=site_thresholds)
    except RuleConfigurationError as exc:
        # The numbers in the sentence produced a rule the policy will not
        # accept -- a two-minute fan dwell, a ten-minute corridor timeout.
        # Surfaced verbatim: the engine's reason is better than any paraphrase.
        raise CannotAutomate(str(exc), utterance=draft.utterance) from None
    if not built:
        raise CannotAutomate(
            f"I have nothing I could automate for {binding.load}.",
            utterance=draft.utterance,
        )
    return built[0]


# ------------------------------------------------------- rule serialisation


def _plain(value: Any) -> Any:
    """Anything a condition holds, as JSON-shaped data.

    Deliberately structural: it walks dataclass fields rather than asking a
    condition to render itself into a command, because this module must not be
    able to produce a command payload at all.
    """
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dtime):
        return value.isoformat(timespec="minutes")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out: Dict[str, Any] = {"type": type(value).__name__}
        describe = getattr(value, "describe", None)
        if callable(describe):
            out["reads"] = describe()
        for spec in dataclasses.fields(value):
            out[spec.name] = _plain(getattr(value, spec.name))
        return out
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def rule_as_dict(rule: Rule, *, draft: Optional[Draft] = None) -> Dict[str, Any]:
    """The rule as inert, inspectable data.

    ``draft`` is carried alongside so approval can rebuild the rule from the
    same input the customer was shown, rather than trusting an object cached
    somewhere between the two screens.
    """
    payload: Dict[str, Any] = {
        "name": rule.name,
        "load": rule.load,
        "load_kind": rule.load_kind.value,
        "room": rule.room,
        "target": rule.target,
        "trigger": {
            "kind": rule.trigger.kind.value,
            "room": rule.trigger.room,
            "entity": rule.trigger.entity,
            "reads": rule.trigger.describe(),
        },
        "conditions": [_plain(c) for c in rule.conditions],
        "actions": [{"type": type(a).__name__, "reads": a.describe()} for a in rule.actions],
        "off_conditions": [_plain(c) for c in rule.off_conditions],
        "off_actions": [
            {"type": type(a).__name__, "reads": a.describe()} for a in rule.off_actions
        ],
        "off_after_s": rule.off_after_s,
        "entities": list(rule.entity_keys()),
        "explain": rule.explain(),
        # Approving this replaces the shipped rule of the same name rather than
        # running alongside it. Two rules fighting over one relay is a light
        # that flickers at 3am and a support call nobody can reproduce.
        "replaces": rule.name,
    }
    if draft is not None:
        payload["draft"] = draft.to_dict()
    return payload


# -------------------------------------------------------------- proposals


def _title(rule: Rule, binding: LoadBinding) -> str:
    label = binding.load.replace("_", " ")
    return f"Automate the {label}"


def _explain(rule: Rule, draft: Draft, binding: LoadBinding) -> str:
    """Plain language, in the order a person checks it: what, when, and never.

    The "never" line is not decoration. Every one of these rules has an edge the
    customer cannot see from the sentence they said -- a light that releases on
    the room emptying rather than on the lux reading, a corridor clamped at
    night -- and approving an automation you have not been told the shape of is
    not approval.
    """
    lines: List[str] = [rule.explain()]
    if rule.off_conditions:
        release = " and ".join(c.describe() for c in rule.off_conditions)
        if rule.off_after_s > 0.0:
            lines.append(
                f"It switches back off once {release}, after "
                f"{_duration(rule.off_after_s)}."
            )
        else:
            lines.append(f"It switches back off once {release}.")
    caveat = _caveat(rule.load_kind)
    if caveat:
        lines.append(caveat)
    for note in draft.assumptions:
        lines.append(note)
    lines.append(
        "Nothing happens until you approve it, and a manual hold on the switch "
        "overrides it afterwards."
    )
    return " ".join(lines)


def _caveat(kind: LoadKind) -> str:
    """The thing about this row of the table a customer would not guess."""
    if kind is LoadKind.LIGHT:
        return (
            "It will not switch on in daylight, and it will not switch itself "
            "off just because the lamp made the room bright."
        )
    if kind is LoadKind.CORRIDOR:
        return "At night it is capped at 20% brightness whatever the rule says."
    if kind is LoadKind.OUTDOOR:
        return (
            "It runs on the calculated sunset and sunrise for this address, not "
            "on a light sensor, so a dark afternoon will not switch it on."
        )
    if kind is LoadKind.FAN:
        return "A walk-through will not start it; somebody has to stay."
    if kind is LoadKind.AC:
        return (
            "It starts ahead of somebody arriving, never in reaction to the room "
            "already being hot."
        )
    if kind is LoadKind.GEYSER:
        return "Outside that window it stays off, whatever the usage pattern says."
    if kind is LoadKind.PUMP:
        return (
            "It runs on tank level only. Nobody being home makes no difference "
            "to whether the tank needs filling."
        )
    return ""


def _duration(seconds: float) -> str:
    if seconds >= 60.0 and seconds % 60.0 == 0.0:
        minutes = int(seconds // 60)
        return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"
    return f"{seconds:g} seconds"


def propose(
    draft: Draft,
    binding: LoadBinding,
    *,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    source: str = "llm",
) -> Proposal:
    """Build the rule and wrap it in a :class:`Proposal` awaiting a human yes.

    Raises:
        CannotAutomate: see :func:`build_rule`.
    """
    rule = build_rule(draft, binding, thresholds=thresholds)
    return Proposal(
        title=_title(rule, binding),
        explanation=_explain(rule, draft, binding),
        rule=rule_as_dict(rule, draft=draft),
        source=source,
        confidence=round(max(0.0, min(1.0, draft.confidence)), 3),
    )


def rebuild(
    proposal: Proposal,
    vocabulary: Vocabulary,
) -> Rule:
    """Rebuild the rule a proposal describes, from the proposal itself.

    Approval installs *this*, not a cached object: the customer approved a
    sentence and a set of numbers, and the rule that gets loaded is derived from
    exactly those. There is no path by which the thing installed differs from
    the thing shown.

    Raises:
        CannotAutomate: the proposal does not carry a draft, names a load this
            house no longer has, or would not validate today.
    """
    payload = proposal.rule.get("draft") if isinstance(proposal.rule, Mapping) else None
    if not isinstance(payload, Mapping):
        raise CannotAutomate(
            "this proposal carries no draft, so there is nothing to rebuild it "
            "from -- refusing rather than guessing at what it meant"
        )
    draft = Draft.from_dict(payload)
    binding = vocabulary.binding(draft.load)
    if binding is None:
        raise CannotAutomate(
            f"this house no longer has a load called {draft.load!r}"
        )
    return build_rule(draft, binding, thresholds=vocabulary.thresholds)


def render_proposal(proposal: Proposal) -> str:
    """The approval card, as one block of text ready to be read aloud."""
    lines = [proposal.title + ".", proposal.explanation]
    if proposal.confidence < 0.6:
        lines.append(
            "I am not fully sure I understood that, so please read it before "
            "you agree."
        )
    return "\n".join(lines)


# ------------------------------------------------------------- interpreter


class Interpreter:
    """Sentence in, :class:`Proposal` or :class:`CannotAutomate` out.

    Args:
        vocabulary: what this house has.
        thresholds: shipped defaults; the vocabulary's own are used if omitted.
    """

    def __init__(
        self,
        vocabulary: Vocabulary,
        *,
        thresholds: Optional[Thresholds] = None,
    ) -> None:
        self.vocabulary = vocabulary
        self.thresholds = thresholds or vocabulary.thresholds

    # ---------------------------------------------------------------- public

    def interpret(self, utterance: str) -> Proposal:
        """Parse a sentence into a proposal.

        Raises:
            CannotAutomate: the sentence names nothing this house has, names
                two things equally well, asks for a load that is never
                automated, or asks for something the policy table refuses.
        """
        draft, binding = self.draft(utterance)
        return propose(draft, binding, thresholds=self.thresholds, source="voice")

    def reply(self, utterance: str) -> str:
        """The answer, whatever it is -- a proposal to approve, or a refusal.

        Returns text rather than raising, because this is what gets spoken back
        and a customer who asked a question deserves a sentence either way.
        """
        try:
            return render_proposal(self.interpret(utterance))
        except CannotAutomate as exc:
            return exc.reason

    # --------------------------------------------------------------- parsing

    def draft(self, utterance: str) -> Tuple[Draft, LoadBinding]:
        """Resolve a sentence to one load and a set of thresholds.

        Raises:
            CannotAutomate: nothing matched, or too much did.
        """
        text = utterance.strip()
        if not text:
            raise CannotAutomate("I did not catch that.", utterance=utterance)
        words = _words(text)

        negated = _mentions(text, words, NEGATION_WORDS)
        try:
            binding, understood = self._resolve(words, utterance)
        except CannotAutomate:
            # "Never switch the corridor light on" in a house with no corridor
            # is still a request to leave something alone, and the useful answer
            # is the hold, not a quibble about the load list.
            if negated:
                raise CannotAutomate(_HOLD_ADVICE, utterance=utterance) from None
            raise
        if not binding.automatable:
            # The specific refusal beats the generic one: "I never automate a
            # socket" answers the question, "put a hold on it" does not.
            raise CannotAutomate(REFUSAL_TEXT[binding.kind], utterance=utterance)
        if negated:
            raise CannotAutomate(_HOLD_ADVICE, utterance=utterance)
        if _mentions(text, words, _OFF_WORDS) and "on" not in words:
            raise CannotAutomate(
                "Every automation I can offer switches something on and lets go "
                "of it again; there is no switch-off-only rule. Tell me what "
                "should turn it on and the off edge comes with it.",
                utterance=utterance,
            )

        draft = self._quantities(text, binding, understood, utterance)
        return draft, binding

    def _resolve(
        self, words: Sequence[str], utterance: str
    ) -> Tuple[LoadBinding, float]:
        """Which load the sentence names, and how sure that is.

        Ambiguity is refused, not resolved by picking the first match. Two fans
        in a house means "turn the fan on when it is hot" is a question, and
        answering the wrong room is worse than asking which.
        """
        alias_target = None
        for word in words:
            alias_target = self.vocabulary.load_aliases.get(word)
            if alias_target:
                break
        if alias_target:
            binding = self.vocabulary.binding(alias_target)
            if binding is not None:
                return binding, 1.0

        for word in words:
            direct = self.vocabulary.binding(word)
            if direct is not None:
                return direct, 1.0

        kinds = {LOAD_WORDS[w] for w in words if w in LOAD_WORDS}
        if not kinds:
            raise CannotAutomate(
                "I could not tell which light, fan or appliance you meant. Name "
                "the room and the thing -- \"the bedroom fan\", say.",
                utterance=utterance,
            )
        kind = next(k for k in KIND_PRIORITY if k in kinds)

        candidates = [b for b in self.vocabulary.bindings if b.kind is kind]
        if not candidates:
            raise CannotAutomate(
                f"This house has no {kind.value.replace('_', ' ')} that I know of.",
                utterance=utterance,
            )

        room = self.vocabulary.room_of(words)
        if room is not None:
            in_room = [b for b in candidates if b.room == room]
            if not in_room:
                raise CannotAutomate(
                    f"There is no {kind.value.replace('_', ' ')} in the {room} "
                    "on my list.",
                    utterance=utterance,
                )
            if len(in_room) > 1:
                names = ", ".join(sorted(b.load for b in in_room))
                raise CannotAutomate(
                    f"There is more than one in the {room}: {names}. Which one?",
                    utterance=utterance,
                )
            return in_room[0], 1.0

        if len(candidates) > 1:
            rooms = ", ".join(sorted({b.room or "?" for b in candidates}))
            raise CannotAutomate(
                f"Which room? I have a {kind.value.replace('_', ' ')} in {rooms}.",
                utterance=utterance,
            )
        # One of its kind in the house and no room said: unambiguous, but the
        # room was inferred rather than heard, so the confidence says so.
        return candidates[0], 0.8

    def _quantities(
        self,
        text: str,
        binding: LoadBinding,
        understood: float,
        utterance: str,
    ) -> Draft:
        """Pull the numbers out of the sentence and attribute them to the load.

        A number with a unit is attributed by its unit. A bare number after a
        comparison word is attributed to the one quantity this row of the policy
        table has a threshold for, and the assumption is written down so it
        appears on the approval screen. A number that can be attributed neither
        way is dropped, because the shipped default is a known quantity and a
        guessed threshold is not.
        """
        kind = binding.kind
        fields: Dict[str, Any] = {}
        assumptions: List[str] = []
        heard = 0

        temp = _last_float(_TEMP_RE, text)
        lux = _last_float(_LUX_RE, text)
        minutes = _last_float(_MINUTES_RE, text)
        seconds = _last_float(_SECONDS_RE, text)
        percent = _last_float(_PERCENT_RE, text)
        times = _clock_times(text)

        if temp is not None:
            fields["temperature_c"] = temp
            heard += 1
        if lux is not None:
            fields["lux"] = lux
            heard += 1
        if percent is not None:
            heard += 1
            if kind is LoadKind.PUMP:
                fields["tank_on_below_pct"] = percent
            else:
                fields["brightness"] = percent / 100.0
        span_s = None
        if minutes is not None:
            span_s = minutes * 60.0
        elif seconds is not None:
            span_s = seconds
        if span_s is not None:
            heard += 1
            if kind is LoadKind.FAN:
                fields["dwell_s"] = span_s
            elif kind is LoadKind.AC:
                fields["arrival_minutes"] = span_s / 60.0
            else:
                fields["timeout_s"] = span_s
        if times:
            heard += 1
            fields["start"] = times[0]
            if len(times) > 1:
                fields["end"] = times[1]

        if not fields:
            bare = _COMPARE_RE.findall(text)
            natural = _NATURAL_QUANTITY.get(kind)
            if len(bare) == 1 and natural is not None:
                value = float(bare[0])
                fields[natural[0]] = value * natural[1]
                assumptions.append(
                    f"I read {bare[0]} as {natural[2]}, which is the only "
                    f"threshold a {kind.value.replace('_', ' ')} rule has."
                )
                heard += 1
            elif len(bare) > 1:
                raise CannotAutomate(
                    "There is more than one number in that and I cannot tell "
                    "what they refer to. Say the units -- \"above 29 degrees\", "
                    "\"below 200 lux\".",
                    utterance=utterance,
                )

        if heard == 0:
            assumptions.append("I used the standard settings, since you did not name any.")

        confidence = min(1.0, understood * (0.7 + 0.3 * min(heard, 1)))
        return Draft(
            load=binding.load,
            kind=kind,
            room=binding.room,
            utterance=utterance,
            confidence=confidence,
            assumptions=tuple(assumptions),
            **fields,
        )


#: The one threshold each row of the table has, for attributing a bare number:
#: ``(draft field, multiplier, how it is phrased back)``.
_NATURAL_QUANTITY: Dict[LoadKind, Tuple[str, float, str]] = {
    LoadKind.LIGHT: ("lux", 1.0, "a light level in lux"),
    LoadKind.FAN: ("temperature_c", 1.0, "degrees Celsius"),
    LoadKind.CORRIDOR: ("timeout_s", 60.0, "minutes before it switches off"),
    LoadKind.AC: ("arrival_minutes", 1.0, "minutes before somebody arrives"),
    LoadKind.PUMP: ("tank_on_below_pct", 1.0, "a tank level percentage"),
}


def _last_float(pattern: "re.Pattern[str]", text: str) -> Optional[float]:
    """The last match, because people correct themselves mid-sentence."""
    found = pattern.findall(text)
    if not found:
        return None
    match = found[-1]
    if isinstance(match, tuple):
        match = match[0]
    return float(match)


def _clock_times(text: str) -> Tuple[dtime, ...]:
    """Every clock time in the sentence, in order, as local wall times."""
    out: List[dtime] = []
    for hour_s, minute_s, meridiem in _CLOCK_RE.findall(text):
        out.append(_clock(int(hour_s), int(minute_s), meridiem))
    # The bare-hour pass runs on what is left after the h:mm matches are cut
    # out, or "5:30 am" would also read as "30 am" and put a second, invented
    # time in the window.
    residual = _CLOCK_RE.sub(" ", text)
    for hour_s, meridiem in _HOUR_RE.findall(residual):
        candidate = _clock(int(hour_s), 0, meridiem)
        if candidate not in out:
            out.append(candidate)
    return tuple(out)


def _clock(hour: int, minute: int, meridiem: str) -> dtime:
    token = (meridiem or "").lower()
    if token == "pm" and hour < 12:
        hour += 12
    elif token == "am" and hour == 12:
        hour = 0
    return dtime(hour % 24, minute % 60)


def interpret(utterance: str, vocabulary: Vocabulary) -> Proposal:
    """One-shot convenience over :class:`Interpreter`."""
    return Interpreter(vocabulary).interpret(utterance)


# ------------------------------------------------------------------ prose


class Phraser(Protocol):
    """How a report is turned into sentences.

    A protocol so a hosted model can render the same figures in Malayalam, or in
    a house style, without this module learning how to open a socket. Any
    networked implementation lives outside the hub's control path -- see
    ``cloud.py`` -- and receives figures that have already been rounded,
    labelled and disclosed. A phraser can change the words; it cannot change
    the numbers, and it cannot switch anything.
    """

    language: str

    def sentence(self, key: str, **values: Any) -> str: ...


class TemplatePhraser:
    """The shipped phraser: deterministic templates, no model, no network.

    Boring on purpose. A monthly report that reads slightly differently every
    month is a report a customer stops trusting, and a report that occasionally
    invents a figure is worse than no report.
    """

    language = "en"

    def sentence(self, key: str, **values: Any) -> str:
        template = _TEMPLATES.get(key)
        if template is None:
            return ""
        return template.format(**values)


_TEMPLATES: Dict[str, str] = {
    "heading": "Your {month} electricity report.",
    "spend": "The bill so far comes to {amount}{label}.",
    "spend_unknown": (
        "I cannot put a figure on the bill yet: {why}. I would rather say that "
        "than show you a number I do not stand behind."
    ),
    "disclosure": "That figure is {disclosure}.",
    "projection": "At the present rate the cycle finishes around {units} units.",
    "projection_withheld": (
        "It is too early in the cycle to project the month end: {why}."
    ),
    "boundary_clear": (
        "You are on course to stay under the {boundary}-unit slab, which is "
        "where you want to be."
    ),
    "boundary_cross": (
        "You are on course to cross {boundary} units. Crossing it re-rates the "
        "whole month, not just the units above the line, and that is worth "
        "about {cost} on this bill."
    ),
    "appliance_ok": "Nothing in the house is behaving oddly this month.",
    "appliance_flag": "{label}: {message}",
    "notifications": (
        "I interrupted you {used} time(s) this month out of the {allowed} I am "
        "allowed. Everything else is in this report."
    ),
    "estimated": " (estimated)",
}


def inr(amount: Optional[float]) -> str:
    """Rupees, grouped the way an Indian bill groups them: 1,23,456.

    ``None`` becomes "not known" and never a zero. A missing figure rendered as
    ₹0 is the exact failure rule 5 exists to prevent -- it looks like good news.
    """
    if amount is None:
        return "not known"
    negative = amount < 0
    whole = f"{abs(amount):.2f}"
    integer, _, fraction = whole.partition(".")
    if len(integer) > 3:
        head, tail = integer[:-3], integer[-3:]
        parts: List[str] = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        integer = ",".join(parts + [tail])
    rendered = f"₹{integer}.{fraction}"
    return f"-{rendered}" if negative else rendered


def monthly_report_prose(
    report: Mapping[str, Any],
    *,
    phraser: Optional[Phraser] = None,
) -> str:
    """Phrase one month's figures as paragraphs a person will actually read.

    Args:
        report: the month's numbers. Every key is optional and a missing one is
            simply not mentioned -- the report never fills a gap with a guess.

            ``month``
                Display label, e.g. ``"June 2025"``.
            ``bill``
                :meth:`veyviz_agent.tariff.Bill.as_dict` output.
            ``projection``
                :meth:`veyviz_agent.tariff.Projection.as_dict` output.
            ``boundary``
                The slab boundary in play, from ``tariff.next_boundary``.
            ``crossing_cost_inr``
                What crossing it costs, from ``tariff.crossing_cost``.
            ``appliances``
                ``[{"label": ..., "message": ..., "confidence": ...}]``.
            ``pushes_used`` / ``pushes_allowed``
                From ``notify.monthly_report``.
        phraser: how to turn keys into sentences. Defaults to the shipped
            templates.

    Returns:
        The report as text. Money in rupees; an estimated figure is labelled
        every single place it appears, not once in a footnote.
    """
    say = phraser or TemplatePhraser()
    paragraphs: List[str] = []

    month = str(report.get("month") or "").strip()
    if month:
        paragraphs.append(say.sentence("heading", month=month))

    paragraphs.extend(_spend_paragraph(report, say))
    paragraphs.extend(_slab_paragraph(report, say))
    paragraphs.extend(_appliance_paragraph(report, say))

    used = report.get("pushes_used")
    allowed = report.get("pushes_allowed")
    if used is not None and allowed is not None:
        paragraphs.append(say.sentence("notifications", used=int(used), allowed=int(allowed)))

    return "\n\n".join(p for p in paragraphs if p)


def _label_for(confidence: Any, say: Phraser) -> str:
    """The estimated tag, wherever an estimated figure is displayed."""
    if str(getattr(confidence, "value", confidence) or "") == "estimated":
        return say.sentence("estimated")
    return ""


def _spend_paragraph(report: Mapping[str, Any], say: Phraser) -> List[str]:
    bill = report.get("bill")
    if not isinstance(bill, Mapping):
        total = report.get("rupees_total")
        if total is None:
            return []
        return [say.sentence("spend", amount=inr(float(total)), label="")]

    total = bill.get("total_inr")
    label = _label_for(bill.get("confidence"), say)
    out: List[str] = []
    if total is None:
        out.append(
            say.sentence("spend_unknown", why="the charge components are not known")
        )
        return out
    out.append(say.sentence("spend", amount=inr(float(total)), label=label))
    disclosure = bill.get("disclosure")
    if disclosure:
        # The omission is stated in the same breath as the number it is missing
        # from. A disclosure at the bottom of a page is a disclosure nobody read.
        out.append(say.sentence("disclosure", disclosure=disclosure))
    return out


def _slab_paragraph(report: Mapping[str, Any], say: Phraser) -> List[str]:
    projection = report.get("projection")
    if not isinstance(projection, Mapping):
        return []
    out: List[str] = []
    withheld = projection.get("projection_withheld_because")
    if withheld or str(projection.get("confidence")) == "unknown":
        # No number at all when the projection is not usable. Showing the point
        # estimate "for information" is how a day-7 extrapolation of a 60-day
        # cycle ends up quoted back at you as a promise.
        out.append(
            say.sentence(
                "projection_withheld",
                why=withheld or "there is not enough of the cycle to go on yet",
            )
        )
        return out

    units = projection.get("projected_units")
    if units is not None:
        out.append(say.sentence("projection", units=f"{float(units):.0f}"))

    boundary = report.get("boundary")
    if boundary is None:
        return out
    low = projection.get("projection_low_units")
    crossing = low is not None and float(low) > float(boundary)
    if crossing:
        out.append(
            say.sentence(
                "boundary_cross",
                boundary=int(boundary),
                cost=inr(_float_or_none(report.get("crossing_cost_inr"))),
            )
        )
    else:
        out.append(say.sentence("boundary_clear", boundary=int(boundary)))
    return out


def _appliance_paragraph(report: Mapping[str, Any], say: Phraser) -> List[str]:
    rows = report.get("appliances")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return []
    lines: List[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        message = str(row.get("message") or "").strip()
        if not message:
            continue
        lines.append(
            say.sentence(
                "appliance_flag",
                label=str(row.get("label") or row.get("name") or "An appliance"),
                message=message + _label_for(row.get("confidence"), say),
            )
        )
    if not lines:
        return [say.sentence("appliance_ok")]
    return ["\n".join(lines)]


def _float_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------- the boundary


def apply(proposal: Proposal) -> None:
    """Never. This exists to say so out loud.

    A maintainer looking for "how do I make this proposal happen" finds this
    function, and this docstring, instead of finding nothing and adding an
    agent reference to the class above. Applying a proposal is the rule
    engine's job, after a person has agreed: rebuild the rule with
    :func:`rebuild` and hand it to ``RuleEngine.add``.

    Raises:
        ActuationDenied: always.
    """
    raise ActuationDenied(
        f"llm.py cannot act on {proposal.title!r}, or on anything else. A "
        "proposal becomes real when a person approves it and rules.RuleEngine "
        "loads it -- rebuild it with llm.rebuild() and add it there. If this "
        "function ever grows a body, the approval step has stopped meaning "
        "anything."
    )
