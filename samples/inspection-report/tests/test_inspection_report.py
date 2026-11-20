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
    module = Inspector(client=cast(ModuleClient, client), explainer=explainer)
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
