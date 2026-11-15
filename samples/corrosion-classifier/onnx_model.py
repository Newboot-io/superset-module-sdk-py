"""The baked model at run time: SigLIP's image encoder in ONNX on the GPU (CPU fallback), and the
label text embeddings computed when the image was built. Needs numpy, onnxruntime and Pillow (the
image's runtime dependencies), so the unit tests use a stand-in for it."""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort
from PIL import Image
from providers import (
    CPU_MAX_PATH,
    Placement,
    cpu_threads,
    placement,
    plan_providers,
    probe_gpu,
)
from scoring import (
    CLEAN_LABEL,
    CORRODED_LABEL,
    IMAGE_SIZE,
    MAX_DECODED_PIXELS,
    PIXEL_MAX,
    PIXEL_MEAN,
    PIXEL_STD,
    corrosion_score,
)

MODEL_DIR_ENV = "CLASSIFIER_MODEL_DIR"
DEFAULT_MODEL_DIR = "/opt/model"
METADATA_FILE = "model.json"
READ_CHUNK_BYTES = 1024 * 1024
RGB = "RGB"
THIS_PROCESS = 0  # sched_getaffinity's pid for the calling process
ORT_LOG_ERRORS_ONLY = 3  # onnxruntime severity: errors only, no per-node warnings

# The keys of model.json, written by export_model.py.
ENCODER_FILE_KEY = "imageEncoder"
ENCODER_SHA256_KEY = "imageEncoderSha256"
EMBEDDINGS_KEY = "labelEmbeddings"
INPUT_NAME_KEY = "inputName"
SCALE_KEY = "logitScale"

Image.MAX_IMAGE_PIXELS = MAX_DECODED_PIXELS  # above it, Pillow raises DecompressionBombError


class ModelError(RuntimeError):
    """The baked model is missing, altered or unusable; the message names the check."""


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(READ_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _container_cpu_threads() -> int:
    """The container's CPU limit (cgroup v2), else the CPUs this process may run on."""
    try:
        with open(CPU_MAX_PATH, encoding="ascii") as file:
            cpu_max: str | None = file.read()
    except OSError:
        cpu_max = None
    return cpu_threads(cpu_max=cpu_max, host_cpus=len(os.sched_getaffinity(THIS_PROCESS)))


def _session(encoder: str) -> tuple[ort.InferenceSession, Placement]:
    """The encoder's session on the GPU when there is one, else on the CPU, and where it runs."""
    # ONNX Runtime's process-wide logger too: errors only, like the session's.
    ort.set_default_logger_severity(ORT_LOG_ERRORS_ONLY)
    threads = _container_cpu_threads()
    probe = probe_gpu(load=ctypes.CDLL)
    plan = plan_providers(available=ort.get_available_providers(), probe=probe)
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.log_severity_level = ORT_LOG_ERRORS_ONLY
    session = ort.InferenceSession(
        encoder, provider_options=plan.options, providers=plan.providers, sess_options=options
    )
    where = placement(plan=plan, session_providers=session.get_providers(), threads=threads)
    return session, where


def pixels(image_bytes: bytes) -> np.ndarray:
    """A JPEG or PNG as the model's input: 1 x 3 x 224 x 224 float32, as SigLIP's preprocessor
    makes it. Raises Pillow's errors (OSError, DecompressionBombError) on a bad image."""
    with Image.open(io.BytesIO(image_bytes)) as image:
        rgb = image.convert(RGB).resize((IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.BICUBIC)
    array = np.asarray(rgb, dtype=np.float32) / PIXEL_MAX
    array = (array - PIXEL_MEAN) / PIXEL_STD
    return np.ascontiguousarray(array.transpose(2, 0, 1)[np.newaxis, ...])


@dataclass(frozen=True)
class BakedModel:
    """Scores one image: the corroded label's probability against the clean one."""

    clean: np.ndarray
    corroded: np.ndarray
    input_name: str
    placement: Placement
    scale: float
    session: ort.InferenceSession

    @classmethod
    def load(cls, model_dir: str | None = None) -> BakedModel:
        directory = model_dir or os.environ.get(MODEL_DIR_ENV) or DEFAULT_MODEL_DIR
        try:
            with open(os.path.join(directory, METADATA_FILE), encoding="utf-8") as file:
                metadata = json.load(file)
            encoder = os.path.join(directory, metadata[ENCODER_FILE_KEY])
            if _sha256(encoder) != metadata[ENCODER_SHA256_KEY]:
                raise ModelError("image encoder sha256 does not match model.json")
            embeddings = metadata[EMBEDDINGS_KEY]
            session, where = _session(encoder)
            return cls(
                clean=np.asarray(embeddings[CLEAN_LABEL], dtype=np.float32),
                corroded=np.asarray(embeddings[CORRODED_LABEL], dtype=np.float32),
                input_name=str(metadata[INPUT_NAME_KEY]),
                placement=where,
                scale=float(metadata[SCALE_KEY]),
                session=session,
            )
        except ModelError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ModelError(f"baked model unusable: {type(error).__name__}") from None

    def score(self, image_bytes: bytes) -> float:
        """The corrosion score of one JPEG or PNG, from 0 to 1."""
        (embedding,) = self.session.run(None, {self.input_name: pixels(image_bytes)})
        vector = embedding[0]  # the encoder's output is already L2-normalised
        return corrosion_score(
            clean_similarity=float(vector @ self.clean),
            corroded_similarity=float(vector @ self.corroded),
            scale=self.scale,
        )
