from __future__ import annotations

import copy
import hashlib
import json
import os
from typing import Any

import pytest
from playlist import (
    CLEAN,
    CORRODED,
    DEFAULT_FPS,
    FPS_FIELD,
    JPEG_MAGIC,
    MAX_FPS,
    MAX_FRAME_BYTES,
    MIN_FPS,
    REFUSED_NOT_JPEG,
    REFUSED_SHA256,
    REFUSED_SIZE,
    FrameFile,
    ManifestError,
    Playlist,
    Settings,
    frame_error,
    next_due,
    parse_manifest,
    read_settings,
)

REVISION = "f" * 40
CLEAN_RUN = 3
CORRODED_RUN = 2
INTERVAL_S = 0.5
NOW_S = 100.0
BAKED_MANIFEST = os.path.join(os.path.dirname(__file__), os.pardir, "frames.json")
# The rule downstream (samples/inspection-report): a full window of 10 scores, 5 hits fire,
# 60 s cooldown.
RULE_WINDOW = 10
RULE_MIN_HITS = 5
RULE_COOLDOWN_S = 60


def jpeg(tag: str) -> bytes:
    return JPEG_MAGIC + tag.encode()


def entry(*, data: bytes, path: str) -> dict[str, Any]:
    return {"bytes": len(data), "path": path, "sha256": hashlib.sha256(data).hexdigest()}


CLEAN_FRAMES = [jpeg("c0"), jpeg("c1")]
CORRODED_FRAMES = [jpeg("r0"), jpeg("r1"), jpeg("r2")]
RAW: dict[str, Any] = {
    "dataset": {"id": "owner/dataset", "license": "CC-BY-4.0", "revision": REVISION},
    "frames": {
        CLEAN: [
            entry(data=data, path=f"test/images/c{i}.jpg") for i, data in enumerate(CLEAN_FRAMES)
        ],
        CORRODED: [
            entry(data=data, path=f"train/images/r{i}.jpg")
            for i, data in enumerate(CORRODED_FRAMES)
        ],
    },
    "scenario": [
        {"frames": CLEAN_RUN, "label": CLEAN},
        {"frames": CORRODED_RUN, "label": CORRODED},
    ],
}


def broken(*, path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    target = raw
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return raw


@pytest.mark.parametrize("fps", [MIN_FPS, MAX_FPS])
def test_valid_fps(fps: int) -> None:
    assert read_settings({FPS_FIELD: fps}) == Settings(defaulted=(), fps=fps)


@pytest.mark.parametrize("fps", [None, MIN_FPS - 1, MAX_FPS + 1, 2.5, "2", True])
def test_invalid_fps_falls_back(fps: Any) -> None:
    assert read_settings({FPS_FIELD: fps}) == Settings(defaulted=(FPS_FIELD,), fps=DEFAULT_FPS)


def test_manifest_is_parsed() -> None:
    manifest = parse_manifest(RAW)
    assert manifest.dataset.revision == REVISION
    assert len(manifest.frames[CLEAN]) == len(CLEAN_FRAMES)
    assert manifest.cycle == CLEAN_RUN + CORRODED_RUN
    first = manifest.frames[CLEAN][0]
    assert first.local_name == first.sha256 + ".jpg"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("dataset", "revision"), "main"),
        (("dataset", "id"), ""),
        (("frames", CLEAN), []),
        (("frames", CORRODED), "x"),
        (("frames", CLEAN, 0, "path"), "../etc/passwd.jpg"),
        (("frames", CLEAN, 0, "path"), "/abs/frame.jpg"),
        (("frames", CLEAN, 0, "path"), "frame.png"),
        (("frames", CLEAN, 0, "sha256"), "ABC"),
        (("frames", CLEAN, 0, "bytes"), MAX_FRAME_BYTES + 1),
        (("frames", CLEAN, 0, "bytes"), 0),
        (("scenario",), []),
        (("scenario", 0, "label"), "rusty"),
        (("scenario", 0, "frames"), 0),
        (("scenario", 0, "frames"), True),
    ],
)
def test_invalid_manifest_is_refused(path: tuple[Any, ...], value: Any) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(broken(path=path, value=value))


def test_playlist_walks_the_scenario_and_each_pool_round_robin() -> None:
    playlist = Playlist(parse_manifest(RAW))
    cycle = CLEAN_RUN + CORRODED_RUN
    shots = [playlist.next() for _ in range(cycle * 2)]
    labels = [shot.label for shot in shots]
    assert labels == ([CLEAN] * CLEAN_RUN + [CORRODED] * CORRODED_RUN) * 2
    clean_paths = [shot.file.path for shot in shots if shot.label == CLEAN]
    assert clean_paths[: len(CLEAN_FRAMES)] == [f"test/images/c{i}.jpg" for i in range(2)]
    assert clean_paths[len(CLEAN_FRAMES)] == clean_paths[0]  # wraps


def test_frame_checks() -> None:
    data = CLEAN_FRAMES[0]
    expected = parse_manifest(RAW).frames[CLEAN][0]
    assert frame_error(data=data, expected=expected) is None
    assert frame_error(data=data + b"x", expected=expected) == REFUSED_SIZE
    other = FrameFile(path=expected.path, sha256=expected.sha256, size=len(data))
    assert frame_error(data=b"x" * len(data), expected=other) == REFUSED_NOT_JPEG
    tampered = data[:-1] + b"z"
    assert frame_error(data=tampered, expected=expected) == REFUSED_SHA256


def test_next_due_keeps_the_rate_and_does_not_burst() -> None:
    assert next_due(interval_s=INTERVAL_S, now_s=NOW_S, previous_due_s=NOW_S) == NOW_S + INTERVAL_S
    late = NOW_S - INTERVAL_S * 3
    assert next_due(interval_s=INTERVAL_S, now_s=NOW_S, previous_due_s=late) == NOW_S


def test_baked_scenario_fires_rearms_and_ignores_the_flicker() -> None:
    """The scenario in frames.json, against the downstream rule's defaults: every corroded
    stretch is either long enough to fire (>= 5 hits in a window) or a flicker that cannot, and
    every clean stretch is a full window, so the rule re-arms."""
    with open(BAKED_MANIFEST, encoding="utf-8") as file:
        manifest = parse_manifest(json.load(file))
    corroded = [s.frames for s in manifest.scenario if s.label == CORRODED]
    clean = [s.frames for s in manifest.scenario if s.label == CLEAN]
    assert max(corroded) >= RULE_MIN_HITS  # fires
    assert min(corroded) < RULE_MIN_HITS  # a flicker that does not
    assert min(clean) >= RULE_WINDOW  # re-arms
    # At the default rate, one pass of the scenario lasts longer than the cooldown, so each
    # pass fires again.
    assert manifest.cycle / DEFAULT_FPS > RULE_COOLDOWN_S
