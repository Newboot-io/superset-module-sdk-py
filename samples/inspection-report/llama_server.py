"""The language model: llama.cpp's server as a child process of the module, on the loopback
interface only, and the one call the module makes to it (OpenAI-compatible chat completion).

The module starts the server, checks its /health, restarts it with a growing delay when it
exits, and stops it on shutdown. Nothing outside the container can reach it."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from reporting import Generation

# The baked model and runtime (Dockerfile): provenance carried in every report.
LLAMA_SERVER_BINARY = "/app/llama-server"
MODEL_PATH = "/models/gemma-4-E4B-it-Q4_0.gguf"
LLM_MODEL = (
    "gemma-4-E4B-it Q4_0 GGUF (ggml-org/gemma-4-E4B-it-GGUF revision "
    "8903cb408c7df39cde2ed15fac397e6d7be92951, sha256 "
    "a555b900214b477d8880e7832e0b8925e139b0159640036b09fe472b6f2097f2)"
)
LLM_RUNTIME = "llama.cpp b12723 server (server-cuda image)"

LOOPBACK = "127.0.0.1"
SERVER_PORT = 8081  # the module's own port, 8080, serves /healthz, /readyz and /metrics
CONTEXT_TOKENS = 4096
SLOTS = 1  # one report at a time
HEALTH_PATH = "/health"
CHAT_PATH = "/v1/chat/completions"
HTTP_OK = 200
HEALTH_TIMEOUT_S = 2.0
CHAT_TIMEOUT_S = 120.0
SUPERVISE_EVERY_S = 2.0
RESTART_MIN_S = 5.0
RESTART_MAX_S = 60.0
RESTART_GROWTH = 2.0
STOP_TIMEOUT_S = 10.0
JSON_CONTENT_TYPE = "application/json"
POST = "POST"
SECONDS_DECIMALS = 2

# The writable places the server may use: the GPU profile's cache (an emptyDir), named in
# NEWBOOT_CACHE_DIR. The CUDA kernel cache and temporary files go there; the root file system is
# read-only.
CACHE_DIR_ENV = "NEWBOOT_CACHE_DIR"
CUDA_CACHE_ENV = "CUDA_CACHE_PATH"
TMPDIR_ENV = "TMPDIR"
CUDA_CACHE_SUBDIR = "cuda"
TMP_SUBDIR = "tmp"
# Environment the image sets for the base image's own entrypoint; the module passes explicit
# arguments instead, so these are removed from the server's environment.
SERVER_ENV_OVERRIDES = ("LLAMA_ARG_HOST", "LLAMA_ARG_PORT")

log = logging.getLogger("inspection-report")


class ModelError(RuntimeError):
    """The model did not answer usably; the message is a type or a status, never the prompt or
    the answer."""


def server_command(*, binary: str, model_path: str, port: int) -> list[str]:
    """llama-server on the loopback interface only, offline, without its web UI or slot
    monitoring, one slot."""
    return [
        binary,
        "--ctx-size",
        str(CONTEXT_TOKENS),
        "--host",
        LOOPBACK,
        "--model",
        model_path,
        "--no-slots",
        "--no-webui",
        "--offline",
        "--parallel",
        str(SLOTS),
        "--port",
        str(port),
        "--reasoning",
        "off",
    ]


def server_environment(*, base: Mapping[str, str], cache_dir: str | None) -> dict[str, str]:
    """The server's environment: the module's, without the base image's host and port, with the
    CUDA cache and temporary files in the cache directory when there is one."""
    environment = {key: value for key, value in base.items() if key not in SERVER_ENV_OVERRIDES}
    if cache_dir:
        environment[CUDA_CACHE_ENV] = os.path.join(cache_dir, CUDA_CACHE_SUBDIR)
        environment[TMPDIR_ENV] = os.path.join(cache_dir, TMP_SUBDIR)
    return environment


def restart_delay(failures: int) -> float:
    """5 s after the first exit, doubling, at most 60 s."""
    return float(min(RESTART_MAX_S, RESTART_MIN_S * RESTART_GROWTH ** max(0, failures - 1)))


def parse_completion(answer: object) -> tuple[str, int | None]:
    """(text, completion tokens) from a chat completion answer; ModelError when it holds none."""
    try:
        text = answer["choices"][0]["message"]["content"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        raise ModelError("answer has no message") from None
    if not isinstance(text, str) or not text.strip():
        raise ModelError("empty answer")
    usage = answer.get("usage") if isinstance(answer, dict) else None
    tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
    valid = isinstance(tokens, int) and not isinstance(tokens, bool)
    return text, tokens if valid else None


class LlamaServer:
    """Starts, watches and stops llama-server. `ready` is set while its /health answers 200."""

    def __init__(
        self,
        *,
        command: list[str],
        environment: Mapping[str, str],
        spawn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.command = command
        self.environment = dict(environment)
        self.failures = 0
        self.lock = threading.Lock()
        self.process: Any = None
        self.ready = threading.Event()
        self.restart_at = 0.0
        self.spawn = spawn
        self.stopping = False

    @property
    def base_url(self) -> str:
        return f"http://{LOOPBACK}:{SERVER_PORT}"

    def _start(self) -> None:
        log.info("llama-server: starting")
        # From its own folder: the llama.cpp image's binary finds its libraries there.
        self.process = self.spawn(
            self.command,
            cwd=os.path.dirname(self.command[0]),
            env=self.environment,
            stdin=subprocess.DEVNULL,
        )

    def check(self, now: float) -> None:
        """One supervision step: restart an exited server when its delay is over, else probe
        its health."""
        with self.lock:
            if self.stopping:
                return
            if self.process is None:
                if now >= self.restart_at:
                    self._start()
                return
            code = self.process.poll()
            if code is not None:
                self.ready.clear()
                self.failures += 1
                delay = restart_delay(self.failures)
                log.error("llama-server: exited with code %s, restart in %.0f s", code, delay)
                self.process = None
                self.restart_at = now + delay
                return
        if self.healthy():
            if not self.ready.is_set():
                log.info("llama-server: model loaded, ready")
            self.ready.set()
            self.failures = 0
        else:
            self.ready.clear()

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(
                self.base_url + HEALTH_PATH, timeout=HEALTH_TIMEOUT_S
            ) as answer:
                return bool(answer.status == HTTP_OK)
        except (OSError, ValueError):  # loading answers 503, an HTTPError (an OSError)
            return False

    def supervise(self) -> None:
        while not self.stopping:
            self.check(time.monotonic())
            time.sleep(SUPERVISE_EVERY_S)

    def stop(self) -> None:
        with self.lock:
            self.stopping = True
            process = self.process
        self.ready.clear()
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()

    def complete(
        self, *, max_tokens: int, messages: list[dict[str, str]], temperature: float
    ) -> Generation:
        """One chat completion. Failures are returned as Generation.error (a type or an HTTP
        status), never raised: the incident is reported either way."""
        body = json.dumps(
            {"max_tokens": max_tokens, "messages": messages, "temperature": temperature}
        ).encode()
        request = urllib.request.Request(
            self.base_url + CHAT_PATH,
            data=body,
            headers={"Content-Type": JSON_CONTENT_TYPE},
            method=POST,
        )
        started = time.monotonic()
        try:
            if not self.ready.is_set():
                raise ModelError("server not ready")
            with urllib.request.urlopen(request, timeout=CHAT_TIMEOUT_S) as answer:
                text, tokens = parse_completion(json.load(answer))
        except urllib.error.HTTPError as error:
            return self._failed(error=f"HTTP {error.code}", started=started)
        except ModelError as error:
            return self._failed(error=str(error), started=started)
        except (OSError, ValueError) as error:  # timeouts, refused connections, not JSON
            return self._failed(error=type(error).__name__, started=started)
        return Generation(
            completion_tokens=tokens,
            error=None,
            seconds=round(time.monotonic() - started, SECONDS_DECIMALS),
            text=text,
        )

    @staticmethod
    def _failed(*, error: str, started: float) -> Generation:
        return Generation(
            completion_tokens=None,
            error=error,
            seconds=round(time.monotonic() - started, SECONDS_DECIMALS),
            text=None,
        )


def create_cache_dirs(environment: Mapping[str, str]) -> None:
    """Create the CUDA cache and temporary directories the server's environment names."""
    for key in (CUDA_CACHE_ENV, TMPDIR_ENV):
        if key in environment:
            os.makedirs(environment[key], exist_ok=True)
