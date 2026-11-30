"""ModuleClient: the module twin, secrets, telemetry and image frames out and in, the reload
command and the module's own commands."""

from __future__ import annotations

import logging
import re
import socket
import ssl
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from paho.mqtt.subscribeoptions import SubscribeOptions

from ._json import valid_segment
from ._secret import read_secret, secret_names
from ._threads import deep_stack
from ._threads import start_thread as _start_thread
from .config import ModuleConfig
from .errors import CommandError, FrameError, SdkError, SecretError, TelemetryError, TwinError
from .flow import Flow, FlowOperation
from .messages import (
    BUSY,
    COMMAND_FAILED,
    INVALID_PAYLOAD,
    MAX_FRAME_BYTES,
    MAX_MESSAGE_BYTES,
    RELOAD,
    RELOAD_FAILED,
    RESULT_TOO_LARGE,
    Command,
    Frame,
    Telemetry,
    frame_properties,
    now_ms,
    parse_command,
    parse_frame,
    parse_telemetry,
    portable,
    reply_payload,
    telemetry_payload,
)
from .topics import command_subscription, command_topic, frame_topic, telemetry_topic
from .twin import ModuleTwin, fetch_twin

log = logging.getLogger("superset_module_sdk")

# The largest packet the broker may send, announced on CONNECT. paho checks it only after reading a
# packet, so this relies on the broker (trusted, mutual TLS) honouring it.
MAX_PACKET_BYTES = 2 * 1024 * 1024 + 1024
# A fixed delay between connection attempts, the same in the three SDKs (paho would otherwise back
# off up to 120 s).
RECONNECT_AFTER_S = 5
# Frames handed to paho but not yet written to the socket. paho queues QoS 0 packets without a
# bound while a connection stalls, so past this many send_frame drops the new frame.
MAX_FRAMES_IN_FLIGHT = 2
# Commands of on_command handlers running at once; one more is answered "busy".
MAX_COMMANDS_IN_FLIGHT = 4
# The error code a handler may answer with (CommandError).
ERROR_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}")

TelemetryHandler = Callable[[Telemetry], None]
FrameHandler = Callable[[Frame], None]
TwinHandler = Callable[[ModuleTwin], None]
CommandHandler = Callable[[Command], Any]


class ModuleClient:
    """A module's connection to its superset.

    `get_twin()` and `get_secret()` work without `connect()`. `connect()` starts the MQTT
    connection in the background; `is_connected()` tells a health endpoint how it is, and
    `metrics()` gives its /metrics endpoint the flow metrics the client records. Use one client
    per process.
    """

    def __init__(self, config: ModuleConfig, mqtt_client: mqtt.Client | None = None) -> None:
        self.config = config
        self._telemetry_handlers: list[TelemetryHandler] = []
        self._frame_handlers: list[FrameHandler] = []
        self._twin_handlers: list[TwinHandler] = []
        self._command_handlers: dict[str, CommandHandler] = {}
        self._commands_in_flight = threading.BoundedSemaphore(MAX_COMMANDS_IN_FLIGHT)
        self._reloading = threading.Lock()
        self._closing = False
        self._closed = False
        self._started = False
        self._subscribed = False
        self._telemetry_topic = telemetry_topic(config.target)
        self._frame_topic = frame_topic(config.target)
        # The broker's own packet limit, from its CONNACK; 2 MiB until it announces one.
        self._broker_max_packet = MAX_FRAME_BYTES
        self._frames_in_flight: deque[mqtt.MQTTMessageInfo] = deque()
        self._frames_lock = threading.Lock()
        self._command_prefix = command_topic(config.target) + "/"
        self._tls: ssl.SSLContext | None = None
        self._twin: ModuleTwin | None = None
        self._flow = Flow()
        if mqtt_client is None:
            client_id = f"{config.target.module_id}-{socket.gethostname()}"
            mqtt_client = mqtt.Client(
                CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv5
            )
        self._client = mqtt_client
        self._client.reconnect_delay_set(min_delay=RECONNECT_AFTER_S, max_delay=RECONNECT_AFTER_S)
        self._client.on_connect = self._on_connect
        self._client.on_connect_fail = self._on_connect_fail
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.on_subscribe = self._on_subscribe

    @classmethod
    def from_env(cls) -> ModuleClient:
        """A client for the configuration at MODULE_CONFIG (default /etc/newboot/module.json)."""
        return cls(ModuleConfig.from_env())

    # Module twin and secrets -------------------------------------------------------------

    def get_twin(self, correlation_id: str | None = None) -> ModuleTwin:
        """Fetch this module's twin: its fields and its optional `variables`, as received.
        Raises TwinError when no twin is configured or the fetch fails (no retry: call again
        later). A plain correlation id is sent as the x-newboot-correlation-id header."""
        if self.config.twin is None:
            raise TwinError("this module has no module twin")
        if correlation_id is not None and not isinstance(correlation_id, str):
            raise TwinError("correlation id is not a string")
        twin = fetch_twin(self.config.twin, self.config.target.module_id, correlation_id)
        self._twin = twin  # names the variables send_telemetry sends without one
        return twin

    def get_secret(self, name: str) -> str:
        """The value of a declared secret, read from its file on every call."""
        if not isinstance(name, str):
            raise SecretError("secret name is not a string")
        return read_secret(self.config.secret_files, name)

    def secret_names(self) -> list[str]:
        """The names of the secrets this module declares."""
        return secret_names(self.config.secret_files)

    def check_secrets(self) -> None:
        """Read every declared secret; raises SecretError naming the first unreadable one."""
        for name in self.secret_names():
            self.get_secret(name)

    # MQTT -----------------------------------------------------------------------------------

    def connect(self) -> None:
        """Start the connection to the broker in the background and return. paho reconnects
        when the connection drops, and the certificate files are read again before each attempt:
        missing or unreadable ones are logged and retried, never raised. A second call does
        nothing; a call after close() raises SdkError."""
        if self._closed:
            raise SdkError("the client is closed")
        if self._started:
            return
        self._started = True
        # Only the module's CA is trusted, never the system's.
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self._load_certificates()
        self._client.tls_set_context(self._tls)
        properties = Properties(PacketTypes.CONNECT)  # type: ignore[no-untyped-call]
        properties.MaximumPacketSize = MAX_PACKET_BYTES
        self._client.connect_async(
            self.config.mqtt.host, self.config.mqtt.port, properties=properties
        )
        with deep_stack():  # the loop thread parses received JSON
            self._client.loop_start()

    def is_connected(self) -> bool:
        """Connected and subscribed to the inputs and the command topic: what a module's
        /readyz should answer."""
        return self._subscribed and self._client.is_connected()

    @property
    def flow(self) -> Flow:
        """The flow metrics this client records: the MQTT connection, inputs and frames received
        and processed, telemetry and frames enqueued. A module that reads hardware records
        `acquire` here."""
        return self._flow

    def metrics(self) -> str:
        """The flow metrics in the Prometheus text format: what a module's /metrics should
        answer, with the content type METRICS_CONTENT_TYPE."""
        return self._flow.render()

    def send_telemetry(
        self,
        variable_id: str,
        value: Any,
        name: str | None = None,
        timestamp: int | float | None = None,
    ) -> bool:
        """Publish one value on this module's telemetry topic (QoS 0, not retained). Without a
        name, the variable's name in the last fetched twin is used, if it has one. Returns False
        when the client is not connected (also before connect()) or the MQTT client refuses the
        publish: the value is dropped and counted as an enqueue error."""
        if not valid_segment(variable_id):
            raise TelemetryError("telemetry variableId is not valid")
        if name is None and self._twin is not None:
            variables = self._twin.get("variables")
            variable = variables.get(variable_id) if isinstance(variables, dict) else None
            twin_name = variable.get("name") if isinstance(variable, dict) else None
            name = twin_name if isinstance(twin_name, str) else None
        payload = telemetry_payload(variable_id, value, name, timestamp)
        if not self.is_connected():
            self._flow.record(operation=FlowOperation.ENQUEUE, success=False)
            return False
        info = self._client.publish(self._telemetry_topic, payload, qos=0, retain=False)
        accepted = info.rc == mqtt.MQTT_ERR_SUCCESS
        self._flow.record(operation=FlowOperation.ENQUEUE, success=accepted)
        return accepted

    def send_frame(
        self,
        data: bytes | bytearray | memoryview,
        content_type: str,
        *,
        frame_id: str | None = None,
        timestamp: int | float | None = None,
    ) -> bool:
        """Publish one image frame on this module's frame topic (QoS 0, not retained), for the
        modules the superset forwards its frames to; frames never leave the cluster. The content
        type (such as image/jpeg) and the frameId and timestamp (epoch ms, now when not given)
        travel as MQTT v5 properties. Raises FrameError for invalid metadata or a frame the
        broker would refuse as too large. Returns False when the client is not connected (also
        before connect()), when the previous frames are still being written (a stalled
        connection never piles frames up in memory), or when the MQTT client refuses the
        publish: the frame is dropped and counted as an enqueue error."""
        if not isinstance(data, bytes | bytearray | memoryview):
            raise FrameError("frame data is not bytes")
        size = memoryview(data).nbytes  # checked before any copy of a large buffer
        if size == 0:
            raise FrameError("frame data is empty")
        if size > self._frame_limit():
            raise FrameError("frame is larger than the broker accepts")
        user_properties = frame_properties(content_type, frame_id, timestamp)
        properties = Properties(PacketTypes.PUBLISH)  # type: ignore[no-untyped-call]
        properties.ContentType = content_type
        properties.UserProperty = user_properties
        payload = data if isinstance(data, bytes) else bytes(data)
        if self._packet_bytes(self._frame_topic, properties, payload) > self._frame_limit():
            raise FrameError("frame is larger than the broker accepts")
        # One lock over the slot check, the publish and the count: concurrent senders share it.
        with self._frames_lock:
            accepted = self.is_connected() and self._frame_slot()
            if accepted:
                info = self._client.publish(
                    self._frame_topic, payload, qos=0, retain=False, properties=properties
                )
                accepted = info.rc == mqtt.MQTT_ERR_SUCCESS
                if accepted:
                    self._frames_in_flight.append(info)
        self._flow.record(operation=FlowOperation.ENQUEUE, success=accepted)
        return accepted

    def on_frame(self, handler: FrameHandler) -> None:
        """Call `handler` for each frame from a module that forwards its frames to this one
        (configuration.frameInputs)."""
        self._frame_handlers.append(handler)

    def on_telemetry(self, handler: TelemetryHandler) -> None:
        """Call `handler` for each message from a linked module (configuration.inputs)."""
        self._telemetry_handlers.append(handler)

    def on_twin_change(self, handler: TwinHandler) -> None:
        """Call `handler` with the twin fetched again when the superset sends `reload`."""
        self._twin_handlers.append(handler)

    def on_command(self, name: str, handler: CommandHandler) -> None:
        """Answer the command `name` with `handler`, called on its own thread with the Command
        (name, payload, correlation id). Its return value, any JSON value, is the reply's result
        ({} for None); raising CommandError("<code>") answers {"error": "<code>"}, any other
        exception "command_failed", a reply over 8 KiB "result_too_large", and a command arriving
        while MAX_COMMANDS_IN_FLIGHT run "busy". Raises CommandError for `reload` (the SDK's), an
        invalid name or a name already registered."""
        if not valid_segment(name) or name == RELOAD:
            raise CommandError("command name is not valid")
        if name in self._command_handlers:
            raise CommandError(f"command {name} already has a handler")
        self._command_handlers[name] = handler

    def close(self) -> None:
        """Disconnect and stop the background loop. The client cannot connect again."""
        self._closing = True
        self._closed = True
        self._client.disconnect()
        self._client.loop_stop()
        self._subscribed = False
        self._flow.connection(False)

    def _frame_slot(self) -> bool:
        """Whether one more frame may be handed to paho (call it holding _frames_lock). A frame
        leaves the count once written, or once failed: a reconnection marks the frames it
        discards with an error code, for which paho's is_published() raises instead."""
        while self._frames_in_flight:
            head = self._frames_in_flight[0]
            if head.rc <= 0 and not head.is_published():
                break
            self._frames_in_flight.popleft()
        return len(self._frames_in_flight) < MAX_FRAMES_IN_FLIGHT

    def _frame_limit(self) -> int:
        # A frame fits the platform's 2 MiB and the broker's own limit, whichever is smaller.
        return min(MAX_FRAME_BYTES, self._broker_max_packet)

    @staticmethod
    def _packet_bytes(topic: str, properties: Properties, payload: bytes) -> int:
        """The size of a QoS 0 PUBLISH packet: fixed header, topic, properties, payload."""
        remaining = 2 + len(topic.encode()) + len(properties.pack()) + len(payload)  # type: ignore[no-untyped-call]
        length_bytes = 1
        while remaining >= 128**length_bytes:
            length_bytes += 1
        return 1 + length_bytes + remaining

    # Callbacks -------------------------------------------------------------------------------

    def _load_certificates(self) -> None:
        # Certificates rotate: read the files again before every connection.
        if self._tls is None:
            return
        try:
            # Adds the rotated CA; the previous one stays trusted until the module restarts.
            self._tls.load_verify_locations(self.config.mqtt.ca)
            self._tls.load_cert_chain(self.config.mqtt.identity)
        except (OSError, ssl.SSLError) as error:  # the next attempt reads them again
            log.error("mqtt: certificates cannot be loaded: %s", type(error).__name__)

    def _on_connect_fail(self, _client: mqtt.Client, _userdata: Any) -> None:
        log.error("mqtt: connection failed")
        self._flow.connection(False)
        self._load_certificates()

    def _on_disconnect(self, *_: Any) -> None:
        self._subscribed = False
        self._flow.connection(False)
        if self._closing:
            return
        log.error("mqtt: disconnected, reconnecting")
        self._load_certificates()

    def _on_connect(
        self,
        client: mqtt.Client,
        _userdata: Any,
        _flags: Any,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        if reason_code.is_failure:
            log.error("mqtt: connection refused: %s", reason_code)
            self._flow.connection(False)
            return
        announced = getattr(properties, "MaximumPacketSize", None)
        self._broker_max_packet = announced if isinstance(announced, int) else MAX_FRAME_BYTES
        with self._frames_lock:  # frames of a previous connection were never written
            self._frames_in_flight.clear()
        # The superset broker sends stored messages with the retain flag set, and they are
        # dropped; live ones arrive with the flag cleared. Other brokers skip stored ones.
        options = SubscribeOptions(
            qos=1, retainAsPublished=True, retainHandling=SubscribeOptions.RETAIN_DO_NOT_SEND
        )
        topics = [command_subscription(self.config.target), *self.config.inputs]
        subscriptions = [(topic, options) for topic in topics]
        # Frames are sent at QoS 0 and dropped under load rather than queued: receive them so.
        frame_options = SubscribeOptions(
            qos=0, retainAsPublished=True, retainHandling=SubscribeOptions.RETAIN_DO_NOT_SEND
        )
        subscriptions += [(topic, frame_options) for topic in self.config.frame_inputs]
        client.subscribe(subscriptions)

    def _on_subscribe(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _mid: int,
        reason_codes: list[ReasonCode],
        _properties: Properties | None,
    ) -> None:
        self._subscribed = not any(code.is_failure for code in reason_codes)
        self._flow.connection(self._subscribed)  # what is_connected() answers from now on
        if not self._subscribed:
            log.error("mqtt: subscription refused")

    def _on_message(self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        try:
            self._handle(message.topic, message.payload, bool(message.retain), message.properties)
        except Exception as error:  # never let one bad message stop the MQTT loop
            log.error("message ignored: %s", type(error).__name__)

    def _handle(
        self, topic: str, payload: bytes, retain: bool, properties: Properties | None = None
    ) -> None:
        if topic in self.config.frame_inputs:
            self._handle_frame(topic, payload, retain, properties)
            return
        if topic in self.config.inputs:
            if retain:
                return  # a stored message, dropped on purpose: neither received nor processed
            self._flow.record(operation=FlowOperation.RECEIVE, success=True)
            telemetry = parse_telemetry(topic, payload, retain)
            processed = telemetry is not None
            if telemetry is not None:
                for handler in list(self._telemetry_handlers):
                    try:
                        handler(telemetry)
                    except Exception as error:  # its message may hold values: type only
                        log.error("telemetry handler failed: %s", type(error).__name__)
                        processed = False
            self._flow.record(operation=FlowOperation.PROCESS, success=processed)
            return
        if not topic.startswith(self._command_prefix):
            return
        command = parse_command(topic, payload, retain, self.config.target)
        if command is None:
            return
        if command.name == RELOAD:
            if not isinstance(command.payload, dict):
                self._reply(command, {"error": INVALID_PAYLOAD})
                return
            _start_thread(lambda: self._reload(command))
            return
        command_handler = self._command_handlers.get(command.name)
        if command_handler is None:
            return  # a command this module does not handle gets no answer
        if not self._commands_in_flight.acquire(blocking=False):
            self._reply(command, {"error": BUSY})
            return
        try:
            _start_thread(lambda: self._run_command(command, command_handler))
        except RuntimeError:  # no thread to run it on: free the slot, the module is busy
            self._commands_in_flight.release()
            self._reply(command, {"error": BUSY})

    def _handle_frame(
        self, topic: str, payload: bytes, retain: bool, properties: Properties | None
    ) -> None:
        if retain:
            return  # a stored message, dropped on purpose: neither received nor processed
        self._flow.record(operation=FlowOperation.RECEIVE, success=True)
        user_properties = getattr(properties, "UserProperty", None)
        frame = parse_frame(
            topic,
            payload,
            retain,
            getattr(properties, "ContentType", None),
            user_properties if isinstance(user_properties, list) else [],
        )
        processed = frame is not None
        if frame is not None:
            for handler in list(self._frame_handlers):
                try:
                    handler(frame)
                except Exception as error:  # its message may hold values: type only
                    log.error("frame handler failed: %s", type(error).__name__)
                    processed = False
        self._flow.record(operation=FlowOperation.PROCESS, success=processed)

    def _reload(self, command: Command) -> None:
        # One reload at a time.
        with self._reloading:
            try:
                twin = self.get_twin(command.correlation_id)
            except TwinError as error:  # the SDK's own message: no values
                log.error("reload: %s", error)
                self._reply(command, {"error": RELOAD_FAILED})
                return
            for handler in list(self._twin_handlers):
                try:
                    handler(twin)
                except Exception as error:  # its message may hold values: type only
                    log.error("twin change handler failed: %s", type(error).__name__)
                    self._reply(command, {"error": RELOAD_FAILED})
                    return
            self._reply(command, {"result": {"reloaded": True}})

    def _run_command(self, command: Command, handler: CommandHandler) -> None:
        try:
            self._reply(command, self._answer(command, handler))
        finally:
            self._commands_in_flight.release()

    def _answer(self, command: Command, handler: CommandHandler) -> dict[str, Any]:
        try:
            result = handler(command)
        except CommandError as error:
            return {"error": self._error_code(command, error)}
        except BaseException as error:  # its message may hold values: type only
            log.error("command %s handler failed: %s", command.name, type(error).__name__)
            return {"error": COMMAND_FAILED}
        try:
            return {"result": portable({} if result is None else result)}
        except Exception as error:  # not portable, or changed while copied: type only
            log.error(
                "command %s result is not a portable JSON value: %s",
                command.name,
                type(error).__name__,
            )
            return {"error": COMMAND_FAILED}

    @staticmethod
    def _error_code(command: Command, error: CommandError) -> str:
        try:
            code = str(error)
        except Exception:  # a subclass whose message cannot be read
            code = ""
        if ERROR_CODE.fullmatch(code):
            return code
        log.error("command %s: its CommandError holds no valid code", command.name)
        return COMMAND_FAILED

    def _reply(self, command: Command, answer: dict[str, Any]) -> None:
        if now_ms() >= command.expires_at_ms:
            return  # nobody waits for a late answer
        if not self.is_connected():
            return  # never queued for later
        body = reply_payload(command, self.config.target, answer)
        # The SDK's own bound, the same as a command's: the platform would relay more.
        if len(body.encode()) > MAX_MESSAGE_BYTES:
            log.error("command %s result is over %d bytes", command.name, MAX_MESSAGE_BYTES)
            body = reply_payload(command, self.config.target, {"error": RESULT_TOO_LARGE})
        self._client.publish(command.reply_topic, body, qos=0, retain=False)
