# inspection-report (Python sample)

The last module of the vision inspection sample. It receives corrosion scores over newboot-mq,
runs a deterministic incident rule on them, and only when the rule fires asks Gemma, a language
model running on the device's GPU, to explain the measured evidence in a short report for a
maintenance technician. It sends the report as `inspection_report`.

```text
camera-sim --frames (newboot-mq)--> corrosion-classifier --corrosion_score--> inspection-report --inspection_report--> cloud
```

It uses only the SDK's public API: `on_telemetry`, `send_telemetry`, the module twin and the flow
metrics. It never receives frames.

**The code decides; the model explains.** The incident rule ([`window_rule.py`](window_rule.py))
alone decides whether an incident exists. Gemma gets only the measured evidence (scores, the
window, capture times, which models produced them) and the site's procedure, and writes text for
a person to review. It issues no command, and a failed or absent explanation never stops the
incident from being reported.

## Scope and data

| | |
| --- | --- |
| **Input** | `corrosion_score` values (0 to 1) from linked modules (`configuration.inputs`). Other names, and values that are not numbers from 0 to 1, are ignored. |
| **Output** | One `inspection_report` per incident: a JSON document sent as one string value (below). |
| **Kept** | In memory only: per score stream, the last scores of the window and the rule's mode; up to 4 incidents waiting for the model. Nothing is written to disk. |
| **Leaves the device** | The reports, as ordinary telemetry, if the Superset forwards that variable to the cloud. They hold scores, capture times, ids of the score stream (topic and variable id), model names and the generated text; no image. The language model runs inside the container: prompts and answers never leave it. |
| **Network at run time** | newboot-mq (MQTT over mutual TLS) and the module twin endpoint. llama-server listens on 127.0.0.1:8081 inside the container only, runs with `--offline`, and has its web UI and slot monitoring off. Nothing is downloaded. |

## The incident rule

One state per score stream (the sending module's topic and the variable id; at most 32 streams):

- a **full window** of the last `window` scores, at least `minHits` of them `>= threshold`,
  **fires** an incident;
- an incident fires **once**; the stream **re-arms** when a full window has at most
  `rearmMaxHits` qualifying scores;
- within `cooldownSeconds` after a fire, a crossing is **suppressed**; it needs a re-arm and a new
  crossing to fire;
- scores are ordered by their **capture time**: older than `maxAgeSeconds`, more than
  `maxSkewSeconds` in the future, out of order or repeated, they are ignored;
- a **gap** of more than `gapSeconds` between two scores clears the window, but does not re-arm
  an active incident.

**State is in memory.** A restart starts every stream empty and armed, so an incident in progress
can fire again after a restart. Event ids are UUIDv5 of the stream and the firing score's capture
time: a replayed score, or the same scores after a restart, gives the same `eventId`, so the
receiving side can drop the duplicate.

## The report

One JSON object, keys sorted, ASCII only:

| Key | Content |
| --- | --- |
| `eventId` | UUIDv5 of the stream and `firedAt`. |
| `kind` | `corrosion_inspection_report`. |
| `firedAt`, `windowStart` | Capture times (epoch ms) of the firing score and of the window's oldest score. |
| `evidence` | The window's qualifying scores: `score` and `timestamp` (epoch ms). |
| `rule` | `window`, `minHits`, `threshold`, `cooldownSeconds` and the `hits` counted. |
| `stream` | The score stream: the sending module's topic and the variable id. |
| `visionModel` | Which model produced the scores (twin field, below). |
| `explanation` | Gemma's text (Observation, Assessment, Recommended checks), or `null` when the model failed. |
| `generator` | `model` (the GGUF file, revision and sha256), `runtime` (llama.cpp build), `seconds`, `completionTokens`, and `error` (an error type or HTTP status, else `null`). |
| `truncated` | `true` when the explanation (or, never with the bounds below, old evidence) was cut to fit. |
| `review` | Always `pending`: a person accepts or rejects the report. |

**Size bound:** a telemetry message is at most 8 KiB (the SDK drops larger received messages; the
cloud is expected to apply the same limit). The report is measured as it travels, a JSON string
inside the JSON message, and kept within 7 KiB, leaving 1 KiB for the rest of the message (a
variable id of up to 200 bytes, the name, the timestamp). An explanation that does not fit is cut
and ends with ` [truncated]`. With a window of at most 30 scores, the evidence always fits.

## Twin settings

Read from the module twin at start and again on every reload. Each field falls back to its
default on its own when missing or invalid; `window`, `minHits` and `rearmMaxHits` must also
agree (`rearmMaxHits < minHits <= window`), or all three fall back. The module logs the name of
each field that fell back.

| Field | Type | Default | Rule |
| --- | --- | --- | --- |
| `window` | integer | `10` | Scores in the window, 1 to 30. |
| `minHits` | integer | `5` | Qualifying scores that fire. |
| `threshold` | number | `0.85` | A score qualifies at or above it; above 0, at most 1. |
| `rearmMaxHits` | integer | `1` | At most this many qualifying scores in a full window re-arm. |
| `cooldownSeconds` | number | `60` | 0 to 86400. |
| `gapSeconds` | number | `30` | 0 to 86400. |
| `maxAgeSeconds` | number | `120` | 0 to 86400. |
| `maxSkewSeconds` | number | `5` | 0 to 86400. |
| `procedure` | string | an illustrative procedure | The site's maintenance procedure given to the model, at most 2000 characters. The default is marked as not approved site content. |
| `visionModel` | string | the sample classifier | What produced the scores, at most 200 characters, copied into each report and the prompt. |

The defaults follow Newboot-io/newboot-on-premise#1257; they are illustrative, to calibrate
against the model and the site.

## Variables

The superset assigns variable ids; the module picks its variable by its `name`.

| Name | Sent | Value |
| --- | --- | --- |
| `inspection_report` | Once per incident | The report above, as one string. |

Without an `inspection_report` variable in the twin, incidents are logged, and the model is not
called.

## Model, runtime and licences

- **Language model:** Gemma 3 4B instruction-tuned, `gemma-3-4b-it-Q4_K_M.gguf` from
  [`ggml-org/gemma-3-4b-it-GGUF`](https://huggingface.co/ggml-org/gemma-3-4b-it-GGUF), revision
  `d0976223747697cb51e056d85c532013931fe52e`, sha256
  `882e8d2db44dc554fb0ea5077cb7e4bc49e7342a1f0da57901c0802ea21a0863`, checked at build time
  (`ADD --checksum`).
- **Gemma licence:** **Gemma is provided under and subject to the Gemma Terms of Use found at
  [ai.google.dev/gemma/terms](https://ai.google.dev/gemma/terms).** Its use is also subject to the
  [Gemma Prohibited Use Policy](https://ai.google.dev/gemma/prohibited_use_policy). This image
  redistributes the model, unmodified, with that notice in `/models/NOTICE`
  ([GEMMA_NOTICE.txt](GEMMA_NOTICE.txt)). Whoever redistributes the image must pass these terms
  on.
- **Runtime:** llama.cpp build b11681, the project's `server-cuda` image (CUDA 12.8, Ubuntu
  24.04), pinned by digest `sha256:53bec65a6120e8ab8cb76af725c3b05a7f098b5308c96e5d9f8dad98f1f1f639`
  and used as the base image. llama.cpp is MIT-licensed; the CUDA libraries in the base image are
  under NVIDIA's CUDA licence.

**One container.** The module starts `llama-server` as its child process on 127.0.0.1:8081,
checks its `/health` every 2 s, restarts it when it exits (after 5 s, doubling to at most 60 s),
and stops it on shutdown. llama.cpp offloads as many layers to the GPU as fit (its default);
without a GPU it runs on the CPU. Reports are generated one at a time with temperature 0 and at
most 400 tokens.

**VRAM.** The context is fixed (4096 tokens, one slot) and all of Gemma's layers fit on an 8 GB
GPU, so its VRAM is fixed when the model loads and does not grow with use: **about 2.9 GiB**
(2949 MiB measured with this image's llama.cpp and model, all layers on the GPU). Time-slicing
does not isolate VRAM between the modules sharing a GPU; with corrosion-classifier (capped at
1 GiB, about 0.6 GiB used) both fit in the SE100's 8 GB RTX A1000.

## Deployment

The module needs the Superset's **GPU profile**: `runtimeClass` `nvidia`, one GPU, limits of 4
CPU and 8 GiB of memory, and the cache `emptyDir` named in `NEWBOOT_CACHE_DIR`. It uses no other
volume. The cache holds the CUDA kernel cache and the server's temporary files only; the model is
in the image. The root file system stays read-only, and the module runs as uid 10001.

## Secrets

None: its description declares no secret. The module still calls `check_secrets()` at start.

## Logs

Ids, counts and types, never scores, prompts or report text: the rule settings in use, each rule
decision that matters (fired with its event id and counts, re-armed, suppressed), a count of
ignored scores with the latest reason, each report's size and generation time, and the model's
error type when it fails. llama-server logs its own start-up and request lines to the same output
at its default verbosity, which does not include prompts or answers. Its start-up warning that no
API key is set is expected: it listens on 127.0.0.1 inside the container, which nothing else
reaches.

## Health and metrics

`/healthz` answers 200 while the process runs, also while the model loads. `/readyz` answers 200
once the SDK reports `is_connected()` and llama-server's `/health` answers 200 (the model is
loaded). `/metrics` answers the SDK's flow metrics: each score received counts as `receive` and
`process`, each sent report as `enqueue`. All three are on port 8080.

## Build

From the repository root:

```sh
docker build -f samples/inspection-report/Dockerfile -t inspection-report:dev .
```

The build needs ghcr.io, PyPI and Hugging Face; the image then runs offline. It is `linux/amd64`
and large (about 9.5 GB unpacked: about 7 GB of llama.cpp and CUDA libraries, 2.5 GB of model).

## Run

In a Superset cluster with a GPU node: add the image as a module with the GPU profile, give its
twin an `inspection_report` variable, and link corrosion-classifier's `corrosion_score` to it.

## Tests

`window_rule.py` (the rule: full window, threshold, cooldown, re-arm, gap, stale, future and
out-of-order scores, event ids, settings) and `reporting.py` (prompt, report, 8 KiB bound) are
pure and unit-tested with the SDK's tests; the server supervision and the module's wiring are
tested with stand-ins for the process and the model:

```sh
pip install -e ".[dev]"
pytest samples/inspection-report/tests
```
