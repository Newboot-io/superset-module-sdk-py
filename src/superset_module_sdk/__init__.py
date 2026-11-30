"""Superset module SDK: fetch the module twin, read secrets, send and receive telemetry and image
frames, answer the superset's reload command and the module's own commands, with the flow metrics
the Newboot console reads."""

from .client import MAX_COMMANDS_IN_FLIGHT, ModuleClient
from .config import ModuleConfig, MqttSettings, Target, TwinSettings
from .errors import (
    CommandError,
    ConfigError,
    FrameError,
    SdkError,
    SecretError,
    TelemetryError,
    TwinError,
    UnsupportedModeError,
)
from .flow import METRICS_CONTENT_TYPE, Flow, FlowOperation
from .messages import Command, Frame, Telemetry
from .twin import ModuleTwin

__version__ = "0.3.0"

__all__ = [
    "Command",
    "CommandError",
    "ConfigError",
    "Flow",
    "FlowOperation",
    "Frame",
    "FrameError",
    "MAX_COMMANDS_IN_FLIGHT",
    "METRICS_CONTENT_TYPE",
    "ModuleClient",
    "ModuleConfig",
    "SdkError",
    "ModuleTwin",
    "MqttSettings",
    "SecretError",
    "Target",
    "Telemetry",
    "TelemetryError",
    "TwinError",
    "TwinSettings",
    "UnsupportedModeError",
    "__version__",
]
