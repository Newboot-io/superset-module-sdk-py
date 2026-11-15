"""Build step, run once in the image's builder stage: downloads the frames frames.json pins from
the dataset's pinned revision on Hugging Face and checks each one (size, JPEG, sha256). Any
mismatch fails the build. The module itself never downloads anything.

Usage: python fetch_frames.py MANIFEST OUT_DIR"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

from playlist import LABELS, frame_error, parse_manifest

DATASET_URL = "https://huggingface.co/datasets/{id}/resolve/{revision}/{path}"
TIMEOUT_S = 60
USAGE = "usage: fetch_frames.py MANIFEST OUT_DIR"
ARGUMENT_COUNT = 3


def main() -> None:
    if len(sys.argv) != ARGUMENT_COUNT:
        sys.exit(USAGE)
    manifest_path, out = sys.argv[1:]
    with open(manifest_path, encoding="utf-8") as file:
        manifest = parse_manifest(json.load(file))
    os.makedirs(out, exist_ok=True)
    count = 0
    for label in LABELS:
        for frame in manifest.frames[label]:
            url = DATASET_URL.format(
                id=manifest.dataset.id, path=frame.path, revision=manifest.dataset.revision
            )
            with urllib.request.urlopen(url, timeout=TIMEOUT_S) as answer:
                data = answer.read(frame.size + 1)  # one byte more shows a larger file
            error = frame_error(data=data, expected=frame)
            if error is not None:
                sys.exit(f"{frame.path}: {error}")
            with open(os.path.join(out, frame.local_name), "wb") as file:
                file.write(data)
            count += 1
    print(f"{count} frames fetched and checked", flush=True)


if __name__ == "__main__":
    main()
