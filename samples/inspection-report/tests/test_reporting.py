from __future__ import annotations

import json
from typing import Any

import pytest
from reporting import (
    DEFAULT_PROCEDURE,
    DEFAULT_VISION_MODEL,
    MAX_EXPLANATION_CHARS,
    MAX_PROCEDURE_CHARS,
    PROCEDURE_FIELD,
    REPORT_KIND,
    REPORT_MAX_ENCODED_BYTES,
    REPORT_NAME,
    REVIEW_PENDING,
    SYSTEM_PROMPT,
    TELEMETRY_MAX_BYTES,
    TRUNCATION_MARK,
    VISION_MODEL_FIELD,
    Generation,
    Provenance,
    bounded_report,
    chat_messages,
    clean_explanation,
    encoded_size,
    iso,
    read_report_settings,
    user_prompt,
)
from window_rule import MAX_WINDOW, MS_PER_S, Incident, Rules, Sample, event_id

from superset_module_sdk.messages import MAX_MESSAGE_BYTES, telemetry_payload

T0_MS = 1_800_000_000_000
STREAM = "output/telemetry/tenant-a/node-a/classifier|variable-score"
HIGH = 0.9312
HITS = 5
WINDOW = 10
EXPLANATION = "Observation: five of ten scores were high.\nAssessment: likely rust."
PROVENANCE = Provenance(llm_model="gemma", llm_runtime="llama.cpp", vision_model="siglip")
GENERATION = Generation(completion_tokens=42, error=None, seconds=1.5, text=EXPLANATION)
FAILED = Generation(completion_tokens=None, error="TimeoutError", seconds=120.0, text=None)
# The longest ids the SDK allows: 200 bytes each.
LONGEST_ID = "v" * 200
NON_ASCII = "é€😀"
QUOTES = '"\\'
LONG_TEXT_CHARS = MAX_EXPLANATION_CHARS * 2
ISO_T0 = "2027-01-15T08:00:00Z"
PROCEDURE = "Check the bolts."
TRAINED_MODEL = "trained model r7"


def incident(*, hits: int = HITS, stream: str = STREAM) -> Incident:
    evidence = tuple(
        Sample(score=HIGH, timestamp_ms=T0_MS + index * MS_PER_S) for index in range(hits)
    )
    fired = evidence[-1].timestamp_ms
    return Incident(
        event_id=event_id(fired_ms=fired, stream=stream),
        evidence=evidence,
        fired_ms=fired,
        rules=Rules(),
        stream=stream,
        window_size=WINDOW,
        window_start_ms=T0_MS,
    )


def report(*, generation: Generation, hits: int = HITS, stream: str = STREAM) -> dict[str, Any]:
    text = bounded_report(
        generation=generation, incident=incident(hits=hits, stream=stream), provenance=PROVENANCE
    )
    assert encoded_size(text) <= REPORT_MAX_ENCODED_BYTES
    parsed: dict[str, Any] = json.loads(text)
    return parsed


def test_iso() -> None:
    assert iso(T0_MS) == ISO_T0


def test_prompt_holds_the_measured_evidence_only() -> None:
    prompt = user_prompt(
        incident=incident(), procedure=PROCEDURE, vision_model=PROVENANCE.vision_model
    )
    assert incident().event_id in prompt
    assert PROVENANCE.vision_model in prompt
    assert f"{HITS} of the last {WINDOW} corrosion scores" in prompt
    assert prompt.count("- score 0.93 at ") == HITS
    assert ISO_T0 in prompt
    assert PROCEDURE in prompt


def test_chat_messages() -> None:
    messages = chat_messages(
        incident=incident(), procedure=PROCEDURE, vision_model=PROVENANCE.vision_model
    )
    assert [message["role"] for message in messages] == ["system", "user"]
    assert messages[0]["content"] == SYSTEM_PROMPT
    assert "Do not give machine commands" in SYSTEM_PROMPT


def test_report_fields() -> None:
    parsed = report(generation=GENERATION)
    assert list(parsed) == sorted(parsed)  # keys sorted
    assert parsed["eventId"] == incident().event_id
    assert parsed["kind"] == REPORT_KIND
    assert parsed["review"] == REVIEW_PENDING
    assert parsed["explanation"] == EXPLANATION
    assert parsed["truncated"] is False
    assert parsed["rule"]["hits"] == HITS
    assert parsed["rule"]["window"] == WINDOW
    assert len(parsed["evidence"]) == HITS
    assert parsed["evidence"][0] == {"score": HIGH, "timestamp": T0_MS}
    assert parsed["generator"]["completionTokens"] == GENERATION.completion_tokens
    assert parsed["generator"]["error"] is None
    assert parsed["visionModel"] == PROVENANCE.vision_model


def test_a_failed_model_still_reports_the_incident() -> None:
    parsed = report(generation=FAILED)
    assert parsed["explanation"] is None
    assert parsed["generator"]["error"] == FAILED.error
    assert len(parsed["evidence"]) == HITS


def test_report_is_ascii_and_deterministic() -> None:
    generation = Generation(completion_tokens=1, error=None, seconds=1.0, text=NON_ASCII)
    first = bounded_report(generation=generation, incident=incident(), provenance=PROVENANCE)
    second = bounded_report(generation=generation, incident=incident(), provenance=PROVENANCE)
    assert first == second
    assert first.isascii()
    assert json.loads(first)["explanation"] == NON_ASCII


@pytest.mark.parametrize("unit", ["a", NON_ASCII, QUOTES, "\n"])
def test_a_long_explanation_is_cut_to_fit(unit: str) -> None:
    text = (unit * LONG_TEXT_CHARS)[:LONG_TEXT_CHARS]
    parsed = report(generation=Generation(completion_tokens=1, error=None, seconds=1.0, text=text))
    explanation = parsed["explanation"]
    if parsed["truncated"]:
        assert explanation.endswith(TRUNCATION_MARK)
    assert len(parsed["evidence"]) == HITS  # the evidence is kept


def test_the_whole_telemetry_message_stays_within_8_kib() -> None:
    worst = QUOTES * LONG_TEXT_CHARS  # each character doubles twice once encoded
    generation = Generation(completion_tokens=1, error=None, seconds=1.0, text=worst)
    value = bounded_report(
        generation=generation, incident=incident(hits=MAX_WINDOW), provenance=PROVENANCE
    )
    message = telemetry_payload(LONGEST_ID, value, REPORT_NAME, T0_MS)
    assert len(message.encode()) <= MAX_MESSAGE_BYTES == TELEMETRY_MAX_BYTES


def test_evidence_goes_when_the_explanation_is_not_enough() -> None:
    huge_stream = "s" * REPORT_MAX_ENCODED_BYTES  # not a real stream: forces the second step
    with pytest.raises(ValueError):
        bounded_report(
            generation=GENERATION, incident=incident(stream=huge_stream), provenance=PROVENANCE
        )
    big_stream = "s" * (REPORT_MAX_ENCODED_BYTES // 2 + REPORT_MAX_ENCODED_BYTES // 4)
    parsed = report(generation=GENERATION, hits=MAX_WINDOW, stream=big_stream)
    assert parsed["truncated"] is True
    assert len(parsed["evidence"]) < MAX_WINDOW


def test_clean_explanation_drops_control_characters_and_caps_length() -> None:
    assert clean_explanation(" a\x00b\x1bc\nd​ ") == "abc\nd"
    assert len(clean_explanation("x" * LONG_TEXT_CHARS)) == MAX_EXPLANATION_CHARS


def test_report_settings_defaults_and_values() -> None:
    defaults = read_report_settings({})
    assert defaults.procedure == DEFAULT_PROCEDURE
    assert defaults.vision_model == DEFAULT_VISION_MODEL
    assert defaults.defaulted == (PROCEDURE_FIELD, VISION_MODEL_FIELD)
    twin = {PROCEDURE_FIELD: f" {PROCEDURE} ", VISION_MODEL_FIELD: TRAINED_MODEL}
    settings = read_report_settings(twin)
    assert (settings.procedure, settings.vision_model) == (PROCEDURE, TRAINED_MODEL)
    assert settings.defaulted == ()


@pytest.mark.parametrize("value", ["", "   ", "x" * (MAX_PROCEDURE_CHARS + 1), 7, None])
def test_invalid_procedure_falls_back(value: object) -> None:
    assert read_report_settings({PROCEDURE_FIELD: value}).procedure == DEFAULT_PROCEDURE
