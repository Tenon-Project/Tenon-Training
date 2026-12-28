"""训练核心切换 API v2 前的写模型 schema 门禁。"""

from __future__ import annotations

from collections.abc import Mapping, Set


_WRITE_CONCURRENCY_FIELDS: Mapping[str, frozenset[str]] = {
    "ExperimentReport": frozenset({"version", "idempotency_key"}),
    "RunSavedView": frozenset({"version", "idempotency_key"}),
    "RunComparisonSet": frozenset({"version", "idempotency_key"}),
    "TrainingJobAttempt": frozenset({"version"}),
    "JobOutboxEvent": frozenset({"version", "idempotency_key"}),
}


def _assert_required_fields(
    *,
    source: Mapping[str, Set[str]],
    source_name: str,
) -> None:
    """校验给定模型快照包含全部必需的乐观并发与幂等字段。

    Args:
        source: 模型名到字段集合的映射。
        source_name: 快照来源名称（用于错误信息）。

    Raises:
        ValueError: 模型缺失或字段不全时抛出。
    """
    for model_name, required_fields in _WRITE_CONCURRENCY_FIELDS.items():
        actual_fields = source.get(model_name)
        if actual_fields is None:
            raise ValueError(f"{model_name} 缺少 V2 {source_name}定义")
        missing = required_fields - frozenset(str(field) for field in actual_fields)
        if missing:
            raise ValueError(
                f"{model_name} 的 V2 {source_name}缺少字段: {', '.join(sorted(missing))}",
            )


def assert_v2_write_schema(
    *,
    api_version: object,
    models: Mapping[str, Set[str]],
    migration_models: Mapping[str, Set[str]] | None = None,
) -> None:
    """拒绝缺少乐观并发和幂等字段的训练核心 API v2 切换。

    Args:
        api_version: 目标 API 版本（仅版本 2 触发校验）。
        models: 当前写模型字段快照。
        migration_models: 迁移侧写模型字段快照（必填）。

    Raises:
        ValueError: API 版本为 2 且模型/迁移快照缺少必需字段时抛出。
    """
    if int(api_version) != 2:
        return
    _assert_required_fields(source=models, source_name="写模型")
    if migration_models is None:
        raise ValueError("V2 切换缺少写模型迁移快照")
    _assert_required_fields(source=migration_models, source_name="迁移快照")


__all__ = ("assert_v2_write_schema",)
