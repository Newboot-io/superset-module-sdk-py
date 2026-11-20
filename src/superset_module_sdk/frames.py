"""Pure frame rules: camera frames between two modules of the cluster, over a `frame` route.

A frame is one JPEG or PNG image, sent as the raw MQTT payload (QoS 0, never retained) with two
MQTT 5 properties: its content type and its capture time. Frames never leave the cluster."""

from __future__ import annotations

import re
from dataclasses import dataclass

from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from .errors import FrameError
from .messages import MAX_TIMESTAMP_MS, now_ms, timestamp_ms

FRAME_CONTENT_TYPES = ("image/jpeg", "image/png")
# The broker's packet limit (newboot-mq's default): a whole PUBLISH packet, frame included.
BROKER_MAX_PACKET_BYTES = 2 * 1024 * 1024
# What the rest of a frame's PUBLISH packet takes, with a wide margin: a fixed header of at most
# 5 bytes, the topic (2 length bytes and output/frames/ with three levels of at most 200 bytes:
# 618 bytes) and the properties (content type and capture time: under 64 bytes).
FRAME_HEADROOM_BYTES = 4 * 1024
MAX_FRAME_BYTES = BROKER_MAX_PACKET_BYTES - FRAME_HEADROOM_BYTES
# The MQTT 5 user property that holds the capture time: epoch milliseconds, in decimal.
FRAME_TIMESTAMP_PROPERTY = "timestamp"
# Optional MQTT 5 user property identifying which linked frame variable produced this frame
# (enables multi-stream camera modules with 1-to-1 downstream paths, #1513).
FRAME_VARIABLE_ID_PROPERTY = "variableId"
MAX_FRAME_VARIABLE_ID_BYTES = 256
# A capture time on the wire: decimal digits, no sign, no leading zero, at most as many digits as
# the largest timestamp (so a huge string is never converted).
_TIMESTAMP_DIGITS = re.compile(rf"0|[1-9][0-9]{{0,{len(str(MAX_TIMESTAMP_MS)) - 1}}}")


@dataclass(frozen=True)
class Frame:
    """A camera frame from a module whose `frame` route reaches this one."""

    content_type: str
    data: bytes
    timestamp: int | None
    topic: str
    variable_id: str | None = None


def _valid_variable_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if not value or value != value.strip():
        return False
    if len(value.encode("utf-8")) > MAX_FRAME_VARIABLE_ID_BYTES:
        return False
    return not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def frame_error(
    *, content_type: object, data: object, timestamp: object, variable_id: object = None
) -> str | None:
    """The first field of an outgoing frame that breaks the frame rules, or None: data is
    non-empty bytes of at most MAX_FRAME_BYTES, the content type one of FRAME_CONTENT_TYPES, the
    timestamp epoch milliseconds as for telemetry, and variable_id when given a bounded non-empty
    string without control characters."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_FRAME_BYTES:
        return "data"
    if content_type not in FRAME_CONTENT_TYPES:
        return "content type"
    if timestamp_ms(timestamp) is None:
        return "timestamp"
    if variable_id is not None and not _valid_variable_id(variable_id):
        return "variable id"
    return None


def frame_properties(
    *,
    content_type: object,
    data: object,
    timestamp: int | float | None = None,
    variable_id: str | None = None,
) -> Properties:
    """The MQTT 5 PUBLISH properties of one valid frame: its content type, its capture time
    (epoch ms, now when not given), and optionally its source variableId as user properties.
    Raises FrameError naming the field that is invalid."""
    stamp = now_ms() if timestamp is None else timestamp
    field = frame_error(
        content_type=content_type, data=data, timestamp=stamp, variable_id=variable_id
    )
    if field is not None:
        raise FrameError(f"frame {field} is not valid")
    properties = Properties(PacketTypes.PUBLISH)  # type: ignore[no-untyped-call]
    properties.ContentType = content_type
    user_properties = [(FRAME_TIMESTAMP_PROPERTY, str(timestamp_ms(stamp)))]
    if variable_id is not None:
        user_properties.append((FRAME_VARIABLE_ID_PROPERTY, variable_id))
    properties.UserProperty = user_properties
    return properties


def _received_timestamp(values: list[object]) -> tuple[bool, int | None]:
    """(valid, capture time) from the timestamp user properties of a received frame: none is
    valid and gives no time; more than one, or one that is not a timestamp, is invalid."""
    if not values:
        return True, None
    if len(values) != 1:
        return False, None
    value = values[0]
    if not isinstance(value, str) or _TIMESTAMP_DIGITS.fullmatch(value) is None:
        return False, None
    stamp = timestamp_ms(int(value))
    return stamp is not None, stamp


def _received_variable_id(values: list[object]) -> tuple[bool, str | None]:
    """(valid, variable_id) from the variableId user properties of a received frame."""
    if not values:
        return True, None
    if len(values) != 1:
        return False, None
    value = values[0]
    if not _valid_variable_id(value):
        return False, None
    assert isinstance(value, str)
    return True, value


def parse_frame(
    *, payload: bytes, properties: Properties | None, retain: bool, topic: str
) -> Frame | None:
    """A linked module's frame, or None: retained, empty and oversized frames, frames without an
    allowed content type, and frames whose timestamp or variableId user property is invalid are
    dropped."""
    if retain or not 0 < len(payload) <= MAX_FRAME_BYTES:
        return None
    content_type = getattr(properties, "ContentType", None)
    if content_type not in FRAME_CONTENT_TYPES:
        return None
    user_properties = getattr(properties, "UserProperty", None) or []
    stamps = [value for name, value in user_properties if name == FRAME_TIMESTAMP_PROPERTY]
    valid, stamp = _received_timestamp(stamps)
    if not valid:
        return None
    var_ids = [value for name, value in user_properties if name == FRAME_VARIABLE_ID_PROPERTY]
    valid_var, variable_id = _received_variable_id(var_ids)
    if not valid_var:
        return None
    assert isinstance(content_type, str)
    return Frame(
        content_type=content_type,
        data=payload,
        timestamp=stamp,
        topic=topic,
        variable_id=variable_id,
    )
