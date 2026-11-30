# superset-module-sdk (Python)

A small library for writing modules that run in a Newboot Superset. It handles the wire contract
for you, so a module can:

- fetch its **module twin** (the fields saved in the console and its variables),
- read its **secrets**,
- **send telemetry** on its own topic,
- **receive telemetry** from the modules the Superset links to it,
- **send and receive image frames** with the modules the Superset forwards frames between, on the
  cluster only,
- follow **twin changes**: the built-in answer to the Superset's `reload` command,
- answer its **own commands** (`getStatus`, custom commands) with a handler,
- report its **activity**: the [flow metrics](#flow-metrics) the Newboot console reads.

Sister libraries with the same API shape and the same wire behaviour:
[superset-module-sdk-ts](https://github.com/Newboot-io/superset-module-sdk-ts) (TypeScript) and
[superset-module-sdk-rs](https://github.com/Newboot-io/superset-module-sdk-rs) (Rust). Image
frames (`send_frame`, `on_frame`, 0.2.0) and module commands (`on_command`, 0.3.0) are in this SDK
only for now; the TypeScript and Rust SDKs follow later, with the same rules (see
[newboot-mq#387](https://github.com/Newboot-io/newboot-mq/issues/387)).

## Requirements

- Python 3.10 or later
- [`paho-mqtt`](https://pypi.org/project/paho-mqtt/) 2.x (installed as a dependency)
- A module deployed by a Superset whose broker connection uses `mutual-tls` (see
  [Compatibility](#compatibility))

## Install

The package is installed from GitHub for now; package registries come later.

```sh
pip install "superset-module-sdk @ git+https://github.com/Newboot-io/superset-module-sdk-py@v0.3.0"
```

Import it as `superset_module_sdk`.

## Quick start

```python
import time

from superset_module_sdk import ModuleClient, ModuleTwin, Telemetry, TelemetryError

client = ModuleClient.from_env()            # reads /etc/newboot/module.json
client.check_secrets()                      # stop early if a declared secret is unreadable
for name in client.secret_names():
    secret = client.get_secret(name)        # use it; never log it

twin = client.get_twin()                    # this module's twin, as a dict
variables = dict(twin.get("variables", {}))


def follow(new_twin: ModuleTwin) -> None:   # called on every successful reload
    variables.clear()
    variables.update(new_twin.get("variables", {}))


def on_input(message: Telemetry) -> None:   # a linked module's value
    print("input:", message.variable_id)


client.on_twin_change(follow)
client.on_telemetry(on_input)
client.connect()                            # background MQTT connection

while True:
    if client.is_connected():
        for variable_id in list(variables):
            try:
                # The name defaults to the variable's name in the twin.
                client.send_telemetry(variable_id, 21.5)
            except TelemetryError as error:  # names the field, never the value
                print("telemetry:", error)
    time.sleep(5)
```

A complete module, with `/healthz`, `/readyz` and `/metrics` on port 8080, a retry loop for the
twin at start and a Dockerfile, is in [`examples/minimal`](examples/minimal).

[`samples/smoother`](samples/smoother) is a module of the three-language sample pipeline: it
averages the `temperature` a linked module sends and passes `temp_avg` and `temp_f` on.

## API reference

Errors, all exported from `superset_module_sdk`:

| Error | Raised when |
| --- | --- |
| `SdkError` | Base class of every error below; raised itself only by `connect()` after `close()`. |
| `ConfigError` | `module.json` is missing, not JSON, or invalid. |
| `UnsupportedModeError` | Subclass of `ConfigError`: `mqtt.mode` is not `mutual-tls`. |
| `SecretError` | A secret is not declared, cannot be read, or is not a string. |
| `TwinError` | No twin is configured, or a twin fetch or its answer fails. |
| `TelemetryError` | A telemetry message breaks the payload rules. |
| `FrameError` | An image frame or its metadata breaks the rules of `send_frame`, or is too large. |
| `CommandError` | `on_command` gets `reload`, an invalid name or a name already registered; a command handler raises it to answer with an error code. |

No other exception escapes the public API (catch `SdkError` for all of them). No error message ever
contains a secret's value or the content of a secret file.

### `ModuleClient.from_env() -> ModuleClient`

Reads the module configuration from the file named by the `MODULE_CONFIG` environment variable
(default `/etc/newboot/module.json`) and validates it:

- `mqtt.mode`, checked first: anything but `mutual-tls` raises `UnsupportedModeError`, whatever
  the rest holds;
- `brokerUrl`: exactly `scheme://host[:port]`, scheme `tcps` or `mqtts`; host a DNS name
  (`[A-Za-z0-9.-]+`) or a bracketed IPv6 literal; port 1 to 5 digits, no sign, 1-65535, 8883 when
  absent (`host:` with an empty port is refused); no user information, path, query or fragment.
  The rule is matched on the raw string: surrounding spaces, tabs or newlines are refused, never
  trimmed;
- `mqtt.identity` and `mqtt.ca`: non-empty paths;
- `target`: `clusterId`, `moduleId`, `nodeId`, `tenantConfigId`, each a valid topic level (no
  control character, `/`, `+` or `#`);
- `twin` (optional; `null` is the same as absent): `endpoint` (an `https` URL), `identity` and `ca`
  non-empty paths;
- `configuration.inputs`: topics, without `+`, `#` or control characters;
- `configuration.frameInputs`: frame topics, each exactly
  `output/frames/<this module's tenant>/<node>/<module>`, levels valid as in `target`;
- `configuration.secretFiles`: non-empty paths, each ending in `.json`.

- **Raises** `UnsupportedModeError` for any other `mqtt.mode`, `ConfigError` when the file is
  missing, is not JSON, or is otherwise invalid.
- `ModuleClient(config)` takes an already parsed `ModuleConfig` (`ModuleConfig.parse(dict)`,
  `ModuleConfig.from_file(path)`). `client.config` exposes it, including `configuration` (your
  module's own settings) and `target`.

### `get_twin(correlation_id: str | None = None) -> ModuleTwin`

`GET` on the twin endpoint over HTTPS, with the twin client certificate (one PEM file holding the
certificate, its chain and the key) and the twin CA. The files are read again on every call, so
rotated certificates are picked up.

- One 12 s deadline covers the whole fetch, name lookup to last byte; answers are bounded to 2 MiB;
  only `200` is accepted (no redirects); a body shorter than its `content-length` is refused.
- The endpoint is requested exactly as configured: its path (with any `;params`) and query.
- The answer must hold exactly one module, this one, its `variables` must be an object, and every
  number in it must be finite as an IEEE-754 double.
- Any failure while building the request, such as an unreadable or corrupt certificate, is a
  `TwinError`.
- `correlation_id`, when made of letters, digits and dashes only, is sent as the
  `x-newboot-correlation-id` header.
- **Returns** this module's twin exactly as received, a `dict` (`ModuleTwin`): its fields, plus an
  optional `variables` object mapping each variable id to its twin (`name`, `modelId`, ...). The
  client keeps the last twin it fetched to name telemetry (see `send_telemetry`).
- **Raises** `TwinError` when the module has no twin configured, for any failed fetch or invalid
  answer, or for a correlation id that is not a string. There is no retry: call again later.

### `get_secret(name: str) -> str`

Finds `<name>.json` among `configuration.secretFiles`, reads it (on every call: a new value replaces
the file while the module runs) and returns the JSON string it holds.

- **Raises** `SecretError` with one of: `secret <name> is not declared`,
  `secret <name> cannot be read` (missing file, invalid or too deeply nested JSON),
  `secret <name> is not a string`.
### `secret_names() -> list[str]` and `check_secrets() -> None`

`secret_names()` lists the declared secrets. `check_secrets()` reads every one of them and raises
`SecretError` naming the first that cannot be read: call it at start to stop early.

Each secret your module reads is declared in its description in your Superset catalog: its name
(lowercase letters, digits and hyphens: the `<name>` of its file), a short label and what it is
for. Whoever manages the cluster sets each value on the module's **Secrets** tab in the Newboot
console, which shows that label and purpose. A deploy is refused until every secret the module
uses has a value; a new value replaces the file within about five minutes while the module runs.
Values are write-only: neither the console nor the API reads one back.

### `connect() -> None`

Starts the MQTT 5 connection over TLS to `brokerUrl` in a background thread and returns at once.

- It never fails for missing or unreadable certificate files: it logs
  `mqtt: certificates cannot be loaded: <error type>` and tries again, reading the files again.
  Only the module's CA (`mqtt.ca`) is trusted, never the system's.
- A second `connect()` does nothing; `connect()` after `close()` raises `SdkError`.
- Client id `<moduleId>-<hostname>`. When a connection attempt fails or the connection drops, it
  tries again about every 5 s (the same in the three SDKs); the first retry after a failed start can
  take up to 10 s. It reads the client certificate and CA again before each attempt.
- Connection problems are logged, never with certificate contents: `mqtt: connection failed`,
  `mqtt: connection refused: <reason code>`, `mqtt: subscription refused`,
  `mqtt: disconnected, reconnecting`.
- The CONNECT packet announces an MQTT 5 maximum packet size of 2 MiB + 1 KiB (2098176 bytes); see
  [Security notes](#security-notes) for what that does and does not protect.
- On every connection it subscribes, QoS 1, retain-as-published, without stored messages, to the
  module's command topic (`input/directmethod/<tenant>/<cluster>/<module>/+/+`) and to each topic in
  `configuration.inputs`.
- `is_connected() -> bool` is true when the client is connected **and** subscribed: it is what your
  module's `/readyz` should answer.

### `metrics() -> str`

The [flow metrics](#flow-metrics) in the Prometheus text format: what your module's `GET /metrics`
on port 8080 should answer, with the content type `METRICS_CONTENT_TYPE`
(`text/plain; version=0.0.4; charset=utf-8`), exported from `superset_module_sdk`:

```python
from superset_module_sdk import METRICS_CONTENT_TYPE

# in a BaseHTTPRequestHandler subclass that sets `timeout = 5`, as both samples do, so an idle
# client never holds a thread for long; its do_GET:
if self.path == "/metrics":
    body = client.metrics().encode()
    self.send_response(200)
    self.send_header("Content-Type", METRICS_CONTENT_TYPE)
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)
```

`client.flow` is the `Flow` the client records into. A module that reads a machine or sensor counts
each read there: `client.flow.record(operation=FlowOperation.ACQUIRE, success=True)` (or `False`
when the read or its connection fails). `Flow` and `FlowOperation` are exported from
`superset_module_sdk`.

### `send_telemetry(variable_id, value, name=None, timestamp=None) -> bool`

Publishes `{"variableId", "value", "timestamp", "name"}` as JSON on
`output/telemetry/<tenant>/<node>/<module>/v`, QoS 0, not retained. The payload rules, also applied
to received telemetry:

- `variable_id`: a key of `variables` in the module twin (non-empty, at most 200 bytes, no `/`,
  `+`, `#` or control character).
- `value`: a number finite as an IEEE-754 double, a string, a boolean, or an array of those.
  Objects, nested arrays, `None`, NaN, infinity and integers beyond the double range are refused.
- `timestamp`: epoch milliseconds, an integer from 0 to 2^53-1; a float with an integral value
  (`1.7e12`) counts and is sent as an integer. Defaults to now.
- `name`: a string; when not given, the variable's `name` in the last fetched twin, else left out.
- **Returns** `True` when handed to the connected client, `False` when the client is not connected
  and subscribed, including before `connect()`, or when the MQTT client refuses the publish (an
  `rc` other than `MQTT_ERR_SUCCESS`). Either `False` counts as an `enqueue` error in the
  [flow metrics](#flow-metrics). Nothing is queued while disconnected.
- **Raises** `TelemetryError` naming the invalid field (`telemetry value is not valid`), including
  for a `variable_id` that is not a string.

### `on_telemetry(handler: Callable[[Telemetry], None]) -> None`

Adds a handler for messages on the linked modules' topics (`configuration.inputs`); several
handlers run in registration order. `Telemetry` has `topic`, `variable_id`, `value`, `name`
(or `None` when absent) and `timestamp` (or `None` when absent). The SDK drops, before any handler
sees them: retained messages, messages over 8 KiB, payloads that are not JSON objects, messages
with a non-finite number anywhere (NaN, infinity, beyond the double range), and messages that break
the payload rules of `send_telemetry` (for example nested values, or `"name": null` and
`"timestamp": null`: optional fields may be absent, not null).
Handlers run on the MQTT thread; an exception in one is logged by type only (never with payload
values) and does not stop the others.

### `send_frame(data, content_type, *, frame_id=None, timestamp=None) -> bool`

Publishes one image frame on `output/frames/<tenant>/<node>/<module>`, QoS 0, not retained, for the
modules the Superset forwards this module's frames to. Frames stay on the cluster: no dataflow
sends them to the cloud. The broker grants the module that topic only when a variable of model
`dtmi:com:newboot:var_image_frame;1` is linked to the module on the cluster and a `telemetry`
connection leads to another module of the deployed superset (redeploy after linking it);
otherwise it drops the frames silently, and `send_frame` cannot tell (QoS 0 has no answer).

- `data`: the image bytes as they are (`bytes`, `bytearray` or `memoryview`), not empty.
- `content_type`: a plain `type/subtype` media type such as `image/jpeg` (no parameters, at most
  127 characters), sent as the MQTT v5 content type.
- `frame_id`: optional, an id valid as a topic level; sent as the `frameId` user property.
- `timestamp`: the capture time in epoch milliseconds, as for `send_telemetry`; defaults to now.
  Sent as the `timestamp` user property, in decimal.
- The whole PUBLISH packet (topic, properties and data) must fit within 2 MiB and the maximum
  packet size the broker announced in its CONNACK, whichever is smaller.
- At most two frames wait to be written to the socket: while two do, the new frame is dropped.
  paho would otherwise queue QoS 0 frames without a bound on a stalled connection.
- **Returns** `True` when handed to the connected client; `False` when the client is not connected
  and subscribed, two frames are still being written, or the MQTT client refuses the publish.
  Every `False` counts as an `enqueue` error. Nothing is queued while disconnected.
- **Raises** `FrameError` naming what is invalid: the data, the content type, the frame id, the
  timestamp, or a frame the broker would refuse as too large.

### `on_frame(handler: Callable[[Frame], None]) -> None`

Adds a handler for frames on the topics the Superset forwards to this module
(`configuration.frameInputs`, subscribed at QoS 0); several handlers run in registration order.
`Frame` has `topic`, `module_id` (the module that sent it), `data` (the bytes, left out of its
`repr`), `content_type`, `frame_id` and `timestamp` (each `None` when absent). The SDK drops,
before any handler sees them:

- retained frames, empty frames and frames over 2 MiB;
- a content type that is not a plain `type/subtype` (parameters included);
- a `frameId` that is not a valid topic level, or a `timestamp` that is not 1 to 16 ASCII decimal
  digits worth at most 2^53-1;
- a `frameId` or `timestamp` given twice. Other user properties are ignored.

These are this SDK's rules, which a sending module that does not use it must follow too. A frame
counts as received and processed in the [flow metrics](#flow-metrics), like telemetry. Handlers
run on the MQTT thread: hand long work, such as inference, to another thread. An exception in one
is logged by type only and does not stop the others.

### `on_twin_change(handler: Callable[[ModuleTwin], None]) -> None`

Adds a handler (several run in registration order) called with the freshly fetched twin when the
Superset sends `reload`. A handler that raises is logged by error type only, the handlers after it
are skipped, and the reload answers `reload_failed`.

### `on_command(name: str, handler: Callable[[Command], Any]) -> None`

Answers the command `name` (one handler per name; `reload` stays the SDK's) with `handler`, called
on its own thread with the `Command`: `name`, `payload` (any JSON value, `None` when absent or null),
`correlation_id` and `expires_at_ms` (epoch milliseconds: no reply is sent after it, so a slow
handler can give up). The Superset relays only the commands the module's model declares (a DTDL
`Command` with its delivery), so declare `name` there too. The reply follows the
[command rules](#commands):

| The handler | The reply |
| --- | --- |
| returns a portable JSON value | `{"result": <value>}`, `{}` for `None` |
| raises `CommandError("<code>")`, a code of 1 to 64 ASCII letters, digits, `_` or `-` | `{"error": "<code>"}` |
| raises a `CommandError` whose message is no such code, or anything else | `{"error": "command_failed"}`, logged by error type only |
| returns what is not portable JSON | `{"error": "command_failed"}` |
| returns a result whose reply is over 8 KiB | `{"error": "result_too_large"}` |

A portable JSON value is what every party parses back the same: `None`, booleans, numbers finite
as doubles, strings that are valid UTF-8, and lists, tuples and objects with string keys of these,
nested at most 64 deep. The SDK sends a plain copy of it, never calling a subclass's own methods.
8 KiB is the SDK's bound, the same as a command's; the Superset would relay more.

The Superset logs an error code: make codes fixed identifiers (`camera_offline`), never values.
A handler may run more than once for one request (a retry, two pods during a rolling update), so
keep handlers that change something idempotent. At most `MAX_COMMANDS_IN_FLIGHT` (4) handlers run
at once: a command arriving meanwhile is answered `{"error": "busy"}` at once. A slow handler holds
its slot even after the command expired, so keep handlers short.

```python
from superset_module_sdk import Command, CommandError

def status(request: Command) -> dict:
    if camera is None:
        raise CommandError("not_started")
    return {"state": camera.state, "framesPublished": camera.frames}

client.on_command("getStatus", status)
```

### `close() -> None`

Disconnects and stops the background thread. The client cannot connect again.

## Flow metrics

The console's data-flow view shows each deployed module as flowing, idle, failing or "Activity
unknown" from 17 series on the module's `/metrics` (Newboot's common module flow contract, the same
in every module and SDK). The collector scrapes the container named `module` on its port named
`http` (8080) every 15 s. A module without `/metrics` stays "Activity unknown".

| Series | Meaning |
| --- | --- |
| `newboot_flow_operations_total{operation,outcome}` | Counter: completed operations, outcome `success` or `error` |
| `newboot_flow_last_success_timestamp_seconds{operation}` | Gauge: last success, Unix seconds; 0 before the first |
| `newboot_flow_last_error_timestamp_seconds{operation}` | Gauge: last error, Unix seconds; 0 before the first |
| `newboot_flow_mqtt_connected` | Gauge: `1` connected and subscribed, `0` not, `-1` not yet known |

The client records each operation once, where it happens:

| Operation | Counted by | Success | Error |
| --- | --- | --- | --- |
| `acquire` | Your module, through `client.flow` (stays 0 otherwise) | A read from the machine | A failed read or connection |
| `receive` | The SDK | A message on an input or frame topic (`configuration.inputs`, `configuration.frameInputs`), retained ones excepted | Never |
| `process` | The SDK | The message is valid telemetry or a valid frame, and every `on_telemetry` or `on_frame` handler returned | The message is dropped (see `on_telemetry`, `on_frame`) or a handler raised |
| `enqueue` | The SDK | `send_telemetry` or `send_frame` handed the message to the MQTT client | Not connected and subscribed, two frames still being written (`send_frame`), or the MQTT client refused it |

Commands, `reload` included, and their replies are never counted. The series carry no other label:
no variable id, topic, value or error. The counters start at zero when the process starts and reset
when it restarts; the console reads rates over 2 minutes, which handle resets. A successful
`enqueue` means the local MQTT client took the message, not that the broker or the cloud received
it.

## Commands

When the twin or its linked variables change in the console, the Superset sends the `reload`
command to the module. The SDK answers it for you:

1. The command is accepted only when it is addressed to this module (topic, `delivery`
   `unicast`/`broadcast`, `replyTopic`, exact `target`), not retained, at most 8 KiB, and on time
   (issued no later than now + 1 s, not expired, valid at most 30 s). Otherwise it gets no answer.
2. A `payload` that is not an object is answered `{"error": "invalid_payload"}`.
3. Otherwise the SDK fetches the twin again (one reload at a time, with the command's correlation
   id), calls every `on_twin_change` handler, and answers `{"result": {"reloaded": true}}`. If the
   fetch or a handler fails, it answers `{"error": "reload_failed"}`.
4. Replies go to `output/directmethod/<tenant>/<cluster>/<module>/res/<correlationId>`, QoS 0, and
   hold exactly `correlationId`, `target` and `result` or `error`. A reply is sent only while the
   client is connected and subscribed, and never after the command expired; it is never queued.

A command registered with `on_command` follows the same rules 1 and 4, then runs its handler as
described under `on_command` in the [API reference](#api-reference). A command
the module registers no handler for (`getValue`, say) is ignored and gets no answer.

## Security notes

- Certificates rotate: the MQTT client certificate and CA are re-read before every (re)connection,
  the twin certificate and CA on every `get_twin()` call. A rotated CA is added; the previous one
  stays trusted until the module restarts.
- Secrets are read from their file on every call and are never logged. Error messages name the
  secret only, never its value, and never a JSON parse error (which could quote the file).
- What the module may publish and read is enforced by the Superset broker's per-module access rules,
  which the Superset generates; the SDK only uses the module's own topics and its declared inputs.
- The client announces a 2 MiB + 1 KiB maximum packet size to the broker on CONNECT. paho enforces
  it only after a packet has been read, so the SDK relies on the broker (trusted, reached over mutual
  TLS) honouring it. Telemetry and commands over 8 KiB, and frames over 2 MiB, are then dropped
  before parsing.
- Frames are published only on the module's own frame topic and read only from
  `configuration.frameInputs`; the broker never forwards them off the cluster. Frame bytes are never
  logged.
- Errors from your handlers are logged by type only: their messages may quote values.
- Run your module the way the Superset does: as uid 10001, read-only root file system, no
  capabilities (see the example Dockerfile).

## Compatibility

- Broker connection mode `mutual-tls` only. `from_env()` refuses any other `mqtt.mode` with
  `UnsupportedModeError`.
- Python 3.10 or later (CI runs 3.10, 3.12 and 3.13), `paho-mqtt` 2.x, `linux/amd64` and `linux/arm64` images.

## Testing

Unit tests (no network, at least 90% line coverage enforced), type check and lint:

```sh
pip install -e ".[dev]"
pytest
mypy
ruff check . && ruff format --check .
```

The end-to-end test builds `examples/minimal`, starts a throwaway CA, an MQTT broker with a
default-deny access list and a module twin server on an internal Docker network, runs the module
the way the Superset does (uid 10001, read-only root, no capabilities) and checks telemetry,
health endpoints, flow metrics, reload answers and failures, a module command's answer, ignored
commands, dropped inputs and secret
handling. It needs Docker only, and removes everything it creates:

```sh
tests/e2e/run.sh
```

## Contributing

Issues and pull requests are welcome. Keep changes small, with unit tests for every new rule, and
run the commands of [Testing](#testing) before opening a pull request. Behaviour on the wire must
stay identical across the Python, TypeScript and Rust SDKs.

## License

Apache License 2.0, see [LICENSE](LICENSE).
