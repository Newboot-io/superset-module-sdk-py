"""The pure frame rules: what a module may send as a camera frame and which frames it receives."""

from __future__ import annotations

from typing import Any

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

import superset_module_sdk as sdk
from superset_module_sdk import (
    FRAME_CONTENT_TYPES,
    MAX_FRAME_BYTES,
    Frame,
    FrameError,
    ModuleConfig,
)
from superset_module_sdk.frames import (
    BROKER_MAX_PACKET_BYTES,
    FRAME_HEADROOM_BYTES,
    FRAME_TIMESTAMP_PROPERTY,
    frame_error,
    frame_properties,
    parse_frame,
)
from superset_module_sdk.messages import MAX_TIMESTAMP_MS, now_ms
from superset_module_sdk.topics import frames_topic, telemetry_topic

JPEG, PNG = FRAME_CONTENT_TYPES
FRAMES_PREFIX = "output/frames/"
TELEMETRY_PREFIX = "output/telemetry/"
TELEMETRY_SUFFIX = "/v"
# paho types no property names (ContentType, UserProperty): properties read back are typed Any.
BROKER_LIMIT = 2 * 1024 * 1024  # newboot-mq's 2 MiB default packet limit
NOW = 1_800_000_000_000
INTEGRAL_FLOAT = 1.7e12  # a float with an integral value counts, sent as an integer
INTEGRAL_FLOAT_MS = 1_700_000_000_000
FRAMES = "output/frames/tenant-a/node-a/camera"
DATA = b"\xff\xd8\xff\xe0 a frame \xff\xd9"
OTHER_PROPERTY = ("source", "camera-1")


def received(
    *, content_type: str | None = JPEG, user_properties: list[tuple[str, str]] | None = None
) -> Properties:
    """The properties of a received PUBLISH, as paho hands them over."""
    properties = Properties(PacketTypes.PUBLISH)  # type: ignore[no-untyped-call]
    if content_type is not None:
        properties.ContentType = content_type
    if user_properties:
        properties.UserProperty = user_properties
    return properties


def stamped(value: str) -> Properties:
    return received(user_properties=[(FRAME_TIMESTAMP_PROPERTY, value)])


def parse(
    *, payload: bytes = DATA, properties: Properties | None = None, retain: bool = False
) -> Frame | None:
    chosen = received() if properties is None else properties
    return parse_frame(payload=payload, properties=chosen, retain=retain, topic=FRAMES)


def test_frames_topic(raw_config: dict[str, Any]) -> None:
    """The telemetry topic's levels, under output/frames, without the trailing /v."""
    target = ModuleConfig.parse(raw_config).target
    frames = frames_topic(target)
    assert frames == "output/frames/tenant-a/node-a/my-module"
    levels = frames.removeprefix(FRAMES_PREFIX)
    assert telemetry_topic(target) == TELEMETRY_PREFIX + levels + TELEMETRY_SUFFIX


def test_the_limits() -> None:
    assert BROKER_MAX_PACKET_BYTES == BROKER_LIMIT
    assert MAX_FRAME_BYTES == BROKER_MAX_PACKET_BYTES - FRAME_HEADROOM_BYTES
    assert FRAME_CONTENT_TYPES == ("image/jpeg", "image/png")
    assert sdk.MAX_FRAME_BYTES == MAX_FRAME_BYTES


@pytest.mark.parametrize("content_type", FRAME_CONTENT_TYPES)
def test_frame_properties(content_type: str) -> None:
    properties: Any = frame_properties(content_type=content_type, data=DATA, timestamp=NOW)
    assert properties.packetType == PacketTypes.PUBLISH
    assert properties.ContentType == content_type
    assert properties.UserProperty == [(FRAME_TIMESTAMP_PROPERTY, str(NOW))]


def test_frame_properties_default_to_now() -> None:
    before = now_ms()
    properties: Any = frame_properties(content_type=JPEG, data=DATA)
    [(name, value)] = properties.UserProperty
    assert name == FRAME_TIMESTAMP_PROPERTY and before <= int(value) <= now_ms()


@pytest.mark.parametrize(
    ("given", "sent"),
    [(0, 0), (MAX_TIMESTAMP_MS, MAX_TIMESTAMP_MS), (INTEGRAL_FLOAT, INTEGRAL_FLOAT_MS)],
)
def test_frame_timestamps_follow_the_telemetry_rule(given: Any, sent: int) -> None:
    properties: Any = frame_properties(content_type=PNG, data=DATA, timestamp=given)
    assert properties.UserProperty == [(FRAME_TIMESTAMP_PROPERTY, str(sent))]


def test_the_largest_frame_is_accepted() -> None:
    largest = b"x" * MAX_FRAME_BYTES
    assert frame_error(content_type=JPEG, data=largest, timestamp=NOW) is None


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"data": b""}, "data"),
        ({"data": b"x" * (MAX_FRAME_BYTES + 1)}, "data"),
        ({"data": bytearray(DATA)}, "data"),
        ({"data": memoryview(DATA)}, "data"),
        ({"data": "text"}, "data"),
        ({"data": None}, "data"),
        ({"content_type": "image/gif"}, "content type"),
        ({"content_type": "IMAGE/JPEG"}, "content type"),
        ({"content_type": "image/jpeg; q=1"}, "content type"),
        ({"content_type": ""}, "content type"),
        ({"content_type": None}, "content type"),
        ({"timestamp": -1}, "timestamp"),
        ({"timestamp": MAX_TIMESTAMP_MS + 1}, "timestamp"),
        ({"timestamp": 1.5}, "timestamp"),
        ({"timestamp": float("inf")}, "timestamp"),
        ({"timestamp": float("nan")}, "timestamp"),
        ({"timestamp": True}, "timestamp"),
        ({"timestamp": str(NOW)}, "timestamp"),
    ],
)
def test_frame_properties_refuse(kwargs: dict[str, Any], field: str) -> None:
    frame: dict[str, Any] = {"content_type": JPEG, "data": DATA, "timestamp": NOW, **kwargs}
    assert frame_error(**frame) == field
    with pytest.raises(FrameError, match=f"frame {field} is not valid"):
        frame_properties(**frame)


def test_frame_error_is_an_sdk_error() -> None:
    assert issubclass(FrameError, sdk.SdkError)


@pytest.mark.parametrize("content_type", FRAME_CONTENT_TYPES)
def test_parse_frame_keeps_a_valid_frame(content_type: str) -> None:
    properties: Any = frame_properties(content_type=content_type, data=DATA, timestamp=NOW)
    frame = parse(properties=properties)
    assert frame == Frame(content_type=content_type, data=DATA, timestamp=NOW, topic=FRAMES)


def test_parse_frame_without_a_timestamp() -> None:
    frame = parse(properties=received(user_properties=[OTHER_PROPERTY]))
    assert frame is not None and frame.timestamp is None and frame.data == DATA


def test_parse_frame_ignores_other_user_properties() -> None:
    properties = received(user_properties=[OTHER_PROPERTY, (FRAME_TIMESTAMP_PROPERTY, str(NOW))])
    frame = parse(properties=properties)
    assert frame is not None and frame.timestamp == NOW


@pytest.mark.parametrize("value", ["0", str(MAX_TIMESTAMP_MS)])
def test_parse_frame_timestamp_bounds(value: str) -> None:
    frame = parse(properties=stamped(value))
    assert frame is not None and frame.timestamp == int(value)


def test_parse_frame_size_boundary() -> None:
    assert parse(payload=b"x" * MAX_FRAME_BYTES) is not None
    assert parse(payload=b"x" * (MAX_FRAME_BYTES + 1)) is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-1",
        "+5",
        "007",
        " 5",
        "5 ",
        "1.5",
        "1e12",
        "now",
        "١",  # a digit outside ASCII
        str(MAX_TIMESTAMP_MS + 1),
        "9" * 5000,
    ],
)
def test_parse_frame_drops_an_invalid_timestamp(value: str) -> None:
    assert parse(properties=stamped(value)) is None


def test_parse_frame_drops_a_repeated_timestamp() -> None:
    twice = [(FRAME_TIMESTAMP_PROPERTY, str(NOW))] * 2
    assert parse(properties=received(user_properties=twice)) is None


@pytest.mark.parametrize(
    "properties",
    [
        None,
        received(content_type=None),
        received(content_type="image/gif"),
        received(content_type="application/octet-stream"),
        received(content_type="Image/PNG"),
    ],
)
def test_parse_frame_drops_a_missing_or_other_content_type(properties: Properties | None) -> None:
    assert parse_frame(payload=DATA, properties=properties, retain=False, topic=FRAMES) is None


def test_parse_frame_drops_retained_and_empty_frames() -> None:
    assert parse(retain=True) is None
    assert parse(payload=b"") is None


def test_frame_variable_id_round_trips_and_validates() -> None:
    props = frame_properties(
        content_type=JPEG, data=DATA, timestamp=NOW, variable_id="var-cam-1"
    )
    parsed = parse_frame(payload=DATA, properties=props, retain=False, topic=FRAMES)
    assert parsed is not None and parsed.variable_id == "var-cam-1"
    with pytest.raises(FrameError):
        frame_properties(content_type=JPEG, data=DATA, timestamp=NOW, variable_id=" ")
    with pytest.raises(FrameError):
        frame_properties(content_type=JPEG, data=DATA, timestamp=NOW, variable_id="bad\nid")
    dup = [("variableId", "a"), ("variableId", "b")]
    assert parse(properties=received(user_properties=dup)) is None
