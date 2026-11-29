"""The classifier's own logic, free of I/O: the zero-shot labels, the score mapping, the variable
it sends and the latest-frame slot between the MQTT thread and the inference thread."""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

# The model, pinned: Hugging Face id and git revision. Its files are checked by sha256 when the
# image is built (Dockerfile); nothing is fetched at run time.
MODEL_ID = "google/siglip-base-patch16-224"
MODEL_REVISION = "7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed"
MODEL_LICENSE = "Apache-2.0"

# Zero-shot labels: each label is the mean of its prompts' text embeddings (a prompt ensemble),
# computed when the image is built. The score is the corroded label's share of the two.
CLEAN_LABEL = "clean"
CORRODED_LABEL = "corroded"
# Chosen among six candidate sets on the camera-sim dataset (README, Model): the best separation.
PROMPTS: dict[str, tuple[str, ...]] = {
    CLEAN_LABEL: ("a photo of painted steel", "a photo of white painted metal"),
    CORRODED_LABEL: ("a photo of rust", "a photo of rusty steel"),
}

# What the module sends: one score per frame, a double from 0 to 1.
SCORE_NAME = "corrosion_score"
SCORE_PREFIX = f"{SCORE_NAME}_"
# The twin's variables: an object of variable id to variable, each with its `name`.
VARIABLES_KEY = "variables"
NAME_KEY = "name"
SCORE_DECIMALS = 4
MIN_SCORE = 0.0
MAX_SCORE = 1.0
MAX_STREAMS = 32

# Triggered evidence frame export (opt-in via module twin): emit one frame per incident with
# per-stream hysteresis so Blob storage only receives failing frames, never the full camera stream.
EVIDENCE_ENABLED_KEY = "evidenceEnabled"
EVIDENCE_THRESHOLD_KEY = "evidenceThreshold"
EVIDENCE_REARM_KEY = "evidenceRearmThreshold"
DEFAULT_EVIDENCE_THRESHOLD = 0.85
DEFAULT_EVIDENCE_REARM = 0.30
MAX_EVIDENCE_VAR_CHARS = 128
MAX_TIMESTAMP_MS = 9_999_999_999_999
_UNSAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")
_IMAGE_EXTENSIONS: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

# The model's input: a square RGB image, scaled to [-1, 1] (SigLIP's preprocessor: rescale by
# 1/255, then mean 0.5 and std 0.5 per channel, after a bicubic resize).
IMAGE_SIZE = 224
PIXEL_MAX = 255.0
PIXEL_MEAN = 0.5
PIXEL_STD = 0.5
# Decoding refuses images above this many pixels (a decompression bomb in a small PNG).
MAX_DECODED_PIXELS = 4096 * 4096

T = TypeVar("T")


def corrosion_score(*, clean_similarity: float, corroded_similarity: float, scale: float) -> float:
    """The corroded label's probability against the clean one: a softmax over the two labels'
    logits (scale x cosine similarity; SigLIP's bias is the same for both and cancels), which is
    the sigmoid of their difference. Rounded to 4 decimals, from 0 to 1."""
    margin = scale * (corroded_similarity - clean_similarity)
    if not math.isfinite(margin):
        raise ValueError("similarities are not finite")
    # The two forms of the sigmoid keep exp() from overflowing on either side.
    if margin >= 0:
        score = 1.0 / (1.0 + math.exp(-margin))
    else:
        exponential = math.exp(margin)
        score = exponential / (1.0 + exponential)
    return round(min(MAX_SCORE, max(MIN_SCORE, score)), SCORE_DECIMALS)


@dataclass(frozen=True)
class ScoreVariable:
    """One corrosion score output variable declared on the module twin."""

    id: str
    name: str


def is_score_name(name: object) -> bool:
    return isinstance(name, str) and (name == SCORE_NAME or name.startswith(SCORE_PREFIX))


def score_variables(twin: Mapping[str, Any]) -> tuple[ScoreVariable, ...]:
    """All linked `corrosion_score` / `corrosion_score_*` variables in the twin, sorted by
    (name, id) for deterministic 1-to-1 stream binding."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return ()
    found: list[ScoreVariable] = []
    for variable_id, variable in variables.items():
        if not isinstance(variable, dict):
            continue
        name = variable.get(NAME_KEY)
        if is_score_name(name):
            assert isinstance(name, str)
            found.append(ScoreVariable(id=str(variable_id), name=name))
    found.sort(key=lambda item: (item.name, item.id))
    return tuple(found[:MAX_STREAMS])


def score_variable(twin: Mapping[str, Any]) -> str | None:
    """The id of the first `corrosion_score` variable in the twin, or None."""
    variables = score_variables(twin)
    return variables[0].id if variables else None


class StreamRouter:
    """Strict 1-to-1 mapping from incoming camera streams to configured output variables."""

    def __init__(self) -> None:
        self._outputs: tuple[ScoreVariable, ...] = ()
        self._bindings: dict[str, ScoreVariable] = {}

    def update(self, outputs: tuple[ScoreVariable, ...]) -> None:
        self._outputs = outputs
        by_id = {item.id: item for item in outputs}
        self._bindings = {
            stream: by_id[target.id]
            for stream, target in self._bindings.items()
            if target.id in by_id
        }

    def active_streams(self) -> set[str]:
        return set(self._bindings)

    def is_bound(self, stream: str) -> bool:
        return stream in self._bindings

    def resolve(self, stream: str) -> ScoreVariable | None:
        existing = self._bindings.get(stream)
        if existing is not None:
            return existing
        taken = {target.id for target in self._bindings.values()}
        for candidate in self._outputs:
            if candidate.id not in taken:
                self._bindings[stream] = candidate
                return candidate
        return None


@dataclass(frozen=True)
class Taken(Generic[T]):
    """An item taken from the slot, and how many items it replaced since the last take."""

    dropped: int
    item: T


class LatestSlot(Generic[T]):
    """Holds the latest item only: a new item replaces one not yet taken (frames are latest-only,
    and a busy model must not build a backlog). Thread-safe."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._dropped = 0
        self._item: T | None = None

    def put(self, item: T) -> None:
        with self._condition:
            if self._item is not None:
                self._dropped += 1
            self._item = item
            self._condition.notify()

    def take(self, timeout_s: float) -> Taken[T] | None:
        """The latest item, waiting up to `timeout_s`; None when nothing arrived."""
        with self._condition:
            if self._item is None:
                self._condition.wait(timeout_s)
            if self._item is None:
                return None
            taken = Taken(dropped=self._dropped, item=self._item)
            self._dropped = 0
            self._item = None
            return taken


class MultiStreamLatestSlot(Generic[T]):
    """Per-stream latest-only slots with round-robin fairness so one busy stream never starves
    another. Bounded to MAX_STREAMS distinct streams. Thread-safe."""

    def __init__(self, *, max_streams: int = MAX_STREAMS) -> None:
        self._condition = threading.Condition()
        self._max_streams = max_streams
        self._items: dict[str, T] = {}
        self._dropped: dict[str, int] = {}
        self._order: list[str] = []

    def put(self, stream: str, item: T) -> bool:
        with self._condition:
            if stream not in self._items:
                if len(self._items) >= self._max_streams:
                    return False
                self._order.append(stream)
            else:
                self._dropped[stream] = self._dropped.get(stream, 0) + 1
            self._items[stream] = item
            self._condition.notify()
            return True

    def take(self, timeout_s: float) -> Taken[T] | None:
        with self._condition:
            if not self._order:
                self._condition.wait(timeout_s)
            if not self._order:
                return None
            stream = self._order.pop(0)
            item = self._items.pop(stream)
            dropped = self._dropped.pop(stream, 0)
            return Taken(dropped=dropped, item=item)


@dataclass(frozen=True)
class EvidenceConfig:
    """Twin configuration for triggered evidence frame export."""

    enabled: bool = False
    threshold: float = DEFAULT_EVIDENCE_THRESHOLD
    rearm_threshold: float = DEFAULT_EVIDENCE_REARM


def _unit_float(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    try:
        parsed = float(value)
    except OverflowError:
        return default
    if not math.isfinite(parsed) or not MIN_SCORE <= parsed <= MAX_SCORE:
        return default
    return parsed


def evidence_config(twin: Mapping[str, Any]) -> EvidenceConfig:
    """Read triggered evidence frame settings from the module twin. Invalid values fall back to
    safe defaults; `rearm_threshold` is clamped to `<= threshold`."""
    raw_enabled = twin.get(EVIDENCE_ENABLED_KEY)
    enabled = raw_enabled is True
    threshold = _unit_float(twin.get(EVIDENCE_THRESHOLD_KEY), DEFAULT_EVIDENCE_THRESHOLD)
    rearm = min(threshold, _unit_float(twin.get(EVIDENCE_REARM_KEY), DEFAULT_EVIDENCE_REARM))
    return EvidenceConfig(enabled=enabled, threshold=threshold, rearm_threshold=rearm)


def evidence_file_name(
    variable_name: str,
    timestamp_ms: int | None,
    content_type: str,
    *,
    seq: int | None = None,
) -> str:
    """Single-segment MQTT file name for a triggered evidence frame (guaranteed <= 200 bytes
    and safe for `ModuleClient.send_file`)."""
    safe_var = _UNSAFE_SEGMENT.sub("-", variable_name).strip("-.").replace("..", "-")
    safe_var = safe_var[:MAX_EVIDENCE_VAR_CHARS].strip("-.") or SCORE_NAME
    if (
        isinstance(timestamp_ms, int)
        and not isinstance(timestamp_ms, bool)
        and 0 <= timestamp_ms <= MAX_TIMESTAMP_MS
    ):
        ts = timestamp_ms
    else:
        ts = int(time.time() * 1000)
    mime = content_type.split(";", 1)[0].strip().lower()
    ext = _IMAGE_EXTENSIONS.get(mime, "bin")
    suffix = f"-{seq}" if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else ""
    return f"evidence-{safe_var}-{ts}{suffix}.{ext}"


class EvidenceGate:
    """Per-stream hysteresis gate for triggered evidence frames: checks whether a frame should
    trigger an upload (`should_emit`) and commits the tripped state only after upload succeeds
    (`mark_emitted`), so transient broker errors never permanently drop incident evidence."""

    def __init__(self, config: EvidenceConfig | None = None) -> None:
        self._config = config or EvidenceConfig()
        self._tripped: dict[str, None] = {}

    @property
    def config(self) -> EvidenceConfig:
        return self._config

    def configure(self, config: EvidenceConfig) -> None:
        self._config = config
        if not config.enabled:
            self._tripped.clear()

    def retain(self, active_streams: set[str]) -> None:
        """Drop tripped state for streams no longer bound after a twin reload."""
        self._tripped = {s: None for s in self._tripped if s in active_streams}

    def should_emit(self, stream: str, score: float) -> bool:
        if not self._config.enabled:
            return False
        if stream not in self._tripped:
            return score >= self._config.threshold
        rearm = self._config.rearm_threshold
        if score < rearm or (rearm == MIN_SCORE < self._config.threshold and score <= MIN_SCORE):
            self._tripped.pop(stream, None)
        return False

    def mark_emitted(self, stream: str) -> None:
        """Commit tripped state after `send_file()` succeeds (no-op if disabled concurrently)."""
        if not self._config.enabled:
            return
        if stream in self._tripped:
            return
        if len(self._tripped) >= MAX_STREAMS:
            self._tripped.pop(next(iter(self._tripped)), None)
        self._tripped[stream] = None
