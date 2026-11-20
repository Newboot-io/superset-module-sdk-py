"""The CameraSim's wiring and the frame loading, with a fake client in place of the SDK's."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, cast

import pytest
from camera_sim import MANIFEST_FILE, CameraSim, FramesError, load_frames
from playlist import CLEAN, CONTENT_TYPE, CORRODED, DEFAULT_FPS, FPS_FIELD, JPEG_MAGIC, MAX_FPS

from superset_module_sdk import FrameError, ModuleClient

CLEAN_DATA = JPEG_MAGIC + b"clean"
CORRODED_DATA = JPEG_MAGIC + b"corroded"
REVISION = "a" * 40


def entry(*, data: bytes, path: str) -> dict[str, Any]:
    return {"bytes": len(data), "path": path, "sha256": hashlib.sha256(data).hexdigest()}


RAW: dict[str, Any] = {
    "dataset": {"id": "owner/dataset", "license": "CC-BY-4.0", "revision": REVISION},
    "frames": {
        CLEAN: [entry(data=CLEAN_DATA, path="a/c.jpg")],
        CORRODED: [entry(data=CORRODED_DATA, path="a/r.jpg")],
    },
    "scenario": [{"frames": 1, "label": CLEAN}, {"frames": 1, "label": CORRODED}],
}


class FakeClient:
    def __init__(self, *, refuse: bool = False) -> None:
        self.refuse = refuse
        self.sent: list[tuple[str, bytes]] = []
        self.sent_streams: list[tuple[str | None, bytes]] = []

    def send_frame(
        self,
        *,
        content_type: str,
        data: bytes,
        timestamp: Any = None,
        variable_id: str | None = None,
    ) -> bool:
        if self.refuse:
            raise FrameError("frame data is not valid")
        self.sent.append((content_type, data))
        self.sent_streams.append((variable_id, data))
        return True


def bake(*, directory: str, frames: dict[bytes, bytes] | None = None) -> None:
    with open(os.path.join(directory, MANIFEST_FILE), "w", encoding="utf-8") as file:
        json.dump(RAW, file)
    for data in (CLEAN_DATA, CORRODED_DATA):
        name = hashlib.sha256(data).hexdigest() + ".jpg"
        with open(os.path.join(directory, name), "wb") as file:
            file.write((frames or {}).get(data, data))


def test_load_frames_checks_every_frame(tmp_path: Any) -> None:
    bake(directory=str(tmp_path))
    manifest, frames = load_frames(str(tmp_path))
    assert set(frames.values()) == {CLEAN_DATA, CORRODED_DATA}
    assert manifest.cycle == len(RAW["scenario"])


def test_load_frames_refuses_an_altered_frame(tmp_path: Any) -> None:
    bake(directory=str(tmp_path), frames={CLEAN_DATA: CLEAN_DATA[:-1] + b"X"})
    with pytest.raises(FramesError):
        load_frames(str(tmp_path))


def test_load_frames_refuses_a_missing_manifest(tmp_path: Any) -> None:
    with pytest.raises(FramesError):
        load_frames(str(tmp_path))


def camera(*, client: FakeClient, tmp_path: Any) -> CameraSim:
    bake(directory=str(tmp_path))
    manifest, frames = load_frames(str(tmp_path))
    return CameraSim(client=cast(ModuleClient, client), frames=frames, manifest=manifest)


def test_sends_the_scenario_in_order(tmp_path: Any) -> None:
    client = FakeClient()
    sim = camera(client=client, tmp_path=tmp_path)
    for _ in range(len(RAW["scenario"]) * 2):
        sim.send_next()
    assert client.sent == [(CONTENT_TYPE, CLEAN_DATA), (CONTENT_TYPE, CORRODED_DATA)] * 2


def test_a_refused_frame_is_logged_and_skipped(tmp_path: Any) -> None:
    client = FakeClient(refuse=True)
    sim = camera(client=client, tmp_path=tmp_path)
    sim.send_next()
    assert sim.sent == 0


def test_twin_sets_the_rate(tmp_path: Any) -> None:
    sim = camera(client=FakeClient(), tmp_path=tmp_path)
    assert sim.interval_s() == 1 / DEFAULT_FPS
    sim.apply({FPS_FIELD: MAX_FPS})
    assert sim.interval_s() == 1 / MAX_FPS
    sim.apply({FPS_FIELD: "fast"})
    assert sim.interval_s() == 1 / DEFAULT_FPS


def test_dual_camera_variables_emit_staggered_tagged_streams(tmp_path: Any) -> None:
    client = FakeClient()
    sim = camera(client=client, tmp_path=tmp_path)
    sim.apply(
        {
            FPS_FIELD: DEFAULT_FPS,
            "variables": {
                "var-cam-1": {"modelId": "dtmi:com:newboot:var_image_frame;1", "name": "camera_1"},
                "var-cam-2": {"modelId": "dtmi:com:newboot:var_image_frame;1", "name": "camera_2"},
            },
        }
    )
    sim.send_next()
    # 2-frame cycle: stream 1 starts at offset 0 (CLEAN), stream 2 at offset 1 (CORRODED).
    assert client.sent_streams == [("var-cam-1", CLEAN_DATA), ("var-cam-2", CORRODED_DATA)]


def test_set_stream_enables_and_disables_by_name_id_or_all(tmp_path: Any) -> None:
    client = FakeClient()
    sim = camera(client=client, tmp_path=tmp_path)
    twin = {
        FPS_FIELD: DEFAULT_FPS,
        "variables": {
            "var-cam-1": {"modelId": "dtmi:com:newboot:var_image_frame;1", "name": "camera_1"},
            "var-cam-2": {"modelId": "dtmi:com:newboot:var_image_frame;1", "name": "camera_2"},
        },
    }
    sim.apply(twin)

    result = sim.set_stream({"stream": "camera_2", "enabled": False})
    assert result == {
        "streams": [
            {"variableId": "var-cam-1", "name": "camera_1", "enabled": True},
            {"variableId": "var-cam-2", "name": "camera_2", "enabled": False},
        ]
    }
    sim.send_next()
    assert client.sent_streams == [("var-cam-1", CLEAN_DATA)]

    # Reload preserves disabled state on existing streams.
    sim.apply(twin)
    client.sent_streams.clear()
    sim.send_next()
    assert client.sent_streams == [("var-cam-1", CORRODED_DATA)]

    # Disable all streams when stream is omitted.
    sim.set_stream({"enabled": False})
    client.sent_streams.clear()
    sim.send_next()
    assert client.sent_streams == []

    # Re-enable by variableId.
    result = sim.set_stream({"stream": "var-cam-2", "enabled": True})
    assert result["streams"][1]["enabled"] is True
    sim.send_next()
    assert client.sent_streams == [("var-cam-2", CORRODED_DATA)]

    # Invalid inputs raise ValueError.
    with pytest.raises(ValueError, match="boolean"):
        sim.set_stream({"stream": "camera_1", "enabled": "yes"})
    with pytest.raises(ValueError, match="unknown stream"):
        sim.set_stream({"stream": "camera_99", "enabled": False})


def test_twin_enabled_property_controls_streams(tmp_path: Any) -> None:
    client = FakeClient()
    sim = camera(client=client, tmp_path=tmp_path)
    sim.apply(
        {
            FPS_FIELD: DEFAULT_FPS,
            "variables": {
                "var-cam-1": {
                    "modelId": "dtmi:com:newboot:var_image_frame;1",
                    "name": "camera_1",
                    "enabled": True,
                },
                "var-cam-2": {
                    "modelId": "dtmi:com:newboot:var_image_frame;1",
                    "name": "camera_2",
                    "enabled": False,
                },
            },
        }
    )
    sim.send_next()
    assert client.sent_streams == [("var-cam-1", CLEAN_DATA)]
