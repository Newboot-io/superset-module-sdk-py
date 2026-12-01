"""The Inspector's wiring, with fakes in place of the SDK's connection and of the model."""

from __future__ import annotations

import json
import time
from typing import Any, cast

from inspection_report import BUSY, MAX_PENDING_INCIDENTS, Inspector
from reporting import REPORT_NAME, Generation
from window_rule import DEFAULT_WINDOW, MS_PER_S, SCORE_NAME, WINDOW_FIELD

from superset_module_sdk import ModuleClient, Telemetry

INPUT = "output/telemetry/tenant-a/node-a/classifier"
OTHER_INPUT = "output/telemetry/tenant-a/node-b/classifier"
SCORE_VARIABLE = "variable-score"
REPORT_VARIABLE = "variable-report"
TWIN = {"variables": {REPORT_VARIABLE: {"name": REPORT_NAME}}}
HIGH = 0.95
EXPLANATION = "Observation: rust."
NO_WAIT_S = 0.0
SMALL_WINDOW = 3
OTHER_NAME = "temperature"


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def send_telemetry(self, variable_id: str, value: Any) -> bool:
        self.sent.append((variable_id, value))
        return True


class FakeExplainer:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []

    def complete(
        self, *, max_tokens: int, messages: list[dict[str, str]], temperature: float
    ) -> Generation:
        self.calls.append(messages)
        return Generation(completion_tokens=1, error=None, seconds=0.0, text=EXPLANATION)


def score(*, name: str = SCORE_NAME, step: int, topic: str = INPUT, value: Any = HIGH) -> Telemetry:
    start = int(time.time() * MS_PER_S) - DEFAULT_WINDOW * MS_PER_S
    return Telemetry(
        name=name,
        timestamp=start + step * MS_PER_S,
        topic=topic,
        value=value,
        variable_id=SCORE_VARIABLE,
    )


def inspector() -> tuple[Inspector, FakeClient, FakeExplainer]:
    client, explainer = FakeClient(), FakeExplainer()
    module = Inspector(
        client=cast(ModuleClient, client), explainer=explainer, emit_live_status=False
    )
    module.apply(TWIN)
    return module, client, explainer


def test_a_fired_rule_sends_one_report_with_the_explanation() -> None:
    module, client, explainer = inspector()
    for step in range(DEFAULT_WINDOW):
        module.on_telemetry(score(step=step))
    module.report_next(NO_WAIT_S)
    module.report_next(NO_WAIT_S)  # nothing more waits
    assert len(explainer.calls) == 1
    assert len(client.sent) == 1
    variable, value = client.sent[0]
    assert variable == REPORT_VARIABLE
    assert json.loads(value)["explanation"] == EXPLANATION


def test_other_names_and_values_are_not_scores() -> None:
    module, client, _ = inspector()
    for step in range(DEFAULT_WINDOW):
        module.on_telemetry(score(name=OTHER_NAME, step=step))
        module.on_telemetry(score(step=step, value="0.9"))
    module.report_next(NO_WAIT_S)
    assert client.sent == []


def test_streams_are_separate() -> None:
    module, _, explainer = inspector()
    for step in range(DEFAULT_WINDOW - 1):
        module.on_telemetry(score(step=step))
        module.on_telemetry(score(step=step, topic=OTHER_INPUT))
    module.report_next(NO_WAIT_S)
    assert explainer.calls == []  # neither stream has a full window


def test_without_a_report_variable_the_model_is_not_called() -> None:
    module, client, explainer = inspector()
    module.apply({WINDOW_FIELD: SMALL_WINDOW})
    for step in range(SMALL_WINDOW):
        module.on_telemetry(score(step=step))
    module.report_next(NO_WAIT_S)
    assert explainer.calls == [] and client.sent == []


def test_a_full_queue_reports_without_waiting_for_the_model() -> None:
    module, client, _ = inspector()
    for index in range(MAX_PENDING_INCIDENTS + 1):
        topic = f"{INPUT}-{index}"
        for step in range(DEFAULT_WINDOW):
            module.on_telemetry(score(step=step, topic=topic))
    assert len(client.sent) == 1
    assert json.loads(client.sent[0][1])["generator"]["error"] == BUSY


def test_dual_score_streams_route_one_to_one_to_paired_report_variables() -> None:
    module, client, _ = inspector()
    module.apply(
        {
            "variables": {
                "var-rep-1": {"name": "inspection_report_1"},
                "var-rep-2": {"name": "inspection_report_2"},
            }
        }
    )
    now_ms = int(time.time() * MS_PER_S) - DEFAULT_WINDOW * 1000
    for step in range(DEFAULT_WINDOW):
        module.on_telemetry(
            Telemetry(
                name="corrosion_score_2",
                timestamp=now_ms + step * 500,
                topic=INPUT,
                value=0.95,
                variable_id="var-score-2",
            )
        )
        module.on_telemetry(
            Telemetry(
                name="corrosion_score_1",
                timestamp=now_ms + step * 500,
                topic=INPUT,
                value=0.95,
                variable_id="var-score-1",
            )
        )
    module.report_next(NO_WAIT_S)
    module.report_next(NO_WAIT_S)
    sent_vars = [variable_id for variable_id, _ in client.sent]
    assert sent_vars == ["var-rep-2", "var-rep-1"]


def test_live_status_combines_defect_score_and_gemma_report() -> None:
    client, explainer = FakeClient(), FakeExplainer()
    module = Inspector(
        client=cast(ModuleClient, client), explainer=explainer, emit_live_status=True
    )
    module.apply(TWIN)
    for step in range(DEFAULT_WINDOW):
        module.on_telemetry(score(name="defect_score", step=step, value=HIGH))
    # Every score tick emits a live status update on the single report variable.
    assert len(client.sent) == DEFAULT_WINDOW
    live = json.loads(client.sent[-1][1])
    assert live["score"] == HIGH
    assert live["scorePct"] == 95.0
    assert live["alertActive"] is True
    assert "explanation" not in live

    # Once Gemma-4 completes, the next payload combines score + explanation.
    module.report_next(NO_WAIT_S)
    combined = json.loads(client.sent[-1][1])
    assert combined["score"] == HIGH
    assert combined["explanation"] == EXPLANATION

    # Subsequent score ticks preserve the latest Gemma-4 report alongside the new live score.
    module.on_telemetry(score(name="defect_score", step=DEFAULT_WINDOW, value=0.12))
    after = json.loads(client.sent[-1][1])
    assert after["score"] == 0.12
    assert after["scorePct"] == 12.0
    assert after["explanation"] == EXPLANATION


def test_split_variables_route_live_score_and_event_only_report() -> None:
    client, explainer = FakeClient(), FakeExplainer()
    module = Inspector(
        client=cast(ModuleClient, client), explainer=explainer, emit_live_status=True
    )
    live_var = "variable-live-score"
    module.apply(
        {
            "variables": {
                REPORT_VARIABLE: {"name": REPORT_NAME},
                live_var: {"name": "live_score"},
            }
        }
    )
    topic = "/output/telemetry/tenant-a/node-a/cluster-1-s-seg1"
    for step in range(DEFAULT_WINDOW):
        module.on_telemetry(score(name="defect_score", step=step, topic=topic, value=HIGH))

    # All continuous ticks go exclusively to live_score (never to inspection_report).
    assert len(client.sent) == DEFAULT_WINDOW
    assert all(var_id == live_var for var_id, _ in client.sent)
    live = json.loads(client.sent[-1][1])
    assert live["score"] == HIGH
    assert live["scorePct"] == 95.0
    assert live["alertActive"] is True
    assert "explanation" not in live

    # Firing Gemma-4 sends exactly one clean event-only report to inspection_report.
    module.report_next(NO_WAIT_S)
    report_sends = [(v, json.loads(p)) for v, p in client.sent if v == REPORT_VARIABLE]
    assert len(report_sends) == 1
    rep = report_sends[0][1]
    assert rep["explanation"] == EXPLANATION
    assert "score" not in rep
    assert rep["evidenceBlobPrefix"].startswith("cluster-1/cluster-1-s-seg1/")
    assert isinstance(rep["evidenceTimestampMs"], int)

    # Subsequent ticks still go only to live_score without touching inspection_report.
    module.on_telemetry(score(name="defect_score", step=DEFAULT_WINDOW, topic=topic, value=0.10))
    assert len([1 for v, _ in client.sent if v == REPORT_VARIABLE]) == 1
    assert client.sent[-1][0] == live_var
    assert "explanation" not in json.loads(client.sent[-1][1])
