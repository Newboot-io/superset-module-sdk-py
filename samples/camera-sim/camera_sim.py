"""camera-sim: plays public corrosion photos as a camera would, sending one JPEG frame at a time
over newboot-mq at the rate the module twin sets (1 to 5 frames per second). The frames and their
order are baked into the image (frames.json); nothing is downloaded at run time."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from playlist import (
    CLEAN,
    CONTENT_TYPE,
    CORRODED,
    LABELS,
    Manifest,
    Playlist,
    camera_variable_enabled,
    camera_variable_names,
    camera_variables,
    frame_error,
    next_due,
    parse_manifest,
    read_settings,
)

from superset_module_sdk import (
    METRICS_CONTENT_TYPE,
    FrameError,
    ModuleClient,
    ModuleTwin,
    SdkError,
)

FRAMES_DIR_ENV = "CAMERA_FRAMES_DIR"
DEFAULT_FRAMES_DIR = "/frames"
MANIFEST_FILE = "frames.json"
HEALTH_PORT = 8080
HEALTH_TIMEOUT_S = 5  # an idle client never holds a thread for long
HTTP_OK = 200
HTTP_UNAVAILABLE = 503
HEALTHZ = "/healthz"
METRICS = "/metrics"
READYZ = "/readyz"
LOG_EVERY = 500
RETRY_TWIN_AFTER_S = 3
SET_STREAM_COMMAND = "setStream"
ALL_STREAMS = "*"
DEFAULT_STREAM_LABEL = "default"

logging.basicConfig(format="%(message)s", level=logging.INFO, stream=sys.stderr)
log = logging.getLogger("camera-sim")


class FramesError(RuntimeError):
    """The baked frames are missing or altered; the message names the check."""


def load_frames(directory: str) -> tuple[Manifest, dict[str, bytes]]:
    """frames.json and every frame it lists, each checked again (size, JPEG, sha256)."""
    try:
        with open(os.path.join(directory, MANIFEST_FILE), encoding="utf-8") as file:
            manifest = parse_manifest(json.load(file))
        frames: dict[str, bytes] = {}
        for label in LABELS:
            for frame in manifest.frames[label]:
                with open(os.path.join(directory, frame.local_name), "rb") as file:
                    data = file.read(frame.size + 1)  # one byte more shows a larger file
                error = frame_error(data=data, expected=frame)
                if error is not None:
                    raise FramesError(f"baked frame refused: {error}")
                frames[frame.sha256] = data
    except (OSError, ValueError) as error:  # ManifestError is a ValueError
        raise FramesError(f"baked frames unusable: {type(error).__name__}") from None
    return manifest, frames


class CameraSim:
    """The module's state: one staggered playlist per linked camera stream and the frame rate."""

    def __init__(
        self, *, client: ModuleClient, frames: Mapping[str, bytes], manifest: Manifest
    ) -> None:
        self.client = client
        self.fps = read_settings({}).fps
        self.frames = frames
        self.lock = threading.Lock()
        self.manifest = manifest
        self.playlist = Playlist(manifest)
        self.streams: dict[str | None, Playlist] = {None: self.playlist}
        self.stream_names: dict[str | None, str] = {None: DEFAULT_STREAM_LABEL}
        self.disabled: set[str | None] = set()
        self.sent = 0

    def apply(self, twin: ModuleTwin) -> None:
        """Called with the twin at start and again on every reload."""
        settings = read_settings(twin)
        for field in settings.defaulted:
            log.warning("twin: %s missing or invalid, using the default", field)
        variables = camera_variables(twin)
        names = camera_variable_names(twin)
        enabled_flags = camera_variable_enabled(twin)
        with self.lock:
            self.fps = settings.fps
            if not variables:
                self.streams = {None: self.streams.get(None) or self.playlist}
                self.stream_names = {None: DEFAULT_STREAM_LABEL}
            else:
                count = len(variables)
                rebuilt: dict[str | None, Playlist] = {}
                for index, variable_id in enumerate(variables):
                    existing = self.streams.get(variable_id)
                    if existing is not None:
                        rebuilt[variable_id] = existing
                    else:
                        offset = (index * self.manifest.cycle) // count
                        rebuilt[variable_id] = Playlist(self.manifest, offset=offset)
                self.streams = rebuilt
                self.stream_names = {vid: names.get(vid, vid) for vid in variables}
            self.disabled &= set(self.streams)
            for vid, is_enabled in enabled_flags.items():
                if is_enabled:
                    self.disabled.discard(vid)
                else:
                    self.disabled.add(vid)
        if variables:
            log.info(
                "twin: %d frames per second across %d camera streams (%s)",
                settings.fps,
                len(variables),
                ", ".join(variables),
            )
        else:
            log.info("twin: %d frames per second", settings.fps)

    def set_stream(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Command `setStream`: enable or disable one stream (by variableId or name) or all."""
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        target = payload.get("stream")
        if target is not None and not isinstance(target, str):
            raise ValueError("stream must be a string")
        with self.lock:
            if target is None or target == "" or target == ALL_STREAMS:
                matched = list(self.streams)
            else:
                matched = [
                    vid
                    for vid in self.streams
                    if vid == target
                    or self.stream_names.get(vid) == target
                    or (vid is None and target == DEFAULT_STREAM_LABEL)
                ]
            if not matched:
                raise ValueError("unknown stream")
            for vid in matched:
                if enabled:
                    self.disabled.discard(vid)
                else:
                    self.disabled.add(vid)
            status = [
                {
                    "variableId": vid or DEFAULT_STREAM_LABEL,
                    "name": self.stream_names.get(vid, vid or DEFAULT_STREAM_LABEL),
                    "enabled": vid not in self.disabled,
                }
                for vid in self.streams
            ]
        state = "enabled" if enabled else "disabled"
        names_log = ", ".join(m or DEFAULT_STREAM_LABEL for m in matched)
        log.info("command setStream: %s (%s)", names_log, state)
        return {"streams": status}

    def interval_s(self) -> float:
        with self.lock:
            return 1.0 / self.fps

    def send_next(self) -> None:
        """Send each enabled stream's next frame, stamped now. Not connected, the frame is dropped
        (and counted as an enqueue error by the SDK): a camera does not wait."""
        with self.lock:
            batch = [
                (variable_id, playlist.next())
                for variable_id, playlist in self.streams.items()
                if variable_id not in self.disabled
            ]
        for variable_id, shot in batch:
            try:
                self.client.send_frame(
                    content_type=CONTENT_TYPE,
                    data=self.frames[shot.file.sha256],
                    variable_id=variable_id,
                )
            except FrameError as error:  # names the field, never the frame
                log.warning("frame not sent: %s", error)
                continue
            self.sent += 1
            if self.sent == 1 or self.sent % LOG_EVERY == 0:
                log.info(
                    "sent %d frames (stream %s in a %s stretch)",
                    self.sent,
                    variable_id or "default",
                    shot.label,
                )


def main() -> None:
    try:
        client = ModuleClient.from_env()
        client.check_secrets()  # the simulator declares none; a module that does stops here
        manifest, frames = load_frames(os.environ.get(FRAMES_DIR_ENV) or DEFAULT_FRAMES_DIR)
    except (SdkError, FramesError) as error:
        sys.exit(str(error))
    camera = CameraSim(client=client, frames=frames, manifest=manifest)
    log.info(
        "%d clean and %d corroded frames from %s@%s (%s), a %d-frame scenario",
        len(manifest.frames[CLEAN]),
        len(manifest.frames[CORRODED]),
        manifest.dataset.id,
        manifest.dataset.revision,
        manifest.dataset.license,
        manifest.cycle,
    )

    class Health(BaseHTTPRequestHandler):
        timeout = HEALTH_TIMEOUT_S

        def do_GET(self) -> None:  # noqa: N802 (http.server's name)
            if self.path == METRICS:  # the flow metrics the console reads
                body = client.metrics().encode()
                self.send_response(HTTP_OK)
                self.send_header("Content-Type", METRICS_CONTENT_TYPE)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            ok = self.path == HEALTHZ or (self.path == READYZ and client.is_connected())
            self.send_response(HTTP_OK if ok else HTTP_UNAVAILABLE)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    def load_twin() -> None:
        while True:
            try:
                camera.apply(client.get_twin())
                return
            except SdkError as error:
                log.error("twin: %s", error)
                time.sleep(RETRY_TWIN_AFTER_S)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(("", HEALTH_PORT), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client.on_twin_change(camera.apply)
    client.on_command(SET_STREAM_COMMAND, camera.set_stream)
    if client.config.twin is not None:
        threading.Thread(target=load_twin, daemon=True).start()
    else:
        log.info("no module twin: the default frame rate")
    client.connect()
    try:
        due = time.monotonic()
        while True:
            camera.send_next()
            due = next_due(
                interval_s=camera.interval_s(), now_s=time.monotonic(), previous_due_s=due
            )
            time.sleep(max(0.0, due - time.monotonic()))
    finally:
        client.close()


if __name__ == "__main__":
    main()
