"""Provider choice, CPU fallback and thread count, with a stand-in for the CUDA driver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from providers import (
    ARENA_EXTEND_OPTION,
    ARENA_EXTEND_SAME_AS_REQUESTED,
    CPU_PROVIDER,
    CUDA_DRIVER_LIBRARY,
    CUDA_PROVIDER,
    CUDA_SUCCESS,
    DEVICE_ID_OPTION,
    GPU_DEVICE_ID,
    GPU_MEM_LIMIT_BYTES,
    GPU_MEM_LIMIT_MIB,
    GPU_MEM_LIMIT_OPTION,
    MIB,
    MIN_THREADS,
    NO_DEVICES,
    REASON_DRIVER_ERROR,
    REASON_NO_DEVICE,
    REASON_NO_DRIVER,
    REASON_NOT_IN_BUILD,
    REASON_PROVIDER_FAILED,
    GpuProbe,
    ProviderPlan,
    cpu_threads,
    cuda_options,
    placement,
    plan_providers,
    probe_gpu,
)

ONE_GPU = 1
CUDA_ERROR_NO_DEVICE = 100  # CUresult CUDA_ERROR_NO_DEVICE
CUDA_ERROR_NOT_INITIALIZED = 3  # CUresult CUDA_ERROR_NOT_INITIALIZED
HOST_CPUS = 14
FOUR_CPUS = 4
HALF_CPU = 0.5
ONE_AND_A_HALF_CPUS = 1.5
ONE_THREAD = 1
NO_HOST_CPUS = 0
OVERSUBSCRIBED_CPUS = HOST_CPUS * 2
PERIOD_US = 100_000
SECRET_PATH = "/secret/path/libcuda.so.1"
BOTH_PROVIDERS = [CUDA_PROVIDER, CPU_PROVIDER]
CPU_ONLY = [CPU_PROVIDER]
GPU_FOUND = GpuProbe(devices=ONE_GPU, reason=None)
NO_GPU = GpuProbe(devices=NO_DEVICES, reason=f"{REASON_NO_DRIVER} (OSError)")
EXPECTED_CAP_MIB = 1024  # 1 GiB


@dataclass
class FakeDriver:
    """The CUDA driver API's two calls, returning the given CUresult codes."""

    count: int = ONE_GPU
    count_status: int = CUDA_SUCCESS
    init_status: int = CUDA_SUCCESS

    def cuInit(self, flags: int) -> int:  # noqa: N802 (the driver API's name)
        return self.init_status

    def cuDeviceGetCount(self, count: Any) -> int:  # noqa: N802 (the driver API's name)
        count._obj.value = self.count
        return self.count_status


def loader(driver: FakeDriver) -> Any:
    def load(name: str) -> FakeDriver:
        assert name == CUDA_DRIVER_LIBRARY
        return driver

    return load


def missing(name: str) -> Any:
    raise OSError(f"{SECRET_PATH}: cannot open shared object file")


def quota(cpus: float) -> str:
    return f"{int(cpus * PERIOD_US)} {PERIOD_US}\n"


def test_the_vram_cap_is_one_gib() -> None:
    assert GPU_MEM_LIMIT_MIB == EXPECTED_CAP_MIB
    assert GPU_MEM_LIMIT_BYTES == EXPECTED_CAP_MIB * MIB


def test_cuda_options_cap_the_arena_and_grow_it_only_as_needed() -> None:
    assert cuda_options() == {
        ARENA_EXTEND_OPTION: ARENA_EXTEND_SAME_AS_REQUESTED,
        DEVICE_ID_OPTION: str(GPU_DEVICE_ID),
        GPU_MEM_LIMIT_OPTION: str(GPU_MEM_LIMIT_BYTES),
    }


def test_probe_counts_the_gpus() -> None:
    assert probe_gpu(load=loader(FakeDriver())) == GPU_FOUND


def test_probe_without_driver_reports_the_error_type_only() -> None:
    probe = probe_gpu(load=missing)
    assert probe == NO_GPU
    assert SECRET_PATH not in str(probe.reason)


def test_probe_reports_a_driver_that_does_not_start() -> None:
    probe = probe_gpu(load=loader(FakeDriver(init_status=CUDA_ERROR_NOT_INITIALIZED)))
    assert probe.devices == NO_DEVICES
    assert probe.reason == f"{REASON_DRIVER_ERROR} (CUresult {CUDA_ERROR_NOT_INITIALIZED})"


def test_probe_reports_a_failed_device_count() -> None:
    probe = probe_gpu(load=loader(FakeDriver(count_status=CUDA_ERROR_NO_DEVICE)))
    assert probe.reason == f"{REASON_DRIVER_ERROR} (CUresult {CUDA_ERROR_NO_DEVICE})"


def test_probe_reports_no_device() -> None:
    probe = probe_gpu(load=loader(FakeDriver(count=NO_DEVICES)))
    assert probe == GpuProbe(devices=NO_DEVICES, reason=REASON_NO_DEVICE)


def test_cuda_first_with_the_cpu_as_fallback_when_a_gpu_is_visible() -> None:
    plan = plan_providers(available=BOTH_PROVIDERS, probe=GPU_FOUND)
    assert plan == ProviderPlan(options=[cuda_options(), {}], providers=BOTH_PROVIDERS, reason=None)


def test_cpu_alone_without_gpu() -> None:
    plan = plan_providers(available=BOTH_PROVIDERS, probe=NO_GPU)
    assert plan == ProviderPlan(options=[{}], providers=CPU_ONLY, reason=NO_GPU.reason)


def test_cpu_alone_with_zero_devices_and_no_reason() -> None:
    probe = GpuProbe(devices=NO_DEVICES, reason=None)
    plan = plan_providers(available=BOTH_PROVIDERS, probe=probe)
    assert plan.providers == CPU_ONLY
    assert plan.reason == REASON_NO_DEVICE


def test_cpu_alone_when_the_build_has_no_cuda_provider() -> None:
    plan = plan_providers(available=CPU_ONLY, probe=GPU_FOUND)
    assert plan == ProviderPlan(options=[{}], providers=CPU_ONLY, reason=REASON_NOT_IN_BUILD)


def test_placement_on_the_gpu() -> None:
    plan = plan_providers(available=BOTH_PROVIDERS, probe=GPU_FOUND)
    where = placement(plan=plan, session_providers=BOTH_PROVIDERS, threads=FOUR_CPUS)
    assert where.provider == CUDA_PROVIDER
    assert where.reason is None
    assert f"{GPU_MEM_LIMIT_MIB} MiB" in where.describe()


def test_placement_detects_onnxruntime_falling_back_to_the_cpu() -> None:
    plan = plan_providers(available=BOTH_PROVIDERS, probe=GPU_FOUND)
    where = placement(plan=plan, session_providers=CPU_ONLY, threads=FOUR_CPUS)
    assert where.provider == CPU_PROVIDER
    assert where.reason == REASON_PROVIDER_FAILED
    assert REASON_PROVIDER_FAILED in where.describe()


def test_placement_on_the_cpu_keeps_the_plan_reason_and_threads() -> None:
    plan = plan_providers(available=BOTH_PROVIDERS, probe=NO_GPU)
    where = placement(plan=plan, session_providers=CPU_ONLY, threads=FOUR_CPUS)
    assert where.reason == NO_GPU.reason
    assert f"threads: {FOUR_CPUS}" in where.describe()
    assert str(NO_GPU.reason) in where.describe()


@pytest.mark.parametrize(
    ("cpus", "threads"),
    [
        (HALF_CPU, MIN_THREADS),
        (ONE_AND_A_HALF_CPUS, ONE_THREAD),
        (FOUR_CPUS, FOUR_CPUS),
        (OVERSUBSCRIBED_CPUS, HOST_CPUS),
    ],
)
def test_threads_follow_the_cpu_quota_rounded_down_and_bounded(cpus: float, threads: int) -> None:
    assert cpu_threads(cpu_max=quota(cpus), host_cpus=HOST_CPUS) == threads


@pytest.mark.parametrize(
    "cpu_max",
    [None, f"max {PERIOD_US}\n", "", "garbage", f"{PERIOD_US}", f"x {PERIOD_US}", f"0 {PERIOD_US}"],
)
def test_threads_fall_back_to_the_host_without_a_usable_limit(cpu_max: str | None) -> None:
    assert cpu_threads(cpu_max=cpu_max, host_cpus=HOST_CPUS) == HOST_CPUS


def test_threads_are_at_least_one() -> None:
    assert cpu_threads(cpu_max=None, host_cpus=NO_HOST_CPUS) == MIN_THREADS
