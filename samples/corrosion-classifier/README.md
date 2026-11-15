# corrosion-classifier (Python sample)

The middle module of the vision inspection sample. It receives camera frames over newboot-mq,
scores each one for corrosion with a zero-shot image model on the device's GPU (on the CPU when
there is none), and sends the score as `corrosion_score`.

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
first stage, to export the encoder; the runtime image has ONNX Runtime's GPU build, the CUDA
libraries it loads, numpy and Pillow. The export is refused unless the ONNX path (Pillow resize,
numpy scaling, ONNX Runtime on the CPU) scores like the reference PyTorch path within 0.01.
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

## GPU, and the CPU fallback

The module needs the Superset's **GPU profile**: `runtimeClass` `nvidia`, one `nvidia.com/gpu`
(shared with the other GPU modules by time-slicing), limits of 4 CPU and 8 GiB of memory, and
`NVIDIA_DRIVER_CAPABILITIES=compute,utility`. The standard module limits (500m CPU, 256 MiB) are
too small: the process is killed for memory before it scores a frame.

**Why the GPU.** Measured on the lab devices with camera-sim's 32 frames (same scores on every
path, to within 0.0003):

| Device | Where | Per frame (median) |
| --- | --- | --- |
| SE100 (Core Ultra 5 225H, NVIDIA RTX A1000 8 GB) | GPU, GPU profile | 20 ms (the first frame 0.4 s) |
| SE100 | CPU, 14 cores | 130 ms |
| SE100 | CPU, 4 CPU (the GPU profile's limit) | 504 ms |
| SE100 | CPU, 500m CPU and 256 MiB (standard module) | killed for memory |
| SE10 (Intel Atom) | CPU | 1.2 s |

**VRAM cap.** Time-slicing shares the GPU's time, not its memory: every module on the card sees
all of its VRAM, and one that grows can starve the others. The classifier shares the SE100's card
with inspection-report's Gemma (about 2.9 GiB, see its README), so ONNX Runtime's CUDA memory
arena is capped at **1 GiB** (`gpu_mem_limit`) and grows by what each allocation needs
(`arena_extend_strategy` `kSameAsRequested`), not by doubling ([`providers.py`](providers.py)).
On the SE100 the whole process used 606 MiB of VRAM (CUDA context and libraries included), so
both modules fit in the 8 GB card with room to spare.

**CPU fallback.** At start, the module asks the NVIDIA driver (`libcuda.so.1`, which the NVIDIA
container runtime mounts) for its GPUs. Without a driver, without a GPU, or when ONNX Runtime's
CUDA provider does not start (it then falls back to the CPU on its own), the model runs on the
CPU, with as many threads as the container's CPU limit (cgroup `cpu.max`, rounded down, at least
1), not the host's cores, so a limited container is not throttled. It logs once which it uses:

```text
model: inference on the GPU (CUDAExecutionProvider, device 0, VRAM arena capped at 1024 MiB)
model: inference on the CPU (CPUExecutionProvider, threads: 4): no NVIDIA driver in the container (OSError)
```

The reason is a fixed text with an error type or a CUDA error code, never an error message. On the
CPU the module still needs **at least 512 MiB** of memory (about 480 MiB resident with ONNX
Runtime's GPU build; about 1 GiB on the GPU path, CUDA libraries included); the scores are the
same, only slower.

## Twin settings

None besides the variable below.

## Variables

The superset assigns variable ids; the classifier picks its variable by its `name`.

| Name | Sent | Value |
| --- | --- | --- |
| `corrosion_score` | Once per scored frame | Corrosion score, 0 to 1, timestamped with the frame's capture time (or the time it is sent when the frame has none). |

Without a `corrosion_score` variable in the twin, frames are received but not scored.

**Latest frame only:** frames are scored one at a time on a background thread. A frame that
arrives while the model is busy replaces the one waiting, so a slow device drops frames rather
than building a backlog (20 ms per frame on the SE100's GPU; on the CPU fallback, see above).

## Secrets

None: its description declares no secret. The module still calls `check_secrets()` at start.

## Logs

Counts and ids only, never frames or scores: where the model runs (once, at start, above), the
variable it sends to, the number of frames scored (the first, then every 100th), how many were
replaced while busy, and a failed frame's error type.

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

The runtime takes `onnxruntime-gpu[cuda,cudnn]` 1.26.0, the last release built for CUDA 12 (1.27
and later need CUDA 13), with the CUDA 12.9 and cuDNN 9 wheels its extras name. They run on any
NVIDIA driver for CUDA 12 or later (the SE100's edge image ships a CUDA 13 driver). The libraries
come as NVIDIA's pip wheels rather than an `nvidia/cuda` base image, which would carry every CUDA
library; the Dockerfile puts their folders on `LD_LIBRARY_PATH`. The export stage keeps the CPU
`onnxruntime` 1.20.1 to check the export.

## Build

From the repository root:

```sh
docker build -f samples/corrosion-classifier/Dockerfile -t corrosion-classifier:dev .
```

The build needs Hugging Face, PyPI and download.pytorch.org; the image then runs offline. It is
`linux/amd64`, about 3.7 GB unpacked (2.4 GB compressed): 2.7 GB of CUDA libraries (cuDNN 1.1 GB,
cuBLAS 0.8 GB), 0.4 GB of ONNX Runtime and the 372 MB encoder. It runs as uid 10001 on a
read-only root file system.

## Run

In a Superset cluster with a GPU node: add the image as a module with the GPU profile, route
camera-sim's frames to it, give its twin a `corrosion_score` variable, and link that variable to
inspection-report.

## Tests

`scoring.py` (score mapping, variable choice, latest-frame slot) and `providers.py` (GPU probe,
provider choice and CPU fallback, VRAM cap, CPU threads from the container's limit, with a
stand-in for the CUDA driver) are pure and unit-tested with the SDK's tests, and the module's
wiring is tested with a stand-in for the model:

```sh
pip install -e ".[dev]"
pytest samples/corrosion-classifier/tests
```
