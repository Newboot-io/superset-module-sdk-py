# camera-sim (Python sample)

The first module of the vision inspection sample. It plays public photos of steel structures as a
camera would, one JPEG frame at a time, over newboot-mq.

```text
camera-sim --frames (newboot-mq)--> corrosion-classifier --corrosion_score--> inspection-report --inspection_report--> cloud
```

- [camera-sim](.) (this one) sends camera frames.
- [corrosion-classifier](../corrosion-classifier) scores each frame for corrosion.
- [inspection-report](../inspection-report) decides on incidents from the scores and writes a
  report with Gemma.

It uses only the SDK's public API: `send_frame`, the module twin and the flow metrics. It never
names a route kind; the Superset's routes decide which module receives the frames.

## Scope and data

| | |
| --- | --- |
| **Input** | None. The frames are baked into the image. |
| **Output** | JPEG frames (at most 512 KB each, 1 to 5 per second), sent with `send_frame` to the modules the Superset routes them to. |
| **Personal data** | None intended. The frames are published inspection photos of bridges and steel structures; people may appear incidentally. |
| **Leaves the device** | Nothing. Frames stay on the cluster's newboot-mq broker and are never forwarded to the cloud. |
| **Network at run time** | newboot-mq (MQTT over mutual TLS) and the module twin endpoint only. Nothing is downloaded. |

## Frames and licence

The frames come from **Corrosion Bi3Q3**, part of the Roboflow 100 benchmark, as mirrored on
Hugging Face as [`Dayeer/corrosion-bi3q3`](https://huggingface.co/datasets/Dayeer/corrosion-bi3q3)
(revision `fcb315ccdf5a9b630298527b494d9bb8a2cea8d4`).

- **Licence:** [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **Attribution:** "corrosion" dataset created by Khaingwintz
  ([Roboflow Universe](https://universe.roboflow.com/roboflow-100/corrosion-bi3q3)), part of
  [Roboflow 100](https://github.com/roboflow/roboflow-100-benchmark) (RF100, sponsored by Intel).
  The image keeps the dataset's own notes in `/frames/DATASET_CARD.md`,
  `/frames/README.dataset.txt` and `/frames/README.roboflow.txt`.
- **Changes:** none to the images. 32 of the 1,249 images were selected (below) and are sent in a
  fixed order.

[`frames.json`](frames.json) pins each frame: its path in the dataset, its size and its sha256.
The image build downloads them from the pinned revision and fails on any mismatch; at start, the
module checks every frame again (size, JPEG, sha256) and stops if one differs.

### How the frames were chosen

The dataset is for object detection: its labels are boxes around corrosion, cracks and
"slippage", often small parts of wide drone shots of bridges. Its labels alone do not make two
visually distinct groups. So the frames were chosen where the label and the sample's own
zero-shot classifier (corrosion-classifier, at the prompts it ships with) agree:

- **corroded**: the 16 images with a `corrosion` box that score highest, all at least 0.9;
- **clean**: 16 images without a `corrosion` box scoring at most 0.05, taken at even steps
  through the 211 such images in path order.

Over the whole dataset the classifier separates the two label groups weakly (ROC AUC 0.71: mean
score 0.40 for images with a corrosion box, 0.20 without). The selection makes the sample's
behaviour predictable; it says nothing about the classifier's accuracy. A trained model replaces
the zero-shot one later (see corrosion-classifier).

### The scenario

The frames are sent in a loop of 133 frames (`scenario` in `frames.json`):

| Stretch | Frames | What the incident rule downstream does (defaults) |
| --- | --- | --- |
| clean | 60 | Nothing; a full clean window re-arms it after an incident. |
| corroded | 30 | Fires once, on the 5th corroded frame. |
| clean | 40 | Re-arms. |
| corroded | 3 | A flicker: 3 hits in a window of 10, below the 5 needed. No incident. |

Each label's frames are used round-robin, so consecutive frames differ. At the default 2 frames
per second, a loop lasts 66.5 s, longer than the rule's 60 s cooldown, so every loop fires once.
At 3 to 5 frames per second, some crossings fall inside the cooldown and are suppressed, which
shows the cooldown at work.

## Twin settings

Read from the module twin at start and again on every reload.

| Field | Type | Default | Rule |
| --- | --- | --- | --- |
| `fps` | integer | `2` | Frames per second, 1 to 5. |

A missing or invalid `fps` falls back to 2, and the module logs the field name.

## Variables

None. Frames are not telemetry: `send_frame` publishes them on the module's frames topic, and the
Superset's routes decide which modules receive them.

## Secrets

None: its description declares no secret. The module still calls `check_secrets()` at start, as
every sample does.

## Logs

Counts and settings only, never frame content: the dataset revision and frame counts at start,
the frame rate in use, the number of frames sent (the first, then every 500th), and a refused
frame's field name.

## Health and metrics

`/healthz` answers 200 while the process runs. `/readyz` answers 200 once the SDK reports
`is_connected()`. `/metrics` answers the SDK's flow metrics: each sent frame counts as `enqueue`
(an error while not connected: the frame is dropped, as a camera would). All three are on port
8080.

## Build

From the repository root:

```sh
docker build -f samples/camera-sim/Dockerfile -t camera-sim:dev .
```

The build needs Hugging Face to fetch the frames; the image then runs offline. It is
`linux/amd64` (about 92 MB) and runs as uid 10001 on a read-only root file system.

## Run

In a Superset cluster: add the image as a module, route its frames to corrosion-classifier, and
optionally set `fps` in its twin.

## Tests

`playlist.py` (manifest, scenario, frame checks, frame rate) is pure and unit-tested with the
SDK's tests, including a check that the baked scenario fires, re-arms and ignores the flicker
under the rule's defaults:

```sh
pip install -e ".[dev]"
pytest samples/camera-sim/tests
```
