"""Pure message rules: telemetry payloads, linked-module input, image frames, command envelopes."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ._json import dump_json, is_int, parse_json, valid_segment
from .config import Target
from .errors import FrameError, TelemetryError
from .topics import command_topic, reply_topic

DELIVERIES = ("broadcast", "unicast")
# The superset's frame contract: one frame per message, at most the broker's 2 MiB packet.
MAX_FRAME_BYTES = 2 * 1024 * 1024
FRAME_ID_PROPERTY = "frameId"
FRAME_TIMESTAMP_PROPERTY = "timestamp"
# 2^53 - 1, the largest timestamp, has 16 digits: longer text is refused before int() reads it.
MAX_TIMESTAMP_DIGITS = 16
# A plain type/subtype media type, such as image/jpeg: no parameters, at most 127 characters.
_CONTENT_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*")
MAX_CONTENT_TYPE_LENGTH = 127
MAX_CLOCK_SKEW_MS = 1000
MAX_MESSAGE_BYTES = 8192
MAX_TTL_MS = 30_000
RELOAD = "reload"
INVALID_PAYLOAD = "invalid_payload"
RELOAD_FAILED = "reload_failed"
# The answers of a command a module registers with on_command when it has no result to give.
COMMAND_FAILED = "command_failed"
BUSY = "busy"
RESULT_TOO_LARGE = "result_too_large"


def now_ms() -> int:
    return int(time.time() * 1000)


MAX_TIMESTAMP_MS = 2**53 - 1


def is_scalar(value: object) -> bool:
    """A number finite as an IEEE-754 double, a string or a boolean."""
    if isinstance(value, bool | str):
        return True
    if isinstance(value, int):
        try:
            return math.isfinite(float(value))
        except OverflowError:  # beyond the double range
            return False
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def timestamp_ms(value: object) -> int | None:
    """An integer from 0 to 2^53-1, or None. A float with an integral value counts."""
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if is_int(value) and isinstance(value, int) and 0 <= value <= MAX_TIMESTAMP_MS:
        return value
    return None


MAX_RESULT_DEPTH = 64


def portable(value: object, depth: int = 0) -> Any:
    """A plain copy of a command result that every party parses back the same: None, booleans,
    numbers finite as doubles, strings that are UTF-8, and lists and objects (string keys) of
    these, nested at most MAX_RESULT_DEPTH deep. Tuples become lists. Raises ValueError otherwise;
    a subclass's own methods are never called."""
    if depth > MAX_RESULT_DEPTH:
        raise ValueError("result is nested too deep")
    if value is None:
        return None
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int | float):
        number = int.__int__(value) if isinstance(value, int) else float.__float__(value)
        if not is_scalar(number):
            raise ValueError("result number is not finite as a double")
        return number
    if isinstance(value, str):
        text = str.__str__(value)
        text.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
        return text
    if isinstance(value, list):
        return [portable(item, depth + 1) for item in list.__iter__(value)]
    if isinstance(value, tuple):
        return [portable(item, depth + 1) for item in tuple.__iter__(value)]
    if isinstance(value, dict):
        copy = {}
        for key, item in dict.items(value):
            if not isinstance(key, str):
                raise ValueError("result object key is not a string")
            copy[portable(key, depth + 1)] = portable(item, depth + 1)
        return copy
    raise ValueError("result is not a JSON value")


def valid_value(value: object) -> bool:
    """A scalar, or an array of scalars (no objects, no nested arrays, no NaN or infinity)."""
    return is_scalar(value) or (isinstance(value, list) and all(map(is_scalar, value)))


def telemetry_error(message: dict[str, Any]) -> str | None:
    """The first field of a telemetry message that breaks the payload rules, or None. The same
    rules apply when sending and when receiving."""
    if not valid_segment(message.get("variableId")):
        return "variableId"
    if "value" not in message or not valid_value(message["value"]):
        return "value"
    # Optional fields may be absent; present, they must be valid (null is not).
    if "timestamp" in message and timestamp_ms(message["timestamp"]) is None:
        return "timestamp"
    if "name" in message and not isinstance(message["name"], str):
        return "name"
    return None


def telemetry_payload(
    variable_id: str, value: Any, name: str | None = None, timestamp: int | float | None = None
) -> str:
    """One telemetry message: variableId, value, timestamp (epoch ms, now when not given) and
    name (left out when not given). Raises TelemetryError naming the field that is invalid."""
    message: dict[str, Any] = {
        "timestamp": now_ms() if timestamp is None else timestamp,
        "value": value,
        "variableId": variable_id,
    }
    if name is not None:
        message["name"] = name
    field = telemetry_error(message)
    if field is not None:
        raise TelemetryError(f"telemetry {field} is not valid")
    message["timestamp"] = timestamp_ms(message["timestamp"])  # 1.7e12 is sent as 1700000000000
    return dump_json(message)


@dataclass(frozen=True)
class Telemetry:
    """A message from a module the superset links to this one."""

    topic: str
    variable_id: str
    value: Any
    name: str | None
    timestamp: int | None


def parse_telemetry(topic: str, payload: bytes, retain: bool) -> Telemetry | None:
    """A linked module's message, or None: retained messages, those over 8 KiB, non-JSON, and
    messages that break the payload rules are dropped."""
    if retain or len(payload) > MAX_MESSAGE_BYTES:
        return None
    try:
        message = parse_json(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or telemetry_error(message) is not None:
        return None
    return Telemetry(
        topic=topic,
        variable_id=message["variableId"],
        value=message["value"],
        name=message.get("name"),
        timestamp=timestamp_ms(message.get("timestamp")),
    )


def valid_content_type(value: object) -> bool:
    """A plain type/subtype media type, such as image/jpeg."""
    return (
        isinstance(value, str)
        and len(value) <= MAX_CONTENT_TYPE_LENGTH
        and _CONTENT_TYPE.fullmatch(value) is not None
    )


def frame_properties(
    content_type: object, frame_id: str | None, timestamp: int | float | None
) -> list[tuple[str, str]]:
    """The user properties of a frame to send, after checking its content type: frameId when
    given, and timestamp (epoch ms, now when not given). Raises FrameError naming the field that
    is invalid."""
    if not valid_content_type(content_type):
        raise FrameError("frame content type is not a type/subtype media type")
    properties: list[tuple[str, str]] = []
    if frame_id is not None:
        if not valid_segment(frame_id):
            raise FrameError("frame id is not valid")
        properties.append((FRAME_ID_PROPERTY, frame_id))
    stamp = timestamp_ms(now_ms() if timestamp is None else timestamp)
    if stamp is None:
        raise FrameError("frame timestamp is not valid")
    properties.append((FRAME_TIMESTAMP_PROPERTY, str(stamp)))
    return properties


@dataclass(frozen=True)
class Frame:
    """An image frame from a module the superset forwards to this one (configuration.frameInputs).
    `data` holds the image bytes as sent (left out of repr, so logging a frame never dumps it);
    `module_id` names the module that sent it."""

    topic: str
    module_id: str
    data: bytes = field(repr=False)
    content_type: str | None
    frame_id: str | None
    timestamp: int | None


def _frame_timestamp(text: str) -> int | None:
    # Decimal ASCII digits only: no sign, space or exponent, and few enough for int() to stay cheap.
    if not (text.isascii() and text.isdigit() and len(text) <= MAX_TIMESTAMP_DIGITS):
        return None
    return timestamp_ms(int(text))


def parse_frame(
    topic: str,
    payload: bytes,
    retain: bool,
    content_type: object,
    user_properties: list[tuple[str, str]],
) -> Frame | None:
    """A forwarded frame, or None: retained, empty and oversized frames are dropped, as are
    frames whose content type, frameId or timestamp is invalid or given twice. Other user
    properties are ignored."""
    if retain or not 0 < len(payload) <= MAX_FRAME_BYTES:
        return None
    if content_type is not None and not valid_content_type(content_type):
        return None
    values: dict[str, list[str]] = {}
    for name, value in user_properties:
        values.setdefault(name, []).append(value)
    frame_ids = values.get(FRAME_ID_PROPERTY, [])
    stamps = values.get(FRAME_TIMESTAMP_PROPERTY, [])
    if len(frame_ids) > 1 or len(stamps) > 1:
        return None
    frame_id = frame_ids[0] if frame_ids else None
    if frame_id is not None and not valid_segment(frame_id):
        return None
    stamp = _frame_timestamp(stamps[0]) if stamps else None
    if stamps and stamp is None:
        return None
    return Frame(
        topic=topic,
        module_id=topic.rsplit("/", 1)[-1],
        data=bytes(payload),
        content_type=content_type if isinstance(content_type, str) else None,
        frame_id=frame_id,
        timestamp=stamp,
    )


@dataclass(frozen=True)
class Command:
    """A command addressed to this module and on time: its `name`, `correlation_id`,
    `expires_at_ms` (epoch milliseconds: no reply is sent after it) and `payload` (any JSON value,
    None when absent or null; left out of repr, so logging a command never dumps it)."""

    name: str
    correlation_id: str
    expires_at_ms: int
    payload: Any = field(repr=False)
    reply_topic: str


def on_time(issued: object, expires: object, now: int | None = None) -> bool:
    """Issued now (1 s of clock skew allowed), valid at most 30 s, not yet expired."""
    current = now_ms() if now is None else now
    return (
        is_int(issued)
        and is_int(expires)
        and isinstance(issued, int)
        and isinstance(expires, int)
        and issued <= current + MAX_CLOCK_SKEW_MS
        and expires > current
        and expires > issued
        and expires - issued <= MAX_TTL_MS
    )


def parse_command(
    topic: str, payload: bytes, retain: bool, target: Target, now: int | None = None
) -> Command | None:
    """A command addressed to this module and on time, or None (it gets no answer). Unknown keys
    are ignored, which stays compatible with a longer envelope; the target must match exactly."""
    if retain or len(payload) > MAX_MESSAGE_BYTES:
        return None
    try:
        message = parse_json(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict):
        return None
    name, correlation_id = message.get("command"), message.get("correlationId")
    delivery = message.get("delivery")
    replies = reply_topic(target)
    addressed = (
        valid_segment(correlation_id)
        and valid_segment(name)
        and delivery in DELIVERIES
        and topic == f"{command_topic(target)}/{delivery}/{name}"
        and message.get("replyTopic") == f"{replies}/{correlation_id}"
        and message.get("target") == target.scope()
    )
    issued, expires = message.get("issuedAtUnixMs"), message.get("expiresAtUnixMs")
    if not addressed or not on_time(issued, expires, now) or not isinstance(expires, int):
        return None
    assert isinstance(name, str) and isinstance(correlation_id, str)
    return Command(
        name=name,
        correlation_id=correlation_id,
        expires_at_ms=expires,
        payload=message.get("payload"),
        reply_topic=f"{replies}/{correlation_id}",
    )


def reply_payload(command: Command, target: Target, answer: dict[str, Any]) -> str:
    """The reply holds exactly correlationId, target and a result or a short error code."""
    return dump_json({"correlationId": command.correlation_id, "target": target.scope(), **answer})
