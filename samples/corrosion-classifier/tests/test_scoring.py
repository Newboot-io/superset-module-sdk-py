from __future__ import annotations

import math
import threading
from typing import Any

import pytest
from scoring import (
    CLEAN_LABEL,
    CORRODED_LABEL,
    MAX_SCORE,
    MIN_SCORE,
    PROMPTS,
    SCORE_DECIMALS,
    SCORE_NAME,
    LatestSlot,
    corrosion_score,
    score_variable,
)

SCALE = 117.33  # SigLIP base's exp(logit_scale), as the baked model.json holds it
SIMILARITY = 0.1
MARGIN = 0.02
HUGE_MARGIN = 10.0
HALF = 0.5
NO_WAIT_S = 0.0
SHORT_WAIT_S = 0.01
THREE = 3


def sigmoid(value: float) -> float:
    return 1 / (1 + math.exp(-value))


def test_equal_similarities_score_one_half() -> None:
    score = corrosion_score(
        clean_similarity=SIMILARITY, corroded_similarity=SIMILARITY, scale=SCALE
    )
    assert score == HALF


@pytest.mark.parametrize("sign", [1, -1])
def test_score_is_the_softmax_of_the_two_labels(sign: int) -> None:
    corroded = SIMILARITY + sign * MARGIN
    expected = math.exp(SCALE * corroded) / (
        math.exp(SCALE * corroded) + math.exp(SCALE * SIMILARITY)
    )
    score = corrosion_score(clean_similarity=SIMILARITY, corroded_similarity=corroded, scale=SCALE)
    assert score == round(expected, SCORE_DECIMALS)
    assert score == round(sigmoid(SCALE * sign * MARGIN), SCORE_DECIMALS)
    assert (score > HALF) == (sign > 0)


@pytest.mark.parametrize(
    ("margin", "expected"), [(HUGE_MARGIN, MAX_SCORE), (-HUGE_MARGIN, MIN_SCORE)]
)
def test_extremes_neither_overflow_nor_leave_the_range(margin: float, expected: float) -> None:
    score = corrosion_score(clean_similarity=0.0, corroded_similarity=margin, scale=SCALE)
    assert score == expected


def test_non_finite_similarities_are_refused() -> None:
    with pytest.raises(ValueError):
        corrosion_score(clean_similarity=math.nan, corroded_similarity=SIMILARITY, scale=SCALE)


def test_prompts_cover_both_labels() -> None:
    assert set(PROMPTS) == {CLEAN_LABEL, CORRODED_LABEL}
    assert all(PROMPTS[label] for label in PROMPTS)


def test_score_variable_is_picked_by_name() -> None:
    twin = {
        "variables": {
            "variable-b": {"name": SCORE_NAME},
            "variable-a": {"name": SCORE_NAME},
            "variable-c": {"name": "temperature"},
            "variable-d": "not an object",
        }
    }
    assert score_variable(twin) == "variable-a"


@pytest.mark.parametrize("twin", [{}, {"variables": []}, {"variables": {"v": {"name": "x"}}}])
def test_no_score_variable(twin: dict[str, Any]) -> None:
    assert score_variable(twin) is None


def test_slot_keeps_the_latest_item_and_counts_the_replaced_ones() -> None:
    slot: LatestSlot[int] = LatestSlot()
    assert slot.take(NO_WAIT_S) is None
    for item in range(THREE):
        slot.put(item)
    taken = slot.take(NO_WAIT_S)
    assert taken is not None
    assert (taken.item, taken.dropped) == (THREE - 1, THREE - 1)
    assert slot.take(NO_WAIT_S) is None


def test_slot_wakes_a_waiting_taker() -> None:
    slot: LatestSlot[int] = LatestSlot()
    timer = threading.Timer(SHORT_WAIT_S, slot.put, args=(1,))
    timer.start()
    taken = slot.take(timeout_s=1.0)
    timer.join()
    assert taken is not None and taken.item == 1 and taken.dropped == 0
