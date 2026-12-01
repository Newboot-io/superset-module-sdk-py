"""The incident rule, free of I/O: decides from the corrosion scores of one stream whether a
corrosion incident starts. The code decides; the language model only explains afterwards.

Rules (parameters from the twin, defaults below):
- a full window of the last `window` scores, at least `minHits` of them >= `threshold`, fires;
- an incident fires once; the stream re-arms when a full window has at most `rearmMaxHits`
  qualifying scores;
- `cooldownSeconds` after a fire, a crossing is suppressed, and needs a re-arm and a new
  crossing before it can fire;
- stale, future and out-of-order scores (by their capture time) are ignored; a gap longer than
  `gapSeconds` clears the window but does not re-arm an active incident.

State lives in memory: a restart starts every stream empty and armed. Event ids are UUIDv5 of
the stream and the firing score's capture time, so a replayed score never makes a second
incident id downstream."""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

# Event ids are UUIDv5 in this namespace (the reference prototype's, kept so ids stay stable).
EVENT_NAMESPACE = uuid.UUID("6f1d3c3e-6a8f-4d55-9a57-1257c0a1e5e1")
EVENT_ID_SEPARATOR = "|"
MS_PER_S = 1000

SCORE_NAME = "corrosion_score"
SCORE_NAMES = (SCORE_NAME, "defect_score")
SCORE_PREFIXES = tuple(f"{name}_" for name in SCORE_NAMES)
MIN_SCORE = 0.0
MAX_SCORE = 1.0

# Twin fields and their bounds. Defaults follow Newboot-io/newboot-on-premise#1257.
COOLDOWN_FIELD = "cooldownSeconds"
GAP_FIELD = "gapSeconds"
MAX_AGE_FIELD = "maxAgeSeconds"
MAX_SKEW_FIELD = "maxSkewSeconds"
MIN_HITS_FIELD = "minHits"
REARM_FIELD = "rearmMaxHits"
THRESHOLD_FIELD = "threshold"
WINDOW_FIELD = "window"

DEFAULT_COOLDOWN_S = 60.0
DEFAULT_GAP_S = 30.0
DEFAULT_MAX_AGE_S = 120.0
DEFAULT_MAX_SKEW_S = 5.0
DEFAULT_MIN_HITS = 5
DEFAULT_REARM_MAX_HITS = 1
DEFAULT_THRESHOLD = 0.85
DEFAULT_WINDOW = 10

MAX_SECONDS = 86_400.0  # one day: any duration field
MIN_WINDOW = 1
MAX_WINDOW = 30  # keeps an incident's evidence, and so its report, small


class Decision(str, Enum):
    FIRED = "fired"
    FUTURE = "future"
    OUT_OF_ORDER = "out_of_order"
    REARMED = "rearmed"
    RECORDED = "recorded"
    STALE = "stale"
    SUPPRESSED = "suppressed"


class Mode(str, Enum):
    ACTIVE = "active"  # fired; waits for a re-arm
    ARMED = "armed"  # may fire
    SUPPRESSED = "suppressed"  # crossed inside the cooldown; waits for a re-arm


@dataclass(frozen=True)
class Rules:
    cooldown_s: float = DEFAULT_COOLDOWN_S
    gap_s: float = DEFAULT_GAP_S
    max_age_s: float = DEFAULT_MAX_AGE_S
    max_skew_s: float = DEFAULT_MAX_SKEW_S
    min_hits: int = DEFAULT_MIN_HITS
    rearm_max_hits: int = DEFAULT_REARM_MAX_HITS
    threshold: float = DEFAULT_THRESHOLD
    window: int = DEFAULT_WINDOW


@dataclass(frozen=True)
class Settings:
    """The rules read from the twin, and the fields that fell back to their default."""

    defaulted: tuple[str, ...]
    rules: Rules


@dataclass(frozen=True)
class Sample:
    """One corrosion score and its capture time (epoch ms)."""

    score: float
    timestamp_ms: int


@dataclass(frozen=True)
class StreamState:
    last_fire_ms: int | None = None
    last_ms: int | None = None
    mode: Mode = Mode.ARMED
    window: tuple[Sample, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Incident:
    """A fired rule: the decision and the measured evidence the report explains."""

    event_id: str
    evidence: tuple[Sample, ...]  # the window's qualifying scores, oldest first
    fired_ms: int
    rules: Rules
    stream: str
    window_size: int
    window_start_ms: int


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    incident: Incident | None
    state: StreamState


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _seconds(value: object) -> float | None:
    number = _number(value)
    return number if number is not None and 0 <= number <= MAX_SECONDS else None


def read_settings(twin: Mapping[str, Any]) -> Settings:
    """Each field read on its own: a missing or invalid one falls back to its default. Then the
    counts are checked together (re-arm < hits <= window); if they disagree, all three fall
    back."""
    defaults = Rules()
    defaulted: list[str] = []

    def pick(*, default: Any, name: str, valid: Any) -> Any:
        """The twin's value when `valid` holds it, else the default (and the name is noted)."""
        if valid is None:
            defaulted.append(name)
            return default
        return valid

    threshold = _number(twin.get(THRESHOLD_FIELD))
    window = _integer(twin.get(WINDOW_FIELD))
    rules = Rules(
        cooldown_s=pick(
            default=defaults.cooldown_s,
            name=COOLDOWN_FIELD,
            valid=_seconds(twin.get(COOLDOWN_FIELD)),
        ),
        gap_s=pick(default=defaults.gap_s, name=GAP_FIELD, valid=_seconds(twin.get(GAP_FIELD))),
        max_age_s=pick(
            default=defaults.max_age_s,
            name=MAX_AGE_FIELD,
            valid=_seconds(twin.get(MAX_AGE_FIELD)),
        ),
        max_skew_s=pick(
            default=defaults.max_skew_s,
            name=MAX_SKEW_FIELD,
            valid=_seconds(twin.get(MAX_SKEW_FIELD)),
        ),
        min_hits=pick(
            default=defaults.min_hits,
            name=MIN_HITS_FIELD,
            valid=_integer(twin.get(MIN_HITS_FIELD)),
        ),
        rearm_max_hits=pick(
            default=defaults.rearm_max_hits,
            name=REARM_FIELD,
            valid=_integer(twin.get(REARM_FIELD)),
        ),
        threshold=pick(
            default=defaults.threshold,
            name=THRESHOLD_FIELD,
            valid=threshold
            if threshold is not None and MIN_SCORE < threshold <= MAX_SCORE
            else None,
        ),
        window=pick(
            default=defaults.window,
            name=WINDOW_FIELD,
            valid=window if window is not None and MIN_WINDOW <= window <= MAX_WINDOW else None,
        ),
    )
    if not 0 <= rules.rearm_max_hits < rules.min_hits <= rules.window:
        counts = (MIN_HITS_FIELD, REARM_FIELD, WINDOW_FIELD)
        defaulted = [name for name in defaulted if name not in counts] + list(counts)
        rules = replace(
            rules,
            min_hits=defaults.min_hits,
            rearm_max_hits=defaults.rearm_max_hits,
            window=defaults.window,
        )
    return Settings(defaulted=tuple(sorted(defaulted)), rules=rules)


def is_score_name(name: str | None) -> bool:
    return name is not None and (name in SCORE_NAMES or name.startswith(SCORE_PREFIXES))


def score_sample(*, name: str | None, timestamp_ms: int, value: object) -> Sample | None:
    """A received value the rule uses: a number from 0 to 1 sent as `corrosion_score` or
    `corrosion_score_<suffix>`."""
    score = _number(value)
    if not is_score_name(name) or score is None or not MIN_SCORE <= score <= MAX_SCORE:
        return None
    return Sample(score=score, timestamp_ms=timestamp_ms)


def event_id(*, fired_ms: int, stream: str) -> str:
    return str(uuid.uuid5(EVENT_NAMESPACE, EVENT_ID_SEPARATOR.join((stream, str(fired_ms)))))


def observe(
    *, now_ms: int, rules: Rules, sample: Sample, state: StreamState, stream: str
) -> Outcome:
    """One score through the rule. A rejected score (stale, future, out of order or a duplicate
    capture time) leaves the state unchanged."""
    if sample.timestamp_ms < now_ms - rules.max_age_s * MS_PER_S:
        return Outcome(decision=Decision.STALE, incident=None, state=state)
    if sample.timestamp_ms > now_ms + rules.max_skew_s * MS_PER_S:
        return Outcome(decision=Decision.FUTURE, incident=None, state=state)
    if state.last_ms is not None and sample.timestamp_ms <= state.last_ms:
        return Outcome(decision=Decision.OUT_OF_ORDER, incident=None, state=state)

    previous = state.window
    if state.last_ms is not None and sample.timestamp_ms - state.last_ms > rules.gap_s * MS_PER_S:
        previous = ()  # a long gap: the old scores say nothing about now
    window = (*previous, sample)[-rules.window :]
    new = replace(state, last_ms=sample.timestamp_ms, window=window)

    if len(window) < rules.window:
        return Outcome(decision=Decision.RECORDED, incident=None, state=new)
    hits = tuple(item for item in window if item.score >= rules.threshold)
    if state.mode is not Mode.ARMED:
        if len(hits) <= rules.rearm_max_hits:
            return Outcome(
                decision=Decision.REARMED, incident=None, state=replace(new, mode=Mode.ARMED)
            )
        return Outcome(decision=Decision.RECORDED, incident=None, state=new)
    if len(hits) < rules.min_hits:
        return Outcome(decision=Decision.RECORDED, incident=None, state=new)
    last_fire = state.last_fire_ms
    if last_fire is not None and sample.timestamp_ms - last_fire < rules.cooldown_s * MS_PER_S:
        return Outcome(
            decision=Decision.SUPPRESSED, incident=None, state=replace(new, mode=Mode.SUPPRESSED)
        )
    incident = Incident(
        event_id=event_id(fired_ms=sample.timestamp_ms, stream=stream),
        evidence=hits,
        fired_ms=sample.timestamp_ms,
        rules=rules,
        stream=stream,
        window_size=len(window),
        window_start_ms=window[0].timestamp_ms,
    )
    fired = replace(new, last_fire_ms=sample.timestamp_ms, mode=Mode.ACTIVE)
    return Outcome(decision=Decision.FIRED, incident=incident, state=fired)
