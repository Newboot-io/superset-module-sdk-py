"""The Classifier's wiring, with fakes in place of the SDK's connection and of the model."""

from __future__ import annotations

from typing import Any, cast

from corrosion_classifier import Classifier
from scoring import SCORE_NAME

from superset_module_sdk import Frame, ModuleClient

TOPIC = "output/frames/tenant-a/node-a/camera"
VARIABLE = "variable-score"
TWIN = {"variables": {VARIABLE: {"name": SCORE_NAME}}}
JPEG = b"\xff\xd8\xff-frame"
BAD = b"not an image"
CAPTURED_MS = 1_800_000_000_000
SCORE = 0.9348
NO_WAIT_S = 0.0


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any, Any]] = []

    def send_telemetry(self, variable_id: str, value: Any, timestamp: Any = None) -> bool:
        self.sent.append((variable_id, value, timestamp))
        return True


class FakeScorer:
    def __init__(self) -> None:
        self.scored: list[bytes] = []

    def score(self, image_bytes: bytes) -> float:
        if image_bytes == BAD:
            raise OSError("cannot identify image file")
        self.scored.append(image_bytes)
        return SCORE


def frame(*, data: bytes = JPEG, timestamp: int | None = CAPTURED_MS) -> Frame:
    return Frame(content_type="image/jpeg", data=data, timestamp=timestamp, topic=TOPIC)


def classifier() -> tuple[Classifier, FakeClient, FakeScorer]:
    client, scorer = FakeClient(), FakeScorer()
    module = Classifier(client=cast(ModuleClient, client), scorer=scorer)
    module.apply(TWIN)
    return module, client, scorer


def test_scores_a_frame_with_its_capture_time() -> None:
    module, client, _ = classifier()
    module.on_frame(frame())
    module.score_next(NO_WAIT_S)
    assert client.sent == [(VARIABLE, SCORE, CAPTURED_MS)]


def test_a_frame_without_capture_time_is_stamped_by_the_sdk() -> None:
    module, client, _ = classifier()
    module.on_frame(frame(timestamp=None))
    module.score_next(NO_WAIT_S)
    assert client.sent == [(VARIABLE, SCORE, None)]


def test_only_the_latest_frame_is_scored_when_busy() -> None:
    module, client, scorer = classifier()
    module.on_frame(frame(data=JPEG + b"1"))
    module.on_frame(frame(data=JPEG + b"2"))
    module.score_next(NO_WAIT_S)
    assert scorer.scored == [JPEG + b"2"]
    assert module.dropped == 1
    assert len(client.sent) == 1


def test_a_bad_image_is_counted_and_skipped() -> None:
    module, client, _ = classifier()
    module.on_frame(frame(data=BAD))
    module.score_next(NO_WAIT_S)
    assert client.sent == [] and module.failed == 1


def test_without_a_score_variable_frames_are_not_scored() -> None:
    module, client, scorer = classifier()
    module.apply({})
    module.on_frame(frame())
    module.score_next(NO_WAIT_S)
    assert scorer.scored == [] and client.sent == []


def test_dual_streams_route_one_to_one_with_round_robin_fairness() -> None:
    module, client, _ = classifier()
    module.apply(
        {
            "variables": {
                "var-score-1": {"name": "corrosion_score_1"},
                "var-score-2": {"name": "corrosion_score_2"},
            }
        }
    )
    f1 = Frame(
        content_type="image/jpeg", data=JPEG + b"1", timestamp=100, topic=TOPIC, variable_id="cam-1"
    )
    f2 = Frame(
        content_type="image/jpeg", data=JPEG + b"2", timestamp=200, topic=TOPIC, variable_id="cam-2"
    )
    module.on_frame(f1)
    module.on_frame(f2)
    module.score_next(NO_WAIT_S)
    module.score_next(NO_WAIT_S)
    assert client.sent == [("var-score-1", SCORE, 100), ("var-score-2", SCORE, 200)]
