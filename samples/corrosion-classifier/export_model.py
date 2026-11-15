"""Build step, run once in the image's builder stage (it needs torch and transformers, which the
runtime image does not have): exports SigLIP's image encoder to ONNX, computes the label text
embeddings, checks that the ONNX path scores like the reference PyTorch path, and writes
model.json next to the encoder.

Usage: python export_model.py SOURCE_DIR OUT_DIR
SOURCE_DIR holds the pinned model files, already checked by sha256 in the Dockerfile."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys

import numpy as np
import torch
from onnx_model import (
    EMBEDDINGS_KEY,
    ENCODER_FILE_KEY,
    ENCODER_SHA256_KEY,
    INPUT_NAME_KEY,
    METADATA_FILE,
    READ_CHUNK_BYTES,
    RGB,
    SCALE_KEY,
    BakedModel,
)
from PIL import Image
from scoring import (
    CLEAN_LABEL,
    CORRODED_LABEL,
    IMAGE_SIZE,
    MODEL_ID,
    MODEL_LICENSE,
    MODEL_REVISION,
    PROMPTS,
    SCORE_DECIMALS,
)
from transformers import SiglipModel, SiglipProcessor

ENCODER_FILE = "image_encoder.onnx"
INPUT_NAME = "pixel_values"
OUTPUT_NAME = "image_embeds"
ONNX_OPSET = 17
CHANNELS = 3
PIXEL_LEVELS = 256  # 8-bit channels
# SigLIP's text tower was trained on prompts padded to 64 tokens: pad the same way.
TEXT_PADDING = "max_length"
# The ONNX path (Pillow resize, numpy scaling, ONNX Runtime) against the reference path
# (transformers' preprocessor, PyTorch): their scores must agree within this.
PARITY_TOLERANCE = 0.01
PARITY_IMAGES = 4
PARITY_SEED = 1257
PARITY_JPEG_QUALITY = 90
PARITY_SOURCE_SIZE = 320
JPEG = "JPEG"
TENSORS = "pt"
USAGE = "usage: export_model.py SOURCE_DIR OUT_DIR"
ARGUMENT_COUNT = 3
# Provenance keys of model.json, for people reading it (the module reads only the keys it needs).
LICENSE_KEY = "license"
MODEL_KEY = "model"
PROMPTS_KEY = "prompts"
REVISION_KEY = "revision"


class ImageEncoder(torch.nn.Module):
    """pixel_values -> L2-normalised image embedding (SiglipModel.forward's image_embeds)."""

    def __init__(self, model: SiglipModel) -> None:
        super().__init__()
        self.vision = model.vision_model

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        pooled = self.vision(pixel_values=pixel_values).pooler_output
        return pooled / pooled.norm(p=2, dim=-1, keepdim=True)


def label_embeddings(*, model: SiglipModel, processor: SiglipProcessor) -> dict[str, list[float]]:
    """Each label's prompts embedded, averaged, normalised again."""
    embeddings: dict[str, list[float]] = {}
    for label in (CLEAN_LABEL, CORRODED_LABEL):
        tokens = processor(text=list(PROMPTS[label]), padding=TEXT_PADDING, return_tensors=TENSORS)
        with torch.no_grad():
            features = model.get_text_features(**tokens)
        features = features / features.norm(p=2, dim=-1, keepdim=True)
        mean = features.mean(dim=0)
        embeddings[label] = (mean / mean.norm(p=2)).tolist()
    return embeddings


def parity_images() -> list[bytes]:
    """Synthetic JPEGs (seeded noise over a gradient): enough to compare the two paths."""
    generator = np.random.default_rng(PARITY_SEED)
    images = []
    for _ in range(PARITY_IMAGES):
        shape = (PARITY_SOURCE_SIZE, PARITY_SOURCE_SIZE, CHANNELS)
        pixels = generator.integers(0, PIXEL_LEVELS, size=shape, dtype=np.uint8)
        buffer = io.BytesIO()
        Image.fromarray(pixels).save(buffer, format=JPEG, quality=PARITY_JPEG_QUALITY)
        images.append(buffer.getvalue())
    return images


def reference_score(
    *,
    embeddings: dict[str, list[float]],
    image: bytes,
    model: SiglipModel,
    processor: SiglipProcessor,
) -> float:
    """The corroded probability through transformers' preprocessor and PyTorch."""
    with Image.open(io.BytesIO(image)) as opened:
        inputs = processor(images=opened.convert(RGB), return_tensors=TENSORS)
    with torch.no_grad():
        embedding = ImageEncoder(model)(inputs[INPUT_NAME])[0]
    scale = float(model.logit_scale.exp())
    clean = torch.tensor(embeddings[CLEAN_LABEL])
    corroded = torch.tensor(embeddings[CORRODED_LABEL])
    logits = torch.stack([embedding @ clean, embedding @ corroded]) * scale
    return round(float(torch.softmax(logits, dim=0)[1]), SCORE_DECIMALS)


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(READ_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    if len(sys.argv) != ARGUMENT_COUNT:
        sys.exit(USAGE)
    source, out = sys.argv[1:]
    os.makedirs(out, exist_ok=True)
    model = SiglipModel.from_pretrained(source, local_files_only=True).eval()
    processor = SiglipProcessor.from_pretrained(source, local_files_only=True)
    embeddings = label_embeddings(model=model, processor=processor)

    encoder_path = os.path.join(out, ENCODER_FILE)
    sample = torch.zeros(1, CHANNELS, IMAGE_SIZE, IMAGE_SIZE)
    torch.onnx.export(
        ImageEncoder(model),
        (sample,),
        encoder_path,
        input_names=[INPUT_NAME],
        opset_version=ONNX_OPSET,
        output_names=[OUTPUT_NAME],
    )
    metadata = {
        EMBEDDINGS_KEY: embeddings,
        ENCODER_FILE_KEY: ENCODER_FILE,
        ENCODER_SHA256_KEY: sha256(encoder_path),
        INPUT_NAME_KEY: INPUT_NAME,
        LICENSE_KEY: MODEL_LICENSE,
        MODEL_KEY: MODEL_ID,
        PROMPTS_KEY: PROMPTS,
        REVISION_KEY: MODEL_REVISION,
        SCALE_KEY: float(model.logit_scale.exp()),
    }
    with open(os.path.join(out, METADATA_FILE), "w", encoding="utf-8") as file:
        json.dump(metadata, file, indent=1, sort_keys=True)

    baked = BakedModel.load(out)
    for image in parity_images():
        expected = reference_score(
            embeddings=embeddings, image=image, model=model, processor=processor
        )
        got = baked.score(image)
        if abs(expected - got) > PARITY_TOLERANCE:
            sys.exit(f"ONNX path scores {got}, reference {expected}: export refused")
    print(f"exported {ENCODER_FILE}, scale {metadata[SCALE_KEY]:.3f}, parity ok", flush=True)


if __name__ == "__main__":
    main()
