"""Where the classifier runs its model: the GPU through ONNX Runtime's CUDA provider when the
container has one, else the CPU, with as many threads as the container's CPU limit allows. Pure
logic, free of onnxruntime: the driver is passed in, so the unit tests need no GPU."""

from __future__ import annotations

import ctypes
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

CPU_PROVIDER = "CPUExecutionProvider"
CUDA_PROVIDER = "CUDAExecutionProvider"

# The CUDA provider's options, as strings (ONNX Runtime's form). The classifier shares the GPU
# with inspection-report's Gemma, and time-slicing does not isolate VRAM: its memory arena is
# capped, and grows by what each allocation needs, not by doubling.
GPU_DEVICE_ID = 0
MIB = 1024 * 1024
GPU_MEM_LIMIT_MIB = 1024
GPU_MEM_LIMIT_BYTES = GPU_MEM_LIMIT_MIB * MIB
ARENA_EXTEND_SAME_AS_REQUESTED = "kSameAsRequested"
ARENA_EXTEND_OPTION = "arena_extend_strategy"
DEVICE_ID_OPTION = "device_id"
GPU_MEM_LIMIT_OPTION = "gpu_mem_limit"

# The NVIDIA driver library that the NVIDIA container runtime mounts into a GPU container, and
# the two driver API calls that count its devices.
CUDA_DRIVER_LIBRARY = "libcuda.so.1"
CUDA_INIT_FLAGS = 0
CUDA_SUCCESS = 0
NO_DEVICES = 0

# cgroup v2's CPU limit, in cpu.max: "<quota> <period>" in microseconds, or "max <period>".
CPU_MAX_PATH = "/sys/fs/cgroup/cpu.max"
CPU_MAX_FIELDS = 2
UNLIMITED_QUOTA = "max"
MIN_THREADS = 1

# Why the model runs on the CPU: fixed text, logged with an error type at most, never a message.
REASON_DRIVER_ERROR = "the CUDA driver did not start"
REASON_NO_DEVICE = "no GPU visible to the container"
REASON_NO_DRIVER = "no NVIDIA driver in the container"
REASON_NOT_IN_BUILD = "the CUDA provider is not in this onnxruntime build"
REASON_PROVIDER_FAILED = "the CUDA provider did not start"


@dataclass(frozen=True)
class GpuProbe:
    """What the NVIDIA driver reports: the number of GPUs, or why there is none."""

    devices: int
    reason: str | None


@dataclass(frozen=True)
class ProviderPlan:
    """The providers to ask ONNX Runtime for, in order, with their options, and why the CPU
    alone when it is (None when the CUDA provider is asked for)."""

    options: list[dict[str, str]]
    providers: list[str]
    reason: str | None


@dataclass(frozen=True)
class Placement:
    """Where the session actually runs, and why the CPU when the GPU was not used."""

    provider: str
    reason: str | None
    threads: int

    def describe(self) -> str:
        """One log line: the provider, the VRAM cap or the CPU threads, and the reason."""
        if self.provider == CUDA_PROVIDER:
            return (
                f"inference on the GPU ({CUDA_PROVIDER}, device {GPU_DEVICE_ID}, "
                f"VRAM arena capped at {GPU_MEM_LIMIT_MIB} MiB)"
            )
        because = f": {self.reason}" if self.reason else ""
        return f"inference on the CPU ({CPU_PROVIDER}, threads: {self.threads}){because}"


def probe_gpu(*, load: Callable[[str], Any]) -> GpuProbe:
    """Counts the GPUs through the CUDA driver API. `load` opens a shared library (ctypes.CDLL);
    a failure is reported by its type, never its message."""
    try:
        driver = load(CUDA_DRIVER_LIBRARY)
    except OSError as error:
        return GpuProbe(devices=NO_DEVICES, reason=f"{REASON_NO_DRIVER} ({type(error).__name__})")
    count = ctypes.c_int(NO_DEVICES)
    status = driver.cuInit(CUDA_INIT_FLAGS)
    if status == CUDA_SUCCESS:
        status = driver.cuDeviceGetCount(ctypes.byref(count))
    if status != CUDA_SUCCESS:
        return GpuProbe(devices=NO_DEVICES, reason=f"{REASON_DRIVER_ERROR} (CUresult {status})")
    if count.value <= NO_DEVICES:
        return GpuProbe(devices=NO_DEVICES, reason=REASON_NO_DEVICE)
    return GpuProbe(devices=count.value, reason=None)


def cuda_options() -> dict[str, str]:
    """The CUDA provider's options: device 0, a capped arena that grows only as needed."""
    return {
        ARENA_EXTEND_OPTION: ARENA_EXTEND_SAME_AS_REQUESTED,
        DEVICE_ID_OPTION: str(GPU_DEVICE_ID),
        GPU_MEM_LIMIT_OPTION: str(GPU_MEM_LIMIT_BYTES),
    }


def plan_providers(*, available: Collection[str], probe: GpuProbe) -> ProviderPlan:
    """The CUDA provider first, the CPU as fallback, when the build has it and a GPU is
    visible; else the CPU alone, with the reason."""
    if CUDA_PROVIDER not in available:
        return ProviderPlan(options=[{}], providers=[CPU_PROVIDER], reason=REASON_NOT_IN_BUILD)
    if probe.reason is not None or probe.devices <= NO_DEVICES:
        return ProviderPlan(
            options=[{}], providers=[CPU_PROVIDER], reason=probe.reason or REASON_NO_DEVICE
        )
    return ProviderPlan(
        options=[cuda_options(), {}], providers=[CUDA_PROVIDER, CPU_PROVIDER], reason=None
    )


def placement(*, plan: ProviderPlan, session_providers: Sequence[str], threads: int) -> Placement:
    """Where the session runs: ONNX Runtime falls back to the CPU, without raising, when the
    CUDA provider asked for does not start (a missing CUDA library, a driver too old)."""
    if session_providers and session_providers[0] == CUDA_PROVIDER:
        return Placement(provider=CUDA_PROVIDER, reason=None, threads=threads)
    reason = plan.reason if plan.reason is not None else REASON_PROVIDER_FAILED
    return Placement(provider=CPU_PROVIDER, reason=reason, threads=threads)


def cpu_threads(*, cpu_max: str | None, host_cpus: int) -> int:
    """ONNX Runtime's intra-op threads: the container's CPU limit (cgroup v2 cpu.max, rounded
    down, at least 1) rather than the host's cores, so a limited container is not throttled. The
    host's usable CPUs when there is no limit or it cannot be read."""
    host = max(MIN_THREADS, host_cpus)
    if cpu_max is None:
        return host
    fields = cpu_max.split()
    if len(fields) != CPU_MAX_FIELDS or fields[0] == UNLIMITED_QUOTA:
        return host
    try:
        quota, period = int(fields[0]), int(fields[1])
    except ValueError:
        return host
    if quota <= 0 or period <= 0:
        return host
    return max(MIN_THREADS, min(host, quota // period))
