"""The classifier's own logic, free of I/O: the zero-shot labels, the score mapping, the variable
it sends and the latest-frame slot between the MQTT thread and the inference thread."""

from __future__ import annotations

import math
import threading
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
# The twin's variables: an object of variable id to variable, each with its `name`.
VARIABLES_KEY = "variables"
NAME_KEY = "name"
SCORE_DECIMALS = 4
MIN_SCORE = 0.0
MAX_SCORE = 1.0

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


def score_variable(twin: Mapping[str, Any]) -> str | None:
    """The id of the variable named `corrosion_score` in the twin, or None. The superset assigns
    the ids; the name identifies it. With a repeated name, the smallest id wins."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return None
    for variable_id, variable in sorted(variables.items()):
        if isinstance(variable, dict) and variable.get(NAME_KEY) == SCORE_NAME:
            return str(variable_id)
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
