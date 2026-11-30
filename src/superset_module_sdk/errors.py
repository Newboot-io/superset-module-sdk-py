"""Errors raised by the SDK. Every message names what failed, never a secret value."""


class SdkError(Exception):
    """Base class of every error this SDK raises; raised itself only by connect() after close()."""


class ConfigError(SdkError):
    """The module configuration (module.json) is missing, unreadable or invalid."""


class UnsupportedModeError(ConfigError):
    """The module configuration asks for an MQTT mode this SDK does not support."""


class SecretError(SdkError):
    """A secret is not declared, cannot be read, or is not a JSON string."""


class TwinError(SdkError):
    """The module twin could not be fetched or its answer is not valid."""


class TelemetryError(SdkError):
    """A telemetry message is not valid and was not sent."""


class FrameError(SdkError):
    """An image frame or its metadata is not valid and was not sent."""


class CommandError(SdkError):
    """A command handler cannot be registered (on_command), or a handler answers with an error
    code: raise CommandError("camera_offline") and the reply is {"error": "camera_offline"}. A code
    is 1 to 64 letters, digits, `_` or `-`; any other message answers "command_failed"."""
