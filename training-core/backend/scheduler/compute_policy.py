"""新任务的 CPU/内存预留与 Runner 上限共用的计算规格策略。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING
from collections.abc import Mapping

from .compute_resources import ComputeCapacityUnavailable, ComputeResources

GIB = 1024**3
DEFAULT_STORAGE_GIB = 20
DEFAULT_STORAGE_BYTES = DEFAULT_STORAGE_GIB * GIB
MIB = 1024**2
# 与既有 venv runner restricted 默认值一致；也作为新 Docker 自动任务上限。
AUTO_CPU_CORES = 4
AUTO_MEMORY_BYTES = 8 * GIB


def _positive(value: object, label: str) -> Decimal:
    """把值解析为有限正 Decimal；无效或非正抛容量不可用。"""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ComputeCapacityUnavailable(f"{label} 无效") from exc
    if not number.is_finite() or number <= 0:
        raise ComputeCapacityUnavailable(f"{label} 必须大于零")
    return number


def preset_limits(env: Mapping[str, object]) -> tuple[Decimal, int]:
    """读取已发布预设上的实际限制或统一自动默认值。"""
    kind = env.get("kind")
    if kind == "venv":
        raw = env.get("isolation")
        if raw is not None and not isinstance(raw, Mapping):
            raise ComputeCapacityUnavailable("venv 隔离规格无效")
        isolation = raw or {}
        raw_cpu, raw_memory = isolation.get("cpu_limit_percent"), isolation.get("memory_limit_mb")
        percent = _positive(400 if raw_cpu in (None, "") else raw_cpu, "CPU 百分比")
        memory = _positive(8192 if raw_memory in (None, "") else raw_memory, "内存 MiB")
        if percent != int(percent) or memory != int(memory) or percent > 3200 or not 128 <= memory <= 1048576:
            raise ComputeCapacityUnavailable("venv 隔离规格超出 Runner 支持范围")
        return percent / 100, int(memory) * MIB
    if kind == "docker":
        cpu = env.get("cpu_limit_cores")
        memory = env.get("memory_limit_bytes")
        return (
            _positive(cpu, "CPU 核数") if cpu not in (None, "") else Decimal(AUTO_CPU_CORES),
            int(_positive(memory, "内存字节")) if memory not in (None, "") else AUTO_MEMORY_BYTES,
        )
    raise ComputeCapacityUnavailable("当前 Runner 不支持自动 CPU 和内存规格")


def resolve_compute(
    env: Mapping[str, object], explicit: ComputeResources | None, model: str,
    *, storage_gib_limit: object = None, storage_gib: object = DEFAULT_STORAGE_GIB,
    cpu_limit: int | None = None, memory_gib_limit: object = None, cpu_model_limit: str = "",
) -> tuple[ComputeResources, str]:
    """优先保留显式任务规格；自动规格受预设与资源池上限约束。"""
    if model and cpu_model_limit and model.casefold() != cpu_model_limit.casefold():
        raise ComputeCapacityUnavailable("CPU 型号不符合用户资源池限制")
    model = model or cpu_model_limit
    storage = explicit.storage_bytes if explicit and explicit.storage_bytes else int(_positive(storage_gib, "存储空间") * GIB)
    if not 0 < storage < 2**63:
        raise ComputeCapacityUnavailable("存储空间无效")
    if storage_gib_limit is not None and storage > _positive(storage_gib_limit, "用户存储上限") * GIB:
        raise ComputeCapacityUnavailable("存储请求超出用户资源池上限")
    memory_ceiling = None if memory_gib_limit is None else int(_positive(memory_gib_limit, "用户内存上限") * GIB)
    cpu_ceiling = None if cpu_limit is None else _positive(cpu_limit, "用户 CPU 上限")
    if explicit is not None:
        if (cpu_ceiling is not None and explicit.cpu_count > cpu_ceiling) or (memory_ceiling is not None and explicit.memory_bytes > memory_ceiling):
            raise ComputeCapacityUnavailable("显式 CPU 或内存请求超出用户资源池上限")
        if env.get("kind") == "venv" and (explicit.cpu_count > 32 or explicit.memory_bytes > 1048576 * MIB):
            raise ComputeCapacityUnavailable("显式 CPU 或内存请求超出 venv Runner 支持范围")
        return ComputeResources(explicit.cpu_count, explicit.memory_bytes, storage), model
    cpu, memory = preset_limits(env)
    if cpu_ceiling is not None:
        cpu = min(cpu, cpu_ceiling)
    if memory_ceiling is not None:
        memory = min(memory, memory_ceiling)
    if env.get("kind") == "venv":
        memory = memory // MIB * MIB
        if memory < 128 * MIB:
            raise ComputeCapacityUnavailable("用户内存上限不足以运行 venv 隔离")
    if memory <= 0:
        raise ComputeCapacityUnavailable("用户内存上限不足以运行任务")
    return ComputeResources(int(cpu.to_integral_value(rounding=ROUND_CEILING)), memory, storage), model


def apply_compute_limits(env: dict[str, object], reservation: ComputeResources, *, explicit: bool) -> None:
    """将真实事务预留写入 Runner；保留自动预设的分数 CPU 上限。"""
    cpu = Decimal(reservation.cpu_count)
    memory = reservation.memory_bytes
    if not explicit:
        preset_cpu, preset_memory = preset_limits(env)
        cpu, memory = min(cpu, preset_cpu), min(memory, preset_memory)
    if env["kind"] == "docker":
        env["cpu_limit_cores"] = float(cpu)
        env["memory_limit_bytes"] = memory
    elif env["kind"] == "venv":
        env["isolation"] = {
            **dict(env.get("isolation") or {}),
            "mode": "restricted",
            "cpu_limit_percent": int(cpu * 100),
            "memory_limit_mb": memory // MIB,
        }
    else:
        raise ComputeCapacityUnavailable("当前 Runner 不支持 CPU 和内存限额")
