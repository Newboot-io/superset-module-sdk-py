"""corrosion-classifier: receives camera frames from a linked module over newboot-mq, scores each
one for corrosion with a zero-shot image model on the GPU (or the CPU), and sends the score as
`corrosion_score`, stamped with the frame's capture time."""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol

from scoring import (
    EvidenceGate,
    MultiStreamLatestSlot,
    StreamRouter,
    evidence_config,
    evidence_file_name,
    score_variables,
)

from superset_module_sdk import (
    METRICS_CONTENT_TYPE,
    Frame,
    ModuleClient,
    ModuleTwin,
    SdkError,
)

HEALTH_PORT = 8080
HEALTH_TIMEOUT_S = 5  # an idle client never holds a thread for long
HTTP_OK = 200
HTTP_UNAVAILABLE = 503
HEALTHZ = "/healthz"
METRICS = "/metrics"
READYZ = "/readyz"
LOG_EVERY = 100
RETRY_TWIN_AFTER_S = 3
WAIT_FOR_FRAME_S = 1.0
IDLE_SLEEP_S = 60

logging.basicConfig(format="%(message)s", level=logging.INFO, stream=sys.stderr)
log = logging.getLogger("corrosion-classifier")


class Scorer(Protocol):
    def score(self, image_bytes: bytes) -> float: ...


STREAM_SEPARATOR = "|"


def frame_stream_key(frame: Frame) -> str:
    """Stable identity of one camera stream: its topic plus optional variableId."""
    if frame.variable_id:
        return STREAM_SEPARATOR.join((frame.topic, frame.variable_id))
    return frame.topic


class Classifier:
    """The module's state: per-stream latest unscored frames and strict 1-to-1 stream-to-variable
    routing."""

    def __init__(self, *, client: ModuleClient, scorer: Scorer) -> None:
        self.client = client
        self.dropped = 0
        self.evidence = EvidenceGate()
        self.evidence_sent = 0
        self.failed = 0
        self.lock = threading.Lock()
        self.router = StreamRouter()
        self.scored = 0
        self.scorer = scorer
        self.slot: MultiStreamLatestSlot[Frame] = MultiStreamLatestSlot()
        self.variable: str | None = None

    def apply(self, twin: ModuleTwin) -> None:
        """Called with the twin at start and again on every reload."""
        variables = score_variables(twin)
        ev_cfg = evidence_config(twin)
        with self.lock:
            was_enabled = self.evidence.config.enabled
            self.router.update(variables)
            self.variable = variables[0].id if variables else None
            self.evidence.configure(ev_cfg)
            self.evidence.retain(self.router.active_streams())
        if not variables:
            log.warning("twin: no corrosion_score variable: frames are not scored")
        else:
            desc = ", ".join(f"{item.name}={item.id}" for item in variables)
            log.info("twin: sending corrosion scores to %d variable(s) (%s)", len(variables), desc)
        if ev_cfg.enabled:
            log.info(
                "twin: evidence frame export enabled (threshold=%.4f, rearm=%.4f)",
                ev_cfg.threshold,
                ev_cfg.rearm_threshold,
            )
        elif was_enabled:
            log.info("twin: evidence frame export disabled")

    def on_frame(self, frame: Frame) -> None:
        """MQTT thread: keep the latest frame per stream; the inference thread scores fairly."""
        self.slot.put(frame_stream_key(frame), frame)

    def score_next(self, timeout_s: float) -> None:
        """Inference thread: score the next stream's latest frame and send its score."""
        taken = self.slot.take(timeout_s)
        if taken is None:
            return
        frame = taken.item
        stream = frame_stream_key(frame)
        with self.lock:
            target = self.router.resolve(stream)
        self.dropped += taken.dropped
        if target is None:
            return
        try:
            score = self.scorer.score(frame.data)
            self.client.send_telemetry(target.id, score, timestamp=frame.timestamp)
        # A bad image (Pillow's errors, a decompression bomb), an inference error or a refused
        # value: one frame is lost, the thread goes on. The type is logged, never the frame.
        except Exception as error:
            self.failed += 1
            log.warning("frame not scored: %s", type(error).__name__)
            return
        self.scored += 1
        with self.lock:
            emit_evidence = self.router.is_bound(stream) and self.evidence.should_emit(
                stream, score
            )
            seq = self.evidence_sent + 1
        if emit_evidence:
            name = evidence_file_name(
                target.name, frame.timestamp, frame.content_type, seq=seq
            )
            try:
                sent = self.client.send_file(
                    name=name,
                    data=frame.data,
                    content_type=frame.content_type,
                )
            except Exception as error:
                log.warning("evidence frame not sent: %s", type(error).__name__)
            else:
                if sent:
                    with self.lock:
                        if self.router.is_bound(stream):
                            self.evidence.mark_emitted(stream)
                    self.evidence_sent += 1
                    log.info(
                        "evidence frame sent: %s (score=%.4f, total=%d)",
                        name,
                        score,
                        self.evidence_sent,
                    )
                else:
                    log.warning("evidence frame not sent: publish refused or disconnected")
        if self.scored == 1 or self.scored % LOG_EVERY == 0:
            log.info(
                "scored %d frames (latest %s -> %s; %d replaced while busy, %d failed)",
                self.scored,
                stream,
                target.name,
                self.dropped,
                self.failed,
            )

    def run(self) -> None:
        while True:
            self.score_next(WAIT_FOR_FRAME_S)


def main() -> None:
    try:
        client = ModuleClient.from_env()
        client.check_secrets()  # the classifier declares none; a module that does stops here
    except SdkError as error:
        sys.exit(str(error))
    ready = threading.Event()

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
            ok = self.path == HEALTHZ or (
                self.path == READYZ and ready.is_set() and client.is_connected()
            )
            self.send_response(HTTP_OK if ok else HTTP_UNAVAILABLE)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(("", HEALTH_PORT), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # Imported here: numpy and onnxruntime are in the image, not in the SDK's test environment.
    from onnx_model import BakedModel, ModelError

    try:
        model = BakedModel.load()
    except ModelError as error:
        sys.exit(str(error))
    log.info("model: %s", model.placement.describe())
    classifier = Classifier(client=client, scorer=model)

    def load_twin() -> None:
        while True:
            try:
                classifier.apply(client.get_twin())
                return
            except SdkError as error:
                log.error("twin: %s", error)
                time.sleep(RETRY_TWIN_AFTER_S)

    client.on_twin_change(classifier.apply)
    client.on_frame(classifier.on_frame)
    if client.config.twin is not None:
        threading.Thread(target=load_twin, daemon=True).start()
    else:
        log.info("no module twin: no variable to send")
    threading.Thread(target=classifier.run, daemon=True).start()
    ready.set()
    client.connect()
    try:
        while True:
            time.sleep(IDLE_SLEEP_S)
    finally:
        client.close()


if __name__ == "__main__":
    main()
