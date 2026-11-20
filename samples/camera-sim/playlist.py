"""The camera simulator's own logic, free of I/O: the frames manifest, the scenario that orders
them, the frame checks and the frame rate.

frames.json pins the public frames (dataset revision, path, sha256 and size of each) and the
scenario: stretches of clean and corroded frames, looped, so that the downstream incident rule
fires, re-arms, and ignores a short flicker."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

CONTENT_TYPE = "image/jpeg"
JPEG_MAGIC = b"\xff\xd8\xff"
# The frame contract (Newboot-io/newboot-on-premise#1257): at most 512 KB per frame and 1 to 5
# frames per second per camera.
MAX_FRAME_BYTES = 512 * 1024
MIN_FPS = 1
MAX_FPS = 5
DEFAULT_FPS = 2
FPS_FIELD = "fps"
VARIABLES_KEY = "variables"
NAME_KEY = "name"
MODEL_ID_KEY = "modelId"
IMAGE_FRAME_MODEL = "dtmi:com:newboot:var_image_frame;1"
MAX_CAMERA_STREAMS = 32

CLEAN = "clean"
CORRODED = "corroded"
LABELS = (CLEAN, CORRODED)

# frames.json keys.
DATASET_KEY = "dataset"
FRAMES_KEY = "frames"
SCENARIO_KEY = "scenario"
ID_KEY = "id"
REVISION_KEY = "revision"
LICENSE_KEY = "license"
PATH_KEY = "path"
SHA256_KEY = "sha256"
BYTES_KEY = "bytes"
COUNT_KEY = "frames"
LABEL_KEY = "label"

FRAME_SUFFIX = ".jpg"
_SHA256 = re.compile(r"[0-9a-f]{64}")
# A dataset path: relative, plain segments, a .jpg file.
_DATASET_PATH = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*\.jpg")
_GIT_REVISION = re.compile(r"[0-9a-f]{40}")
_PARENT = ".."
# Why frame_error refuses a frame.
REFUSED_NOT_JPEG = "not a JPEG"
REFUSED_SHA256 = "sha256"
REFUSED_SIZE = "size"


class ManifestError(ValueError):
    """frames.json breaks a rule; the message names the field."""


@dataclass(frozen=True)
class FrameFile:
    path: str
    sha256: str
    size: int

    @property
    def local_name(self) -> str:
        """The file's name in the image: its sha256, so two paths never collide."""
        return self.sha256 + FRAME_SUFFIX


@dataclass(frozen=True)
class Segment:
    frames: int
    label: str


@dataclass(frozen=True)
class Dataset:
    id: str
    license: str
    revision: str


@dataclass(frozen=True)
class Manifest:
    dataset: Dataset
    frames: dict[str, tuple[FrameFile, ...]]
    scenario: tuple[Segment, ...]

    @property
    def cycle(self) -> int:
        """Frames in one pass of the scenario."""
        return sum(segment.frames for segment in self.scenario)


@dataclass(frozen=True)
class Settings:
    defaulted: tuple[str, ...]
    fps: int


def read_settings(twin: Mapping[str, Any]) -> Settings:
    """`fps`: an integer from 1 to 5; missing or invalid falls back to 2."""
    fps = twin.get(FPS_FIELD)
    if isinstance(fps, int) and not isinstance(fps, bool) and MIN_FPS <= fps <= MAX_FPS:
        return Settings(defaulted=(), fps=fps)
    return Settings(defaulted=(FPS_FIELD,), fps=DEFAULT_FPS)


def _string(*, pattern: re.Pattern[str] | None, value: object, what: str) -> str:
    if not isinstance(value, str) or not value or (pattern and not pattern.fullmatch(value)):
        raise ManifestError(f"{what} is not valid")
    return value


def _positive(*, limit: int | None, value: object, what: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= (limit or value):
        return value
    raise ManifestError(f"{what} is not valid")


def _frame_file(raw: object) -> FrameFile:
    if not isinstance(raw, dict):
        raise ManifestError("frame is not an object")
    path = _string(pattern=_DATASET_PATH, value=raw.get(PATH_KEY), what="frame path")
    if _PARENT in path.split("/"):
        raise ManifestError("frame path is not valid")
    return FrameFile(
        path=path,
        sha256=_string(pattern=_SHA256, value=raw.get(SHA256_KEY), what="frame sha256"),
        size=_positive(limit=MAX_FRAME_BYTES, value=raw.get(BYTES_KEY), what="frame bytes"),
    )


def parse_manifest(raw: object) -> Manifest:
    """frames.json, checked: a pinned dataset, non-empty clean and corroded pools, and a scenario
    of positive stretches using only those two labels."""
    if not isinstance(raw, dict):
        raise ManifestError("manifest is not an object")
    dataset = raw.get(DATASET_KEY)
    frames = raw.get(FRAMES_KEY)
    scenario = raw.get(SCENARIO_KEY)
    if not isinstance(dataset, dict) or not isinstance(frames, dict):
        raise ManifestError("dataset or frames is not an object")
    if not isinstance(scenario, list) or not scenario:
        raise ManifestError("scenario is not a non-empty list")
    pools: dict[str, tuple[FrameFile, ...]] = {}
    for label in LABELS:
        pool = frames.get(label)
        if not isinstance(pool, list) or not pool:
            raise ManifestError(f"{label} frames are not a non-empty list")
        pools[label] = tuple(_frame_file(item) for item in pool)
    segments = []
    for item in scenario:
        if not isinstance(item, dict) or item.get(LABEL_KEY) not in LABELS:
            raise ManifestError("scenario label is not valid")
        count = _positive(limit=None, value=item.get(COUNT_KEY), what="scenario frames")
        segments.append(Segment(frames=count, label=item[LABEL_KEY]))
    return Manifest(
        dataset=Dataset(
            id=_string(pattern=None, value=dataset.get(ID_KEY), what="dataset id"),
            license=_string(pattern=None, value=dataset.get(LICENSE_KEY), what="dataset license"),
            revision=_string(
                pattern=_GIT_REVISION, value=dataset.get(REVISION_KEY), what="dataset revision"
            ),
        ),
        frames=pools,
        scenario=tuple(segments),
    )


def frame_error(*, data: bytes, expected: FrameFile) -> str | None:
    """Why a frame's bytes are refused, or None: its size and sha256 must be the manifest's, at
    most 512 KB, and a JPEG."""
    if len(data) != expected.size or len(data) > MAX_FRAME_BYTES:
        return REFUSED_SIZE
    if not data.startswith(JPEG_MAGIC):
        return REFUSED_NOT_JPEG
    if hashlib.sha256(data).hexdigest() != expected.sha256:
        return REFUSED_SHA256
    return None


@dataclass(frozen=True)
class Shot:
    """The next frame to send: its scenario label and file."""

    file: FrameFile
    label: str


def camera_variable_enabled(twin: Mapping[str, Any]) -> dict[str, bool]:
    """Explicit `enabled` boolean flags declared on linked image-frame variables."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return {}
    flags: dict[str, bool] = {}
    for variable_id in camera_variables(twin):
        variable = variables.get(variable_id)
        enabled = variable.get("enabled") if isinstance(variable, dict) else None
        if isinstance(enabled, bool):
            flags[variable_id] = enabled
    return flags


def camera_variable_names(twin: Mapping[str, Any]) -> dict[str, str]:
    """Map linked image-frame variable ids to their display names (or id if unnamed)."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return {}
    names: dict[str, str] = {}
    for variable_id in camera_variables(twin):
        variable = variables.get(variable_id)
        name = variable.get(NAME_KEY) if isinstance(variable, dict) else None
        names[variable_id] = name if isinstance(name, str) and name else variable_id
    return names


def camera_variables(twin: Mapping[str, Any]) -> tuple[str, ...]:
    """Linked image-frame variable ids from the module twin, sorted by (name, id).
    When `modelId` is present on a variable, only `dtmi:com:newboot:var_image_frame;1` is kept.
    Capped at MAX_CAMERA_STREAMS."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return ()
    entries: list[tuple[str, str]] = []
    for variable_id, variable in variables.items():
        if not isinstance(variable_id, str) or not variable_id or not isinstance(variable, dict):
            continue
        model_id = variable.get(MODEL_ID_KEY)
        if model_id is not None and model_id != IMAGE_FRAME_MODEL:
            continue
        name = variable.get(NAME_KEY)
        entries.append((name if isinstance(name, str) else "", variable_id))
    entries.sort()
    return tuple(variable_id for _, variable_id in entries[:MAX_CAMERA_STREAMS])


class Playlist:
    """Walks the scenario forever; each label's pool is used round-robin, so consecutive frames
    of one stretch differ."""

    def __init__(self, manifest: Manifest, *, offset: int = 0) -> None:
        self._manifest = manifest
        self._next_in_pool = dict.fromkeys(LABELS, 0)
        self._position = offset % manifest.cycle  # frames into the current pass of the scenario

    def next(self) -> Shot:
        offset = self._position
        for segment in self._manifest.scenario:
            if offset < segment.frames:
                break
            offset -= segment.frames
        pool = self._manifest.frames[segment.label]
        index = self._next_in_pool[segment.label]
        self._next_in_pool[segment.label] = (index + 1) % len(pool)
        self._position = (self._position + 1) % self._manifest.cycle
        return Shot(file=pool[index], label=segment.label)


def next_due(*, interval_s: float, now_s: float, previous_due_s: float) -> float:
    """When the next frame is due: one interval after the previous one, so the rate does not
    drift; when sending fell more than one interval behind, from now (no burst to catch up)."""
    due = previous_due_s + interval_s
    return now_s if due < now_s - interval_s else due
