from __future__ import annotations

from typing import Any

import pytest
from window_rule import (
    COOLDOWN_FIELD,
    DEFAULT_COOLDOWN_S,
    DEFAULT_MIN_HITS,
    DEFAULT_REARM_MAX_HITS,
    DEFAULT_THRESHOLD,
    DEFAULT_WINDOW,
    GAP_FIELD,
    MAX_AGE_FIELD,
    MAX_SKEW_FIELD,
    MAX_WINDOW,
    MIN_HITS_FIELD,
    MS_PER_S,
    REARM_FIELD,
    SCORE_NAME,
    THRESHOLD_FIELD,
    WINDOW_FIELD,
    Decision,
    Incident,
    Mode,
    Rules,
    Sample,
    StreamState,
    event_id,
    observe,
    read_settings,
    score_sample,
)

T0_MS = 1_800_000_000_000
STEP_MS = MS_PER_S  # one score per second
HIGH = 0.95
LOW = 0.1
STREAM = "output/telemetry/tenant-a/node-a/classifier|variable-score"
OTHER_STREAM = "output/telemetry/tenant-a/node-b/classifier|variable-score"
RULES = Rules()
WINDOW = RULES.window
HITS = RULES.min_hits
COOLDOWN_STEPS = int(RULES.cooldown_s)
GAP_STEPS = int(RULES.gap_s)
LONG_GAP_STEPS = GAP_STEPS * 3
STALE_STEPS = int(RULES.max_age_s) + 1
FUTURE_STEPS = int(RULES.max_skew_s) + 1
TWO_INCIDENTS = 2
TWO_SCORES = 2
# A valid twin with every field away from its default.
TWIN_COOLDOWN_S = 30
TWIN_GAP_S = 10.5
TWIN_MIN_HITS = 3
TWIN_REARM_MAX_HITS = 0
TWIN_THRESHOLD = 0.9
TWIN_WINDOW = 6
# A small window set by a reload.
SMALL_RULES = Rules(min_hits=2, rearm_max_hits=1, window=3)


def at(step: int) -> int:
    return T0_MS + step * STEP_MS


def mode_of(run: Run) -> Mode:
    """The stream's mode, read through a call so each assert checks the live value."""
    return run.state.mode


class Run:
    """Feeds one stream's scores, one per second, and records each decision and incident."""

    def __init__(self, rules: Rules = RULES) -> None:
        self.incidents: list[Incident] = []
        self.rules = rules
        self.state = StreamState()

    def feed(self, *, now_step: int | None = None, score: float, step: int) -> Decision:
        outcome = observe(
            now_ms=at(step if now_step is None else now_step),
            rules=self.rules,
            sample=Sample(score=score, timestamp_ms=at(step)),
            state=self.state,
            stream=STREAM,
        )
        self.state = outcome.state
        if outcome.incident is not None:
            self.incidents.append(outcome.incident)
        return outcome.decision

    def feed_many(self, *, count: int, score: float, start: int) -> list[Decision]:
        return [self.feed(score=score, step=step) for step in range(start, start + count)]


def test_needs_a_full_window() -> None:
    run = Run()
    assert set(run.feed_many(count=WINDOW - 1, score=HIGH, start=0)) == {Decision.RECORDED}
    assert run.feed(score=HIGH, step=WINDOW - 1) == Decision.FIRED
    assert len(run.incidents) == 1


def test_min_hits_fire_one_fewer_does_not() -> None:
    run = Run()
    below = HITS - 1
    for step in range(WINDOW):
        run.feed(score=HIGH if step >= WINDOW - below else LOW, step=step)
    assert run.incidents == []
    # The threshold itself counts (>=).
    assert run.feed(score=DEFAULT_THRESHOLD, step=WINDOW) == Decision.FIRED
    incident = run.incidents[0]
    assert len(incident.evidence) == HITS
    assert incident.window_size == WINDOW
    assert incident.window_start_ms == at(1)
    assert incident.fired_ms == at(WINDOW)


def test_fires_once_then_rearms_after_a_clear_window() -> None:
    run = Run()
    run.feed_many(count=WINDOW * 3, score=HIGH, start=0)
    assert len(run.incidents) == 1
    assert mode_of(run) is Mode.ACTIVE
    decisions = run.feed_many(count=WINDOW, score=LOW, start=WINDOW * 3)
    assert Decision.REARMED in decisions
    assert mode_of(run) is Mode.ARMED
    start = WINDOW * 4 + COOLDOWN_STEPS  # past the cooldown
    run.feed_many(count=WINDOW, score=HIGH, start=start)
    assert len(run.incidents) == TWO_INCIDENTS


def test_rearm_needs_at_most_rearm_max_hits() -> None:
    run = Run()
    run.feed_many(count=WINDOW, score=HIGH, start=0)
    too_many = {WINDOW + 2, WINDOW + WINDOW // 2}  # two hits in the next full window
    assert len(too_many) == RULES.rearm_max_hits + 1
    for step in range(WINDOW, WINDOW * 2):
        run.feed(score=HIGH if step in too_many else LOW, step=step)
    assert mode_of(run) is Mode.ACTIVE


def test_crossing_in_the_cooldown_is_suppressed_until_a_clear_and_a_new_crossing() -> None:
    run = Run()
    run.feed_many(count=WINDOW, score=HIGH, start=0)  # fires at step 9
    run.feed_many(count=WINDOW, score=LOW, start=WINDOW)  # re-arms
    decisions = run.feed_many(count=WINDOW, score=HIGH, start=WINDOW * 2)
    assert Decision.SUPPRESSED in decisions  # still inside the 60 s cooldown
    assert mode_of(run) is Mode.SUPPRESSED
    # Still high after the cooldown ends: no fire without a clear first.
    run.feed_many(count=COOLDOWN_STEPS, score=HIGH, start=WINDOW * 3)
    assert len(run.incidents) == 1
    after = WINDOW * 3 + COOLDOWN_STEPS
    run.feed_many(count=WINDOW, score=LOW, start=after)
    run.feed_many(count=WINDOW, score=HIGH, start=after + WINDOW)
    assert len(run.incidents) == TWO_INCIDENTS


def test_stale_future_out_of_order_and_duplicates_leave_the_state_unchanged() -> None:
    run = Run()
    assert run.feed(now_step=STALE_STEPS, score=HIGH, step=0) == Decision.STALE
    assert run.feed(now_step=0, score=HIGH, step=FUTURE_STEPS) == Decision.FUTURE
    assert run.state == StreamState()
    assert run.feed(score=HIGH, step=WINDOW // 2) == Decision.RECORDED
    before = run.state
    assert run.feed(score=HIGH, step=WINDOW // 2 - 1) == Decision.OUT_OF_ORDER
    assert run.feed(score=HIGH, step=WINDOW // 2) == Decision.OUT_OF_ORDER  # same capture time
    assert run.state == before
    assert len(run.state.window) == 1


def test_a_long_gap_clears_the_window_but_keeps_the_incident_active() -> None:
    run = Run()
    run.feed_many(count=WINDOW, score=HIGH, start=0)
    after_gap = WINDOW + LONG_GAP_STEPS
    run.feed(score=HIGH, step=after_gap)
    assert len(run.state.window) == 1
    assert mode_of(run) is Mode.ACTIVE
    run.feed_many(count=WINDOW * 2, score=HIGH, start=after_gap + 1)
    assert len(run.incidents) == 1  # no re-arm from the gap alone


def test_a_gap_within_the_limit_keeps_the_window() -> None:
    run = Run()
    run.feed(score=HIGH, step=0)
    run.feed(score=HIGH, step=GAP_STEPS)
    assert len(run.state.window) == TWO_SCORES


def test_event_id_is_stable_and_per_stream() -> None:
    first, second = Run(), Run()
    first.feed_many(count=WINDOW, score=HIGH, start=0)
    second.feed_many(count=WINDOW, score=HIGH, start=0)
    assert first.incidents[0].event_id == second.incidents[0].event_id
    fired = first.incidents[0].fired_ms
    assert first.incidents[0].event_id == event_id(fired_ms=fired, stream=STREAM)
    assert event_id(fired_ms=fired, stream=OTHER_STREAM) != first.incidents[0].event_id


def test_a_smaller_window_from_a_reload_keeps_the_latest_scores() -> None:
    run = Run()
    run.feed_many(count=WINDOW - 1, score=HIGH, start=0)
    run.rules = SMALL_RULES
    assert run.feed(score=HIGH, step=WINDOW) == Decision.FIRED
    assert len(run.state.window) == SMALL_RULES.window


def test_defaults() -> None:
    settings = read_settings({})
    assert settings.rules == Rules()
    assert settings.rules.window == DEFAULT_WINDOW
    assert settings.rules.min_hits == DEFAULT_MIN_HITS
    assert settings.rules.rearm_max_hits == DEFAULT_REARM_MAX_HITS
    assert settings.rules.cooldown_s == DEFAULT_COOLDOWN_S
    assert WINDOW_FIELD in settings.defaulted


def test_twin_values_are_used() -> None:
    twin = {
        COOLDOWN_FIELD: TWIN_COOLDOWN_S,
        GAP_FIELD: TWIN_GAP_S,
        MIN_HITS_FIELD: TWIN_MIN_HITS,
        REARM_FIELD: TWIN_REARM_MAX_HITS,
        THRESHOLD_FIELD: TWIN_THRESHOLD,
        WINDOW_FIELD: TWIN_WINDOW,
    }
    settings = read_settings(twin)
    assert settings.defaulted == (MAX_AGE_FIELD, MAX_SKEW_FIELD)
    assert settings.rules == Rules(
        cooldown_s=TWIN_COOLDOWN_S,
        gap_s=TWIN_GAP_S,
        min_hits=TWIN_MIN_HITS,
        rearm_max_hits=TWIN_REARM_MAX_HITS,
        threshold=TWIN_THRESHOLD,
        window=TWIN_WINDOW,
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (WINDOW_FIELD, 0),
        (WINDOW_FIELD, MAX_WINDOW + 1),
        (WINDOW_FIELD, True),
        (WINDOW_FIELD, "10"),
        (THRESHOLD_FIELD, 0),
        (THRESHOLD_FIELD, 1.5),
        (THRESHOLD_FIELD, float("nan")),
        (COOLDOWN_FIELD, -1),
        (COOLDOWN_FIELD, None),
        (GAP_FIELD, float("inf")),
    ],
)
def test_an_invalid_field_falls_back_alone(field: str, value: Any) -> None:
    settings = read_settings({field: value})
    assert settings.rules == Rules()
    assert field in settings.defaulted


@pytest.mark.parametrize(
    "twin",
    [
        {MIN_HITS_FIELD: DEFAULT_WINDOW + 1},  # more hits than the window holds
        {REARM_FIELD: DEFAULT_MIN_HITS},  # re-arm at the firing count
        {MIN_HITS_FIELD: 0},
    ],
)
def test_inconsistent_counts_fall_back_together(twin: dict[str, Any]) -> None:
    settings = read_settings({**twin, WINDOW_FIELD: DEFAULT_WINDOW})
    assert settings.rules == Rules()
    assert {MIN_HITS_FIELD, REARM_FIELD, WINDOW_FIELD} <= set(settings.defaulted)


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        (SCORE_NAME, HIGH, HIGH),
        (SCORE_NAME, 1, 1.0),
        (SCORE_NAME, 0, 0.0),
        (SCORE_NAME, 1.01, None),
        (SCORE_NAME, -0.01, None),
        (SCORE_NAME, True, None),
        (SCORE_NAME, "0.9", None),
        (SCORE_NAME, float("nan"), None),
        ("temperature", HIGH, None),
        (None, HIGH, None),
    ],
)
def test_score_sample(name: str | None, value: object, expected: float | None) -> None:
    sample = score_sample(name=name, timestamp_ms=T0_MS, value=value)
    assert (None if sample is None else sample.score) == expected
