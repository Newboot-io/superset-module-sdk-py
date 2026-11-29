"""The Classifier's wiring, with fakes in place of the SDK's connection and of the model."""

from __future__ import annotations

from typing import Any, cast

from corrosion_classifier import Classifier
from scoring import (
    DEFAULT_EVIDENCE_REARM,
    DEFAULT_EVIDENCE_THRESHOLD,
    SCORE_NAME,
    EvidenceConfig,
    EvidenceGate,
    evidence_config,
    evidence_file_name,
)

from superset_module_sdk import Frame, ModuleClient
from superset_module_sdk._json import valid_segment

TOPIC = "output/frames/tenant-a/node-a/camera"
VARIABLE = "variable-score"
TWIN = {"variables": {VARIABLE: {"name": SCORE_NAME}}}
JPEG = b"\xff\xd8\xff-frame"
BAD = b"not an image"
CAPTURED_MS = 1_800_000_000_000
SCORE = 0.9348
NO_WAIT_S = 0.0


class FakeClient:
    def __init__(self, *, fail_file: bool = False, file_results: list[bool] | None = None) -> None:
        self.sent: list[tuple[str, Any, Any]] = []
        self.files: list[tuple[str, bytes, str]] = []
        self.fail_file = fail_file
        self._file_results = list(file_results) if file_results is not None else []

    def send_telemetry(self, variable_id: str, value: Any, timestamp: Any = None) -> bool:
        self.sent.append((variable_id, value, timestamp))
        return True

    def send_file(
        self,
        *,
        name: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> bool:
        if self.fail_file:
            raise RuntimeError("broker rejected file")
        if self._file_results:
            ok = self._file_results.pop(0)
            if not ok:
                return False
        self.files.append((name, data, content_type))
        return True


class FakeScorer:
    def __init__(self, scores: list[float] | None = None) -> None:
        self.scored: list[bytes] = []
        self._scores = list(scores) if scores is not None else []

    def score(self, image_bytes: bytes) -> float:
        if image_bytes == BAD:
            raise OSError("cannot identify image file")
        self.scored.append(image_bytes)
        if self._scores:
            return self._scores.pop(0)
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


def test_evidence_disabled_by_default() -> None:
    module, client, _ = classifier()
    module.on_frame(frame())
    module.score_next(NO_WAIT_S)
    assert client.files == []
    assert module.evidence_sent == 0


def test_evidence_emits_once_per_incident_with_hysteresis() -> None:
    client = FakeClient()
    scorer = FakeScorer([0.92, 0.95, 0.50, 0.20, 0.88])
    module = Classifier(client=cast(ModuleClient, client), scorer=scorer)
    module.apply(
        {
            "variables": {VARIABLE: {"name": SCORE_NAME}},
            "evidenceEnabled": True,
            "evidenceThreshold": 0.85,
            "evidenceRearmThreshold": 0.30,
        }
    )
    for idx in range(5):
        module.on_frame(frame(data=JPEG + bytes([idx]), timestamp=CAPTURED_MS + idx))
        module.score_next(NO_WAIT_S)

    assert len(client.sent) == 5
    # Emits on frame 0 (0.92 >= 0.85), suppresses 1 (0.95) & 2 (0.50), rearms on 3 (0.20 < 0.30),
    # then emits again on frame 4 (0.88 >= 0.85).
    assert [name for name, _, _ in client.files] == [
        f"evidence-{SCORE_NAME}-{CAPTURED_MS}-1.jpg",
        f"evidence-{SCORE_NAME}-{CAPTURED_MS + 4}-2.jpg",
    ]
    assert [data for _, data, _ in client.files] == [JPEG + b"\x00", JPEG + b"\x04"]
    assert module.evidence_sent == 2


def test_evidence_retries_after_transient_send_file_failure_or_refusal() -> None:
    # First send_file returns False (transient disconnect), second succeeds, third is suppressed.
    client = FakeClient(file_results=[False, True])
    scorer = FakeScorer([0.95, 0.94, 0.93])
    module = Classifier(client=cast(ModuleClient, client), scorer=scorer)
    module.apply({"variables": {VARIABLE: {"name": SCORE_NAME}}, "evidenceEnabled": True})
    for idx in range(3):
        module.on_frame(frame(data=JPEG + bytes([idx]), timestamp=CAPTURED_MS + idx))
        module.score_next(NO_WAIT_S)
    assert len(client.sent) == 3
    assert [name for name, _, _ in client.files] == [
        f"evidence-{SCORE_NAME}-{CAPTURED_MS + 1}-1.jpg"
    ]
    assert module.evidence_sent == 1

    # Exception also leaves the gate untripped so telemetry continues and next frame retries.
    client_err = FakeClient(fail_file=True)
    scorer_err = FakeScorer([0.95, 0.96])
    module_err = Classifier(client=cast(ModuleClient, client_err), scorer=scorer_err)
    module_err.apply({"variables": {VARIABLE: {"name": SCORE_NAME}}, "evidenceEnabled": True})
    module_err.on_frame(frame(data=JPEG + b"a", timestamp=CAPTURED_MS))
    module_err.score_next(NO_WAIT_S)
    client_err.fail_file = False
    module_err.on_frame(frame(data=JPEG + b"b", timestamp=CAPTURED_MS + 1))
    module_err.score_next(NO_WAIT_S)
    assert len(client_err.sent) == 2
    assert len(client_err.files) == 1
    assert module_err.evidence_sent == 1


def test_evidence_config_and_file_name_sanitization() -> None:
    assert evidence_config({}) == EvidenceConfig(
        enabled=False,
        threshold=DEFAULT_EVIDENCE_THRESHOLD,
        rearm_threshold=DEFAULT_EVIDENCE_REARM,
    )
    cfg = evidence_config(
        {"evidenceEnabled": True, "evidenceThreshold": 0.40, "evidenceRearmThreshold": 0.90}
    )
    assert cfg == EvidenceConfig(enabled=True, threshold=0.40, rearm_threshold=0.40)
    bad = evidence_config(
        {
            "evidenceEnabled": 1,
            "evidenceThreshold": True,
            "evidenceRearmThreshold": float("nan"),
        }
    )
    assert bad == EvidenceConfig(
        enabled=False,
        threshold=DEFAULT_EVIDENCE_THRESHOLD,
        rearm_threshold=DEFAULT_EVIDENCE_REARM,
    )
    huge = evidence_config({"evidenceEnabled": True, "evidenceThreshold": 10**400})
    assert huge.threshold == DEFAULT_EVIDENCE_THRESHOLD

    # Long variable name stays <= 200 bytes and passes SDK valid_segment()
    long_name = evidence_file_name("corrosion_score_" + "x" * 300, 12345, "image/jpeg; q=90", seq=7)
    assert valid_segment(long_name)
    assert long_name.endswith("-12345-7.jpg")
    assert evidence_file_name("../bad/name", 12345, "image/png") == "evidence-bad-name-12345.png"
    assert evidence_file_name("...", -5, "image/webp").startswith(f"evidence-{SCORE_NAME}-")
    assert evidence_file_name("...", -5, "image/webp").endswith(".webp")
    assert evidence_file_name("a", 123, "image/jpeg; comment=png").endswith(".jpg")

    # Boundary & zero-rearm checks
    gate = EvidenceGate(EvidenceConfig(enabled=True, threshold=0.8, rearm_threshold=0.0))
    assert gate.should_emit("stream-a", 0.8) is True
    gate.mark_emitted("stream-a")
    assert gate.should_emit("stream-a", 0.8) is False
    assert gate.should_emit("stream-b", 0.9) is True
    # Score 0.0 rearms even when rearm_threshold == 0.0
    assert gate.should_emit("stream-a", 0.0) is False
    assert gate.should_emit("stream-a", 0.8) is True
    # Retaining only stream-b prunes stream-a
    gate.mark_emitted("stream-a")
    gate.retain({"stream-b"})
    assert gate.should_emit("stream-a", 0.9) is True
