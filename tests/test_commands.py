"""The module's own commands (on_command): registration, answers, errors, the in-flight bound."""

from __future__ import annotations

import threading
import time
from typing import Any, cast

import paho.mqtt.client as mqtt
import pytest
from test_client import COMMANDS, REPLIES, SCOPE, FakeMqtt, command

import superset_module_sdk.client as client_module
from superset_module_sdk import Command, CommandError, ModuleClient, ModuleConfig
from superset_module_sdk.client import MAX_COMMANDS_IN_FLIGHT
from superset_module_sdk.messages import MAX_MESSAGE_BYTES


@pytest.fixture
def fake() -> FakeMqtt:
    return FakeMqtt()


@pytest.fixture
def sdk(
    raw_config: dict[str, Any], fake: FakeMqtt, monkeypatch: pytest.MonkeyPatch
) -> ModuleClient:
    # Handlers run inline so the test sees their reply at once.
    monkeypatch.setattr(client_module, "_start_thread", lambda target: target())
    client = ModuleClient(ModuleConfig.parse(raw_config), cast(mqtt.Client, fake))
    client._subscribed = True  # connected and subscribed, as after a CONNACK and SUBACK
    return client


def ask(
    sdk: ModuleClient, name: str, correlation_id: str, payload: Any = None, **override: Any
) -> None:
    sdk._handle(
        f"{COMMANDS}/unicast/{name}", command(name, correlation_id, payload, **override), False
    )


def answers(fake: FakeMqtt) -> list[dict[str, Any]]:
    return [published[1] for published in fake.published]


def test_answers_with_the_handler_result(sdk: ModuleClient, fake: FakeMqtt) -> None:
    seen: list[Command] = []

    def status(request: Command) -> dict[str, Any]:
        seen.append(request)
        return {"state": "running", "framesPublished": 12}

    sdk.on_command("getStatus", status)
    ask(sdk, "getStatus", "s-1", {"verbose": True})
    assert fake.published == [
        (
            f"{REPLIES}/s-1",
            {
                "correlationId": "s-1",
                "result": {"state": "running", "framesPublished": 12},
                "target": SCOPE,
            },
            0,
            False,
        )
    ]
    assert (seen[0].name, seen[0].correlation_id, seen[0].payload) == (
        "getStatus",
        "s-1",
        {"verbose": True},
    )


@pytest.mark.parametrize("result", [[1, 2], "text", 0, False])
def test_any_json_value_is_a_result(sdk: ModuleClient, fake: FakeMqtt, result: Any) -> None:
    sdk.on_command("get", lambda _request: result)
    ask(sdk, "get", "g")
    assert answers(fake) == [{"correlationId": "g", "result": result, "target": SCOPE}]


def test_none_answers_an_empty_result(sdk: ModuleClient, fake: FakeMqtt) -> None:
    sdk.on_command("restart", lambda _request: None)
    ask(sdk, "restart", "r")
    assert answers(fake)[0]["result"] == {}


@pytest.mark.parametrize("code", ["camera_offline", "camera-offline", "A1", "x" * 64])
def test_a_command_error_answers_its_code(sdk: ModuleClient, fake: FakeMqtt, code: str) -> None:
    def offline(_request: Command) -> None:
        raise CommandError(code)

    sdk.on_command("getStatus", offline)
    ask(sdk, "getStatus", "c")
    assert answers(fake) == [{"correlationId": "c", "error": code, "target": SCOPE}]


@pytest.mark.parametrize("message", ["", "has space", "x" * 65, "a/b", "é"])
def test_a_command_error_that_is_no_code_answers_command_failed(
    sdk: ModuleClient, fake: FakeMqtt, caplog: pytest.LogCaptureFixture, message: str
) -> None:
    def refuse(_request: Command) -> None:
        raise CommandError(message)

    sdk.on_command("getStatus", refuse)
    ask(sdk, "getStatus", "c")
    assert answers(fake)[0]["error"] == "command_failed"
    assert caplog.messages == ["command getStatus: its CommandError holds no valid code"]


def test_a_command_error_whose_message_cannot_be_read(sdk: ModuleClient, fake: FakeMqtt) -> None:
    class Unreadable(CommandError):
        def __str__(self) -> str:
            raise KeyError("secret=hunter2")

    def refuse(_request: Command) -> None:
        raise Unreadable()

    sdk.on_command("getStatus", refuse)
    ask(sdk, "getStatus", "u")
    assert answers(fake)[0]["error"] == "command_failed"


@pytest.mark.parametrize("raised", [SystemExit(1), KeyboardInterrupt(), GeneratorExit()])
def test_any_base_exception_answers_command_failed(
    sdk: ModuleClient, fake: FakeMqtt, raised: BaseException
) -> None:
    def leave(_request: Command) -> None:
        raise raised

    sdk.on_command("leave", leave)
    ask(sdk, "leave", "l")
    assert answers(fake)[0]["error"] == "command_failed"
    assert sdk._commands_in_flight.acquire(blocking=False)


def test_a_failing_handler_answers_command_failed_and_logs_its_type_only(
    sdk: ModuleClient, fake: FakeMqtt, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_request: Command) -> None:
        raise RuntimeError("password=hunter2")

    sdk.on_command("getStatus", broken)
    ask(sdk, "getStatus", "b")
    assert answers(fake)[0]["error"] == "command_failed"
    assert caplog.messages == ["command getStatus handler failed: RuntimeError"]
    assert "hunter2" not in caplog.text


class LeakyDict(dict):  # type: ignore[type-arg]
    def items(self) -> Any:
        raise KeyError("secret=hunter2")

    def __iter__(self) -> Any:
        raise KeyError("secret=hunter2")


def nested(depth: int) -> Any:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    "result",
    [
        float("nan"),
        float("inf"),
        10**400,
        "\ud800",
        {"k": "\udcff"},
        {"\ud800": 1},
        {1: "a"},
        {"set": {1}},
        object(),
        nested(66),
        b"bytes",
    ],
)
def test_a_result_that_is_no_portable_json_answers_command_failed(
    sdk: ModuleClient, fake: FakeMqtt, result: Any
) -> None:
    sdk.on_command("get", lambda _request: result)
    ask(sdk, "get", "j")
    assert answers(fake)[0]["error"] == "command_failed"


def test_a_dict_subclass_is_copied_without_calling_its_methods(
    sdk: ModuleClient, fake: FakeMqtt, capsys: pytest.CaptureFixture[str]
) -> None:
    leaky = LeakyDict(state="running")
    sdk.on_command("get", lambda _request: leaky)
    ask(sdk, "get", "leaky")
    assert answers(fake)[0]["result"] == {"state": "running"}
    assert "hunter2" not in capsys.readouterr().err


def test_an_int_subclass_is_copied_without_its_float(
    sdk: ModuleClient, fake: FakeMqtt, capsys: pytest.CaptureFixture[str]
) -> None:
    class LeakyInt(int):
        def __float__(self) -> float:
            raise KeyError("secret=hunter2")

    sdk.on_command("int", lambda _request: {"n": LeakyInt(3)})
    ask(sdk, "int", "i")
    assert answers(fake)[0]["result"] == {"n": 3}
    assert "hunter2" not in capsys.readouterr().err


def test_a_result_that_fails_while_copied_answers_command_failed(
    sdk: ModuleClient,
    fake: FakeMqtt,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def changed_meanwhile(_value: Any) -> Any:
        raise RuntimeError("dictionary changed size during iteration: secret=hunter2")

    monkeypatch.setattr(client_module, "portable", changed_meanwhile)
    sdk.on_command("live", lambda _request: {"a": 1})
    ask(sdk, "live", "l")
    assert answers(fake)[0]["error"] == "command_failed"
    assert caplog.messages == ["command live result is not a portable JSON value: RuntimeError"]


def test_tuples_and_int_subclasses_become_plain_json(sdk: ModuleClient, fake: FakeMqtt) -> None:
    import enum

    class Level(enum.IntEnum):
        HIGH = 3

    sdk.on_command("get", lambda _request: {"levels": (Level.HIGH, 2.5), "deep": nested(63)})
    ask(sdk, "get", "plain")
    assert answers(fake)[0]["result"] == {"levels": [3, 2.5], "deep": nested(63)}


def test_the_size_check_counts_the_bytes_sent(sdk: ModuleClient, fake: FakeMqtt) -> None:
    sdk.on_command("get", lambda _request: "é" * 1400)
    ask(sdk, "get", "accents")
    assert answers(fake)[0]["error"] == "result_too_large"


def test_the_payload_stays_out_of_repr() -> None:
    request = Command("getStatus", "c", 1, {"password": "hunter2"}, "t")
    assert "hunter2" not in repr(request)


def test_a_result_over_the_message_limit_answers_result_too_large(
    sdk: ModuleClient, fake: FakeMqtt
) -> None:
    sdk.on_command("get", lambda _request: "x" * MAX_MESSAGE_BYTES)
    ask(sdk, "get", "big")
    assert answers(fake)[0]["error"] == "result_too_large"


def test_a_result_at_the_limit_is_sent(sdk: ModuleClient, fake: FakeMqtt) -> None:
    envelope = len(
        '{"correlationId":"fit","target":{"clusterId":"cluster-a","moduleId":"my-module",'
        '"tenantConfigId":"tenant-a"},"result":""}'
    )
    sdk.on_command("get", lambda _request: "x" * (MAX_MESSAGE_BYTES - envelope))
    ask(sdk, "get", "fit")
    assert answers(fake)[0]["result"] == "x" * (MAX_MESSAGE_BYTES - envelope)


def test_unregistered_and_misaddressed_commands_get_no_answer(
    sdk: ModuleClient, fake: FakeMqtt
) -> None:
    calls: list[Command] = []
    sdk.on_command("getStatus", calls.append)
    ask(sdk, "ping", "p")
    ask(sdk, "getStatus", "m", target={**SCOPE, "moduleId": "other"})
    sdk._handle(f"{COMMANDS}/unicast/getStatus", command("getStatus", "retained"), True)
    ask(sdk, "getStatus", "late", expiresAtUnixMs=int(time.time() * 1000) - 1)
    assert calls == [] and fake.published == []


def test_no_answer_while_disconnected(sdk: ModuleClient, fake: FakeMqtt) -> None:
    calls: list[Command] = []
    sdk.on_command("getStatus", calls.append)
    fake.connected = False
    ask(sdk, "getStatus", "d")
    assert len(calls) == 1 and fake.published == []


@pytest.mark.parametrize("name", ["reload", "", "a/b", "a+b", "x" * 201])
def test_refuses_reserved_and_invalid_names(sdk: ModuleClient, name: str) -> None:
    with pytest.raises(CommandError):
        sdk.on_command(name, lambda _request: None)


def test_refuses_a_second_handler_for_a_name(sdk: ModuleClient) -> None:
    sdk.on_command("getStatus", lambda _request: None)
    with pytest.raises(CommandError, match="already has a handler"):
        sdk.on_command("getStatus", lambda _request: None)


def test_reload_is_still_the_sdk_s(sdk: ModuleClient, fake: FakeMqtt) -> None:
    ask(sdk, "reload", "r", "text")
    assert answers(fake)[0]["error"] == "invalid_payload"


def test_commands_run_on_their_own_thread_and_busy_past_the_bound(
    raw_config: dict[str, Any], fake: FakeMqtt
) -> None:
    sdk = ModuleClient(ModuleConfig.parse(raw_config), cast(mqtt.Client, fake))
    sdk._subscribed = True
    release = threading.Event()
    started = threading.Semaphore(0)
    loop = threading.current_thread()
    threads: list[threading.Thread] = []

    def slow(_request: Command) -> str:
        threads.append(threading.current_thread())
        started.release()
        release.wait(5)
        return "done"

    sdk.on_command("slow", slow)
    for index in range(MAX_COMMANDS_IN_FLIGHT):
        ask(sdk, "slow", f"s-{index}")
    for _ in range(MAX_COMMANDS_IN_FLIGHT):
        assert started.acquire(timeout=5)
    started_busy = time.monotonic()
    ask(sdk, "slow", "one-more")
    assert time.monotonic() - started_busy < 0.1, "busy is answered at once, never waited for"
    assert answers(fake) == [{"correlationId": "one-more", "error": "busy", "target": SCOPE}]
    assert loop not in threads
    release.set()
    for thread in threads:
        thread.join(5)
    assert sorted(a.get("result", a.get("error")) for a in answers(fake)) == ["busy"] + ["done"] * 4
    ask(sdk, "slow", "after")
    assert started.acquire(timeout=5)


def test_a_slot_is_freed_whatever_the_handler_does(sdk: ModuleClient, fake: FakeMqtt) -> None:
    def broken(_request: Command) -> None:
        raise RuntimeError("x")

    sdk.on_command("broken", broken)
    sdk.on_command("refused", lambda _request: (_ for _ in ()).throw(CommandError("no")))
    sdk.on_command("nan", lambda _request: float("nan"))
    for index in range(MAX_COMMANDS_IN_FLIGHT + 2):
        for name in ("broken", "refused", "nan"):
            ask(sdk, name, f"{name}-{index}")
    assert "busy" not in [a.get("error") for a in answers(fake)]


def test_a_thread_that_cannot_start_frees_its_slot_and_answers_busy(
    sdk: ModuleClient, fake: FakeMqtt, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_thread(_target: Any) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(client_module, "_start_thread", no_thread)
    sdk.on_command("get", lambda _request: "x")
    for index in range(MAX_COMMANDS_IN_FLIGHT + 1):
        ask(sdk, "get", f"t-{index}")
    assert [a["error"] for a in answers(fake)] == ["busy"] * (MAX_COMMANDS_IN_FLIGHT + 1)
    assert sdk._commands_in_flight.acquire(blocking=False)


def test_nested_nulls_and_booleans_keep_their_types(sdk: ModuleClient, fake: FakeMqtt) -> None:
    sdk.on_command("getStatus", lambda _request: {"lastError": None, "running": True, "frames": 1})
    ask(sdk, "getStatus", "types")
    result = answers(fake)[0]["result"]
    assert result == {"lastError": None, "running": True, "frames": 1}
    assert type(result["running"]) is bool and type(result["frames"]) is int


@pytest.mark.parametrize(("depth", "sent"), [(64, True), (65, False)])
def test_the_depth_bound_is_exact(
    sdk: ModuleClient, fake: FakeMqtt, depth: int, sent: bool
) -> None:
    sdk.on_command("deep", lambda _request: nested(depth))
    ask(sdk, "deep", "d")
    assert ("result" in answers(fake)[0]) is sent


def test_a_list_subclass_is_copied_without_its_iterator(sdk: ModuleClient, fake: FakeMqtt) -> None:
    class LeakyList(list):  # type: ignore[type-arg]
        def __iter__(self) -> Any:
            raise KeyError("secret=hunter2")

    sdk.on_command("get", lambda _request: LeakyList([1, "a"]))
    ask(sdk, "get", "list")
    assert answers(fake)[0]["result"] == [1, "a"]
