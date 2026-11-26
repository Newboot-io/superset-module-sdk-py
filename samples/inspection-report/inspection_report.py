"""inspection-report: receives corrosion scores from a linked module over newboot-mq (never
frames), runs the deterministic incident rule, and only when it fires asks Gemma, running on the
device's GPU through llama.cpp, to explain the measured evidence. It sends the report as one
string value, `inspection_report`."""

from __future__ import annotations

import logging
import os
import queue
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol

from llama_server import (
    CACHE_DIR_ENV,
    LLAMA_SERVER_BINARY,
    LLM_MODEL,
    LLM_RUNTIME,
    MODEL_PATH,
    SERVER_PORT,
    LlamaServer,
    create_cache_dirs,
    server_command,
    server_environment,
)
from reporting import (
    MAX_TOKENS,
    REPORT_NAME,
    TEMPERATURE,
    Generation,
    Provenance,
    ReportSettings,
    bounded_report,
    chat_messages,
    read_report_settings,
)
from window_rule import (
    SCORE_PREFIX,
    Decision,
    Incident,
    Rules,
    StreamState,
    observe,
    read_settings,
    score_sample,
)

from superset_module_sdk import (
    METRICS_CONTENT_TYPE,
    ModuleClient,
    ModuleTwin,
    SdkError,
    Telemetry,
    TelemetryError,
)

HEALTH_PORT = 8080
HEALTH_TIMEOUT_S = 5  # an idle client never holds a thread for long
HTTP_OK = 200
HTTP_UNAVAILABLE = 503
HEALTHZ = "/healthz"
METRICS = "/metrics"
READYZ = "/readyz"
RETRY_TWIN_AFTER_S = 3
WAIT_FOR_INCIDENT_S = 1.0
IDLE_SLEEP_S = 60
LOG_IGNORED_EVERY = 100
MS_PER_S = 1000
# Memory bounds: score streams followed (one per linked variable) and incidents waiting for the
# model. Beyond them, a new stream is ignored and an incident is reported without waiting.
MAX_STREAMS = 32
MAX_PENDING_INCIDENTS = 4
STREAM_SEPARATOR = "|"
# The twin's variables: an object of variable id to variable, each with its `name`.
VARIABLES_KEY = "variables"
NAME_KEY = "name"
BUSY = "model busy"  # Generation.error of an incident reported without waiting for the model
STREAM_LIMIT = "stream limit"

logging.basicConfig(format="%(message)s", level=logging.INFO, stream=sys.stderr)
log = logging.getLogger("inspection-report")


class Explainer(Protocol):
    def complete(
        self, *, max_tokens: int, messages: list[dict[str, str]], temperature: float
    ) -> Generation: ...


def now_ms() -> int:
    return int(time.time() * MS_PER_S)


REPORT_PREFIX = f"{REPORT_NAME}_"


class ReportRouter:
    """Strict 1-to-1 mapping from score streams to `inspection_report` / `inspection_report_*`
    output variables. Prefers matching name suffix (e.g. `corrosion_score_1` ->
    `inspection_report_1`), otherwise binds deterministically to the first unbound report
    variable."""

    def __init__(self) -> None:
        self._outputs: tuple[tuple[str, str], ...] = ()  # (variable_id, name)
        self._bindings: dict[str, str] = {}

    def update(self, outputs: tuple[tuple[str, str], ...]) -> None:
        self._outputs = outputs
        valid_ids = {variable_id for variable_id, _ in outputs}
        self._bindings = {
            stream: variable_id
            for stream, variable_id in self._bindings.items()
            if variable_id in valid_ids
        }

    def resolve(self, *, score_name: str | None, stream: str) -> str | None:
        existing = self._bindings.get(stream)
        if existing is not None:
            return existing
        taken = set(self._bindings.values())
        if score_name is not None and score_name.startswith(SCORE_PREFIX):
            expected = f"{REPORT_PREFIX}{score_name[len(SCORE_PREFIX) :]}"
            for variable_id, name in self._outputs:
                if name == expected and variable_id not in taken:
                    self._bindings[stream] = variable_id
                    return variable_id
        for variable_id, _ in self._outputs:
            if variable_id not in taken:
                self._bindings[stream] = variable_id
                return variable_id
        return None


class Inspector:
    """The module's state: the rule's state per score stream, the twin settings, 1-to-1 report
    routing, and the incidents waiting for the model."""

    def __init__(self, *, client: ModuleClient, explainer: Explainer) -> None:
        self.client = client
        self.explainer = explainer
        self.ignored = 0
        self.lock = threading.Lock()
        self.pending: queue.Queue[tuple[Incident, str | None]] = queue.Queue(
            maxsize=MAX_PENDING_INCIDENTS
        )
        self.report_router = ReportRouter()
        self.report_settings = read_report_settings({})
        self.report_variable: str | None = None
        self.rules = Rules()
        self.streams: dict[str, StreamState] = {}

    def apply(self, twin: ModuleTwin) -> None:
        """Called with the twin at start and again on every reload."""
        settings = read_settings(twin)
        report_settings = read_report_settings(twin)
        for field in (*settings.defaulted, *report_settings.defaulted):
            log.info("twin: %s missing or invalid, using the default", field)
        variables = report_variables(twin)
        with self.lock:
            self.report_settings = report_settings
            self.report_router.update(variables)
            self.report_variable = variables[0][0] if variables else None
            self.rules = settings.rules
        rules = settings.rules
        log.info(
            "twin: %d of %d scores >= %s fire, re-arm at <= %d, cooldown %s s, gap %s s",
            rules.min_hits,
            rules.window,
            rules.threshold,
            rules.rearm_max_hits,
            rules.cooldown_s,
            rules.gap_s,
        )
        if not variables:
            log.warning("twin: no inspection_report variable: incidents are logged, not reported")
        else:
            desc = ", ".join(f"{name}={vid}" for vid, name in variables)
            log.info(
                "twin: sending inspection reports to %d variable(s) (%s)", len(variables), desc
            )

    def on_telemetry(self, telemetry: Telemetry) -> None:
        """MQTT thread: one score through the rule; a fired incident waits for the model."""
        received = now_ms()
        sample = score_sample(
            name=telemetry.name,
            timestamp_ms=received if telemetry.timestamp is None else telemetry.timestamp,
            value=telemetry.value,
        )
        if sample is None:
            return
        stream = STREAM_SEPARATOR.join((telemetry.topic, telemetry.variable_id))
        with self.lock:
            state = self.streams.get(stream)
            if state is None:
                if len(self.streams) >= MAX_STREAMS:
                    self._ignored(STREAM_LIMIT)
                    return
                state = StreamState()
            outcome = observe(
                now_ms=received, rules=self.rules, sample=sample, state=state, stream=stream
            )
            self.streams[stream] = outcome.state
        decision = outcome.decision
        if decision in (Decision.STALE, Decision.FUTURE, Decision.OUT_OF_ORDER):
            self._ignored(decision.value)
        elif decision in (Decision.REARMED, Decision.SUPPRESSED):
            log.info("rule: %s on %s", decision.value, telemetry.variable_id)
        elif outcome.incident is not None:
            incident = outcome.incident
            log.info(
                "rule: fired on %s, incident %s (%d of %d)",
                telemetry.variable_id,
                incident.event_id,
                len(incident.evidence),
                incident.window_size,
            )
            try:
                self.pending.put_nowait((incident, telemetry.name))
            except queue.Full:
                log.warning(
                    "incident %s: model busy, reported without explanation", incident.event_id
                )
                self.send(
                    generation=busy_generation(),
                    incident=incident,
                    score_name=telemetry.name,
                )

    def _ignored(self, reason: str) -> None:
        self.ignored += 1
        if self.ignored == 1 or self.ignored % LOG_IGNORED_EVERY == 0:
            log.info("rule: %d scores ignored (latest: %s)", self.ignored, reason)

    def report_next(self, timeout_s: float) -> None:
        """Report thread: explain the next incident, if any, and send the report."""
        try:
            incident, score_name = self.pending.get(timeout=timeout_s)
        except queue.Empty:
            return
        with self.lock:
            settings = self.report_settings
            variable = self.report_router.resolve(score_name=score_name, stream=incident.stream)
        if variable is None:
            return  # logged when the twin was applied: no model call for a report not sent
        generation = self.explainer.complete(
            max_tokens=MAX_TOKENS,
            messages=chat_messages(
                incident=incident,
                procedure=settings.procedure,
                vision_model=settings.vision_model,
            ),
            temperature=TEMPERATURE,
        )
        if generation.error is not None:
            log.warning("incident %s: model failed (%s)", incident.event_id, generation.error)
        self.send(generation=generation, incident=incident, score_name=score_name)

    def send(
        self, *, generation: Generation, incident: Incident, score_name: str | None = None
    ) -> None:
        with self.lock:
            settings: ReportSettings = self.report_settings
            variable = self.report_router.resolve(score_name=score_name, stream=incident.stream)
        if variable is None:
            return
        report = bounded_report(
            generation=generation,
            incident=incident,
            provenance=Provenance(
                llm_model=LLM_MODEL, llm_runtime=LLM_RUNTIME, vision_model=settings.vision_model
            ),
        )
        try:
            sent = self.client.send_telemetry(variable, report)
        except TelemetryError as error:  # names the field, never the value
            log.error("incident %s: report refused: %s", incident.event_id, error)
            return
        file_sent = False
        if sent and hasattr(self.client, "send_file"):
            try:
                file_sent = self.client.send_file(
                    name=f"{incident.event_id}.json",
                    data=report.encode("utf-8"),
                    content_type="application/json",
                )
            except SdkError as error:
                log.warning("incident %s: file publish refused: %s", incident.event_id, error)
        log.info(
            "incident %s: report of %d bytes %s in %.1f s (to %s, file=%s)",
            incident.event_id,
            len(report),
            "sent" if sent else "dropped (not connected)",
            generation.seconds,
            variable,
            "sent" if file_sent else "skipped",
        )

    def run(self) -> None:
        while True:
            self.report_next(WAIT_FOR_INCIDENT_S)


def is_report_name(name: object) -> bool:
    return isinstance(name, str) and (name == REPORT_NAME or name.startswith(REPORT_PREFIX))


def report_variables(twin: ModuleTwin) -> tuple[tuple[str, str], ...]:
    """All `inspection_report` / `inspection_report_*` variables in the twin, sorted by
    (name, id) for deterministic 1-to-1 stream binding."""
    variables = twin.get(VARIABLES_KEY)
    if not isinstance(variables, dict):
        return ()
    found: list[tuple[str, str]] = []
    for variable_id, variable in variables.items():
        if not isinstance(variable, dict):
            continue
        name = variable.get(NAME_KEY)
        if is_report_name(name):
            assert isinstance(name, str)
            found.append((str(variable_id), name))
    found.sort(key=lambda item: (item[1], item[0]))
    return tuple(found[:MAX_STREAMS])


def report_variable(twin: ModuleTwin) -> str | None:
    """The id of the first `inspection_report` variable in the twin, or None."""
    variables = report_variables(twin)
    return variables[0][0] if variables else None


def busy_generation() -> Generation:
    return Generation(completion_tokens=None, error=BUSY, seconds=0.0, text=None)


def main() -> None:
    try:
        client = ModuleClient.from_env()
        client.check_secrets()  # the module declares none; a module that does stops here
    except SdkError as error:
        sys.exit(str(error))
    environment = server_environment(base=os.environ, cache_dir=os.environ.get(CACHE_DIR_ENV))
    try:
        create_cache_dirs(environment)
    except OSError as error:
        sys.exit(f"cache directory: {type(error).__name__}")
    llama = LlamaServer(
        command=server_command(binary=LLAMA_SERVER_BINARY, model_path=MODEL_PATH, port=SERVER_PORT),
        environment=environment,
    )
    inspector = Inspector(client=client, explainer=llama)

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
            ready = client.is_connected() and llama.ready.is_set()
            ok = self.path == HEALTHZ or (self.path == READYZ and ready)
            self.send_response(HTTP_OK if ok else HTTP_UNAVAILABLE)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    def load_twin() -> None:
        while True:
            try:
                inspector.apply(client.get_twin())
                return
            except SdkError as error:
                log.error("twin: %s", error)
                time.sleep(RETRY_TWIN_AFTER_S)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = ThreadingHTTPServer(("", HEALTH_PORT), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=llama.supervise, daemon=True).start()
    client.on_twin_change(inspector.apply)
    client.on_telemetry(inspector.on_telemetry)
    if client.config.twin is not None:
        threading.Thread(target=load_twin, daemon=True).start()
    else:
        log.info("no module twin: default rule, no variable to send")
    threading.Thread(target=inspector.run, daemon=True).start()
    client.connect()
    try:
        while True:
            time.sleep(IDLE_SLEEP_S)
    finally:
        client.close()
        llama.stop()


if __name__ == "__main__":
    main()
