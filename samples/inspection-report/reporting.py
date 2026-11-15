"""The inspection report, free of I/O: the prompt Gemma gets and the report the module sends.

Gemma explains the measured evidence only (scores, window, capture times, model provenance); the
rule in window_rule.py already decided that an incident exists, and a person reviews the report.
The report is one string value (JSON) bounded so that the whole telemetry message stays within
8 KiB, the SDK's limit for a received message (and the expected cloud limit)."""

from __future__ import annotations

import json
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from window_rule import Incident, Sample

REPORT_NAME = "inspection_report"
REPORT_KIND = "corrosion_inspection_report"
REVIEW_PENDING = "pending"

# The bound: a telemetry message is at most 8 KiB (MAX_MESSAGE_BYTES in the SDK). The report is
# the message's value, a JSON string inside JSON, so it is measured as encoded there; the rest
# of the message (variableId of at most 200 bytes, name, timestamp, keys) gets 1 KiB.
TELEMETRY_MAX_BYTES = 8 * 1024
ENVELOPE_HEADROOM_BYTES = 1024
REPORT_MAX_ENCODED_BYTES = TELEMETRY_MAX_BYTES - ENVELOPE_HEADROOM_BYTES
TRUNCATION_MARK = " [truncated]"
MAX_EXPLANATION_CHARS = 4000  # well above what MAX_TOKENS produces
NEWLINE = "\n"
UNICODE_CONTROL = "C"  # Unicode categories Cc, Cf, Cs, Co, Cn
SCORE_DECIMALS = 2
MS_PER_S = 1000
ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Twin fields of the report.
PROCEDURE_FIELD = "procedure"
VISION_MODEL_FIELD = "visionModel"
MAX_PROCEDURE_CHARS = 2000
MAX_VISION_MODEL_CHARS = 200
DEFAULT_PROCEDURE = (
    "ILLUSTRATIVE PROCEDURE - not approved site content; replace it with the site's own.\n"
    "1. Confirm the zone visually from a safe position; do not touch hot or pressurised parts.\n"
    "2. Compare with the last inspection photos of the same zone.\n"
    "3. Note the extent of the affected surface and whether the coating is blistered or flaking.\n"
    "4. If the coating is breached, open a maintenance request for surface preparation and "
    "recoating.\n"
    "5. If metal loss is suspected, request a wall-thickness measurement before any other action."
)
# The sample's classifier (samples/corrosion-classifier); set visionModel when another sends
# the scores.
DEFAULT_VISION_MODEL = (
    "google/siglip-base-patch16-224 revision 7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed, "
    "zero-shot (rust vs painted steel prompts), with no training for corrosion inspection"
)

# The chat request.
MAX_TOKENS = 400
TEMPERATURE = 0
SYSTEM_PROMPT = (
    "You write corrosion inspection reports for a maintenance technician. Use only the measured "
    "evidence and the procedure you are given. Do not invent measurements, causes or parts. "
    "You never see the images: do not describe the surface, the coating or what an image shows; "
    "the procedure says what a person should check, not what was found. "
    "The scores come from an automatic image model and can be wrong; say so when it matters. "
    "Do not give machine commands: a person reviews the report and decides. "
    "Answer in plain text with three short sections: Observation, Assessment, Recommended checks."
)
SYSTEM_ROLE = "system"
USER_ROLE = "user"


@dataclass(frozen=True)
class ReportSettings:
    defaulted: tuple[str, ...]
    procedure: str
    vision_model: str


@dataclass(frozen=True)
class Generation:
    """What the language model returned, or why it did not."""

    completion_tokens: int | None
    error: str | None  # an error type or status, never the prompt or the answer
    seconds: float
    text: str | None


@dataclass(frozen=True)
class Provenance:
    llm_model: str
    llm_runtime: str
    vision_model: str


def _text(*, limit: int, value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return None
    return value.strip()


def read_report_settings(twin: Mapping[str, Any]) -> ReportSettings:
    """`procedure` (at most 2000 characters) and `visionModel` (at most 200): a missing or
    invalid one falls back to its default."""
    defaulted = []
    procedure = _text(limit=MAX_PROCEDURE_CHARS, value=twin.get(PROCEDURE_FIELD))
    if procedure is None:
        defaulted.append(PROCEDURE_FIELD)
    vision_model = _text(limit=MAX_VISION_MODEL_CHARS, value=twin.get(VISION_MODEL_FIELD))
    if vision_model is None:
        defaulted.append(VISION_MODEL_FIELD)
    return ReportSettings(
        defaulted=tuple(defaulted),
        procedure=procedure or DEFAULT_PROCEDURE,
        vision_model=vision_model or DEFAULT_VISION_MODEL,
    )


def iso(timestamp_ms: int) -> str:
    return time.strftime(ISO_FORMAT, time.gmtime(timestamp_ms / MS_PER_S))


def user_prompt(*, incident: Incident, procedure: str, vision_model: str) -> str:
    """The measured evidence, as the model gets it."""
    rules = incident.rules
    evidence = NEWLINE.join(
        f"- score {sample.score:.{SCORE_DECIMALS}f} at {iso(sample.timestamp_ms)}"
        for sample in incident.evidence
    )
    return (
        f"Incident {incident.event_id}.\n"
        f"Vision model: {vision_model}.\n"
        f"The rule fired once, at {iso(incident.fired_ms)}: {len(incident.evidence)} of the last "
        f"{incident.window_size} corrosion scores, captured from {iso(incident.window_start_ms)}, "
        f"were at least {rules.threshold} (the rule needs {rules.min_hits}).\n"
        f"Only those scores are listed; the window's other scores were below the threshold, so "
        f"the listed scores are not necessarily consecutive:\n{evidence}\n\n"
        f"Maintenance procedure:\n{procedure.strip()}\n"
    )


def chat_messages(*, incident: Incident, procedure: str, vision_model: str) -> list[dict[str, str]]:
    prompt = user_prompt(incident=incident, procedure=procedure, vision_model=vision_model)
    return [
        {"content": SYSTEM_PROMPT, "role": SYSTEM_ROLE},
        {"content": prompt, "role": USER_ROLE},
    ]


def clean_explanation(text: str) -> str:
    """The model's text without control characters (newlines kept), at most 4000 characters."""
    kept = (
        char
        for char in text
        if char == NEWLINE or not unicodedata.category(char).startswith(UNICODE_CONTROL)
    )
    return "".join(kept).strip()[:MAX_EXPLANATION_CHARS]


def _evidence(samples: tuple[Sample, ...]) -> list[dict[str, Any]]:
    return [{"score": item.score, "timestamp": item.timestamp_ms} for item in samples]


def _report(
    *,
    evidence: tuple[Sample, ...],
    explanation: str | None,
    generation: Generation,
    incident: Incident,
    provenance: Provenance,
    truncated: bool,
) -> str:
    rules = incident.rules
    fields = {
        "eventId": incident.event_id,
        "evidence": _evidence(evidence),
        "explanation": explanation,
        "firedAt": incident.fired_ms,
        "generator": {
            "completionTokens": generation.completion_tokens,
            "error": generation.error,
            "model": provenance.llm_model,
            "runtime": provenance.llm_runtime,
            "seconds": generation.seconds,
        },
        "kind": REPORT_KIND,
        "review": REVIEW_PENDING,
        "rule": {
            "cooldownSeconds": rules.cooldown_s,
            "hits": len(incident.evidence),
            "minHits": rules.min_hits,
            "threshold": rules.threshold,
            "window": incident.window_size,
        },
        "stream": incident.stream,
        "truncated": truncated,
        "visionModel": provenance.vision_model,
        "windowStart": incident.window_start_ms,
    }
    # ASCII only (\u escapes), compact, keys sorted: the same report always has the same text.
    return json.dumps(fields, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def encoded_size(report: str) -> int:
    """The report's bytes once it is the value of a JSON telemetry message."""
    return len(json.dumps(report, ensure_ascii=True).encode())


def bounded_report(*, generation: Generation, incident: Incident, provenance: Provenance) -> str:
    """The report as JSON text, within REPORT_MAX_ENCODED_BYTES once encoded as a telemetry value.
    Too long, the explanation is cut (and marked); were that not enough, the oldest evidence goes.
    `truncated` says either happened."""
    explanation = None if generation.text is None else clean_explanation(generation.text)
    evidence = incident.evidence

    def build(*, cut: bool, items: tuple[Sample, ...], text: str | None) -> str:
        return _report(
            evidence=items,
            explanation=text,
            generation=generation,
            incident=incident,
            provenance=provenance,
            truncated=cut,
        )

    report = build(cut=False, items=evidence, text=explanation)
    if encoded_size(report) <= REPORT_MAX_ENCODED_BYTES:
        return report
    if explanation:
        # The longest prefix that fits, by bisection on its length.
        low, high = 0, len(explanation)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = build(
                cut=True, items=evidence, text=explanation[:middle].rstrip() + TRUNCATION_MARK
            )
            if encoded_size(candidate) <= REPORT_MAX_ENCODED_BYTES:
                low = middle
            else:
                high = middle - 1
        report = build(cut=True, items=evidence, text=explanation[:low].rstrip() + TRUNCATION_MARK)
        if encoded_size(report) <= REPORT_MAX_ENCODED_BYTES:
            return report
    kept = evidence
    while kept:
        kept = kept[1:]
        report = build(cut=True, items=kept, text=TRUNCATION_MARK.strip())
        if encoded_size(report) <= REPORT_MAX_ENCODED_BYTES:
            return report
    raise ValueError("report does not fit even without explanation and evidence")
