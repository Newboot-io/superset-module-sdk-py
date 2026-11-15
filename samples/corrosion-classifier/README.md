# corrosion-classifier (Python sample)

The middle module of the vision inspection sample. It receives camera frames over newboot-mq,
scores each one for corrosion with a zero-shot image model on the CPU, and sends the score as
`corrosion_score`.

```text
camera-sim --frames (newboot-mq)--> corrosion-classifier --corrosion_score--> inspection-report --inspection_report--> cloud
```

It uses only the SDK's public API: `on_frame`, `send_telemetry`, the module twin and the flow
metrics. A trained classifier (Newboot Vision, through the private ML runner) can replace it later
by sending the same `corrosion_score` variable; the modules downstream do not change.

## Scope and data

| | |
| --- | --- |
| **Input** | Camera frames (JPEG or PNG) from the modules the Superset routes to it (`configuration.frameInputs`). |
| **Output** | One `corrosion_score` per scored frame: a double from 0 to 1, stamped with the frame's capture time. |
| **Kept** | Nothing. A frame is held in memory until it is scored, then dropped; no frame is written anywhere. |
| **Leaves the device** | Only the scores, as ordinary telemetry, if the Superset forwards that variable to the cloud. Frames never leave the cluster. |
| **Network at run time** | newboot-mq (MQTT over mutual TLS) and the module twin endpoint only. Nothing is downloaded: the model is baked into the image. |

## Model and licence

- **Model:** [`google/siglip-base-patch16-224`](https://huggingface.co/google/siglip-base-patch16-224),
  revision `7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed`, by Google.
- **Licence:** Apache-2.0, as its model card states. The image carries the licence text
  (`/opt/model/LICENSE`) and the model card (`/opt/model/MODEL_CARD.md`).
- **Changes:** the image encoder is exported to ONNX (float32, unchanged weights) and the label
  text embeddings are computed from the model's own text encoder, both at image build time.
- **Why not CLIP:** `openai/clip-vit-base-patch32`'s model card puts any deployed use out of scope;
  SigLIP's states no such restriction.

The build fetches each model file from the pinned revision and checks its sha256 (`ADD
--checksum` in the [Dockerfile](Dockerfile)). PyTorch and transformers run only in the build's
first stage, to export the encoder; the runtime image has ONNX Runtime, numpy and Pillow, and runs
on the CPU, leaving the GPU to inspection-report. The export is refused unless the ONNX path
(Pillow resize, numpy scaling, ONNX Runtime) scores like the reference PyTorch path within 0.01.
At start, the module checks the encoder's sha256 against `model.json` and stops if it differs.

### How the score is computed

1. The frame is decoded (at most 4096 x 4096 pixels), converted to RGB, resized to 224 x 224
   (bicubic) and scaled to [-1, 1], as SigLIP's own preprocessor does.
2. The image encoder gives a normalised embedding.
3. Each label, `corroded` and `clean`, is the average embedding of its prompts
   ([`scoring.py`](scoring.py)): "a photo of rust", "a photo of rusty steel" against "a photo of
   painted steel", "a photo of white painted metal".
4. The score is the softmax of the two labels' logits (scale x cosine similarity), the corroded
   label's share, rounded to 4 decimals.

The prompts were chosen among six candidate sets on camera-sim's dataset, for the best separation
of images with and without a corrosion box. It stays weak on these wide drone shots (ROC AUC
0.71), as expected of a zero-shot model that was never trained for this task: **the sample's
scores are illustrative, not an inspection result.** On camera-sim's selected frames, clean
frames score 0.027 on average (at most 0.050) and corroded frames 0.935 (at least 0.912).

## Twin settings

None besides the variable below.

## Variables

The superset assigns variable ids; the classifier picks its variable by its `name`.

| Name | Sent | Value |
| --- | --- | --- |
| `corrosion_score` | Once per scored frame | Corrosion score, 0 to 1, timestamped with the frame's capture time (or the time it is sent when the frame has none). |

Without a `corrosion_score` variable in the twin, frames are received but not scored.

**Latest frame only:** frames are scored one at a time on a background thread. A frame that
arrives while the model is busy replaces the one waiting, so a slow CPU drops frames rather than
building a backlog (about 65 ms per frame on a desktop CPU, so 5 frames per second fit).

## Secrets

None: its description declares no secret. The module still calls `check_secrets()` at start.

## Logs

Counts and ids only, never frames or scores: the variable it sends to, the number of frames
scored (the first, then every 100th), how many were replaced while busy, and a failed frame's
error type.

## Health and metrics

`/healthz` answers 200 while the process runs. `/readyz` answers 200 once the model is loaded and
the SDK reports `is_connected()`. `/metrics` answers the SDK's flow metrics: each frame received
counts as `receive` and `process`, each sent score as `enqueue`. All three are on port 8080.

## Dependencies

`requirements.txt` (runtime) and `build-requirements.txt` (export stage) pin every package with
its hashes. They are generated from the `.in` files with
`uv pip compile --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux_2_28
--index-strategy unsafe-best-match --emit-index-url` (the export stage takes PyTorch's CPU build
from download.pytorch.org).

## Build

From the repository root:

```sh
docker build -f samples/corrosion-classifier/Dockerfile -t corrosion-classifier:dev .
```

The build needs Hugging Face, PyPI and download.pytorch.org; the image then runs offline. It is
`linux/amd64` (about 1.2 GB, most of it the 372 MB encoder and ONNX Runtime) and runs as uid
10001 on a read-only root file system.

## Run

In a Superset cluster: add the image as a module, route camera-sim's frames to it, give its twin
a `corrosion_score` variable, and link that variable to inspection-report.

## Tests

`scoring.py` (score mapping, variable choice, latest-frame slot) is pure and unit-tested with the
SDK's tests, and the module's wiring is tested with a stand-in for the model:

```sh
pip install -e ".[dev]"
pytest samples/corrosion-classifier/tests
```
