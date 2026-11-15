from __future__ import annotations

import os
from typing import Any

import pytest
from llama_server import (
    CUDA_CACHE_ENV,
    LOOPBACK,
    RESTART_MAX_S,
    RESTART_MIN_S,
    SERVER_ENV_OVERRIDES,
    SERVER_PORT,
    TMPDIR_ENV,
    LlamaServer,
    ModelError,
    create_cache_dirs,
    parse_completion,
    restart_delay,
    server_command,
    server_environment,
)

BINARY = "/app/llama-server"
MODEL = "/models/model.gguf"
CACHE = "/var/cache/newboot"
TEXT = "Observation: rust."
TOKENS = 12
EXIT_CODE = 139
TWO_STARTS = 2
MANY_FAILURES = 10


def test_server_command_listens_on_loopback_only_and_offline() -> None:
    command = server_command(binary=BINARY, model_path=MODEL, port=SERVER_PORT)
    assert command[0] == BINARY
    assert command[command.index("--host") + 1] == LOOPBACK
    assert command[command.index("--port") + 1] == str(SERVER_PORT)
    assert command[command.index("--model") + 1] == MODEL
    assert {"--offline", "--no-webui", "--no-slots"} <= set(command)


def test_server_environment() -> None:
    base = {"PATH": "/usr/bin", **dict.fromkeys(SERVER_ENV_OVERRIDES, "x")}
    environment = server_environment(base=base, cache_dir=CACHE)
    assert not set(SERVER_ENV_OVERRIDES) & set(environment)
    assert environment["PATH"] == base["PATH"]
    assert environment[CUDA_CACHE_ENV].startswith(CACHE + os.sep)
    assert environment[TMPDIR_ENV].startswith(CACHE + os.sep)
    assert CUDA_CACHE_ENV not in server_environment(base=base, cache_dir=None)


def test_create_cache_dirs(tmp_path: Any) -> None:
    environment = server_environment(base={}, cache_dir=str(tmp_path))
    create_cache_dirs(environment)
    assert os.path.isdir(environment[CUDA_CACHE_ENV])
    assert os.path.isdir(environment[TMPDIR_ENV])


def test_restart_delay_grows_and_is_bounded() -> None:
    assert restart_delay(1) == RESTART_MIN_S
    assert restart_delay(TWO_STARTS) == RESTART_MIN_S * TWO_STARTS
    assert restart_delay(MANY_FAILURES) == RESTART_MAX_S


def test_parse_completion() -> None:
    answer = {
        "choices": [{"message": {"content": TEXT}}],
        "usage": {"completion_tokens": TOKENS},
    }
    assert parse_completion(answer) == (TEXT, TOKENS)
    assert parse_completion({"choices": [{"message": {"content": TEXT}}]}) == (TEXT, None)


@pytest.mark.parametrize(
    "answer",
    [{}, {"choices": []}, {"choices": [{"message": {"content": "  "}}]}, [], None, "text"],
)
def test_parse_completion_refuses_answers_without_text(answer: object) -> None:
    with pytest.raises(ModelError):
        parse_completion(answer)


class FakeProcess:
    def __init__(self) -> None:
        self.code: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.code

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float) -> int:
        return 0


class FakeSpawn:
    def __init__(self) -> None:
        self.options: list[dict[str, Any]] = []
        self.processes: list[FakeProcess] = []

    def __call__(self, command: list[str], **options: Any) -> FakeProcess:
        process = FakeProcess()
        self.options.append(options)
        self.processes.append(process)
        return process


def server(*, healthy: bool, spawn: FakeSpawn) -> LlamaServer:
    llama = LlamaServer(command=[BINARY], environment={}, spawn=spawn)
    llama.healthy = lambda: healthy  # type: ignore[method-assign]
    return llama


def test_supervision_starts_marks_ready_and_restarts_after_a_delay() -> None:
    spawn = FakeSpawn()
    llama = server(healthy=True, spawn=spawn)
    llama.check(now=0.0)  # starts
    assert spawn.options[0]["cwd"] == os.path.dirname(BINARY)  # where its libraries are
    llama.check(now=0.0)  # healthy
    assert llama.ready.is_set()
    spawn.processes[0].code = EXIT_CODE
    llama.check(now=0.0)  # exited
    assert not llama.ready.is_set()
    llama.check(now=RESTART_MIN_S / TWO_STARTS)  # still waiting
    assert len(spawn.processes) == 1
    llama.check(now=RESTART_MIN_S)
    assert len(spawn.processes) == TWO_STARTS


def test_not_ready_while_loading_and_stop_terminates() -> None:
    spawn = FakeSpawn()
    llama = server(healthy=False, spawn=spawn)
    llama.check(now=0.0)
    llama.check(now=0.0)
    assert not llama.ready.is_set()
    llama.stop()
    assert spawn.processes[0].terminated
    llama.check(now=RESTART_MAX_S)  # stopped: never started again
    assert len(spawn.processes) == 1


def test_complete_reports_a_server_not_ready_as_an_error() -> None:
    llama = server(healthy=False, spawn=FakeSpawn())
    generation = llama.complete(max_tokens=1, messages=[], temperature=0)
    assert generation.text is None
    assert generation.error == "server not ready"
