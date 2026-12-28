"""调度器 schema 就绪门禁（training-core 0068 物化）。

原 training-scheduler 插件的 V2 原子切换门禁。并入 training-core 后调度器
表由核心迁移链的 0068 一次性物化，原先按插件自有链（0003–0010）逐条校验
「每步迁移精确且依赖前一步」的职责，已由 ``tests/test_v3_schema_gate.py``
的参数化精确用例覆盖（含 0068）；本文件在此之上保留调度器自己的语义门禁：
13 张既有表与 2 张计算容量表的并发/幂等字段形状，以及 0068 对 15 个模型
定义的完整携带。
"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


PLUGIN_DIR = plugin_paths_for(__file__).root
_MIGRATION_0068 = "0068_auto_20261210_142410.py"
_MODELS = (
    "GangMemberDispatchPlan",
    "GangMemberStateFact",
    "GangRendezvousPortLease",
    "GangRendezvousSecretBinding",
    "GangSet",
    "GpuAllocation",
    "GpuDevice",
    "GpuResourcePool",
    "GpuResourcePoolDevice",
    "GpuResourcePoolNode",
    "JobAllocationGuard",
    "MaintenanceDrainLease",
    "QueueEntry",
)
_COMPUTE_MODELS = (
    "NodeComputeGuard",
    "NodeComputeReservation",
)


def _contract_models() -> dict[str, dict[str, object]]:
    """取得调度器数据库模型的字段契约表。

    Returns:
        以模型名为键、字段声明字典为值的契约映射。
    """
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS_BY_NAME

    return SCHEDULER_DATABASE_MODELS_BY_NAME


def test_all_scheduler_models_expose_v3_version_and_idempotency_fields():
    """校验 13 张既有表与 2 张计算容量表都携带乐观版本号与幂等键字段。"""
    definitions = _contract_models()

    assert set(definitions) == set(_MODELS) | set(_COMPUTE_MODELS)
    for model_name in _MODELS:
        fields = definitions[model_name]["fields"]
        assert fields["version"] == (
            {"type": "int", "default": 0}
            if model_name == "GpuAllocation"
            else {"type": "bigint", "default": 1}
        )
        expected_idempotency = {
            "type": "str", "max_length": 160, "unique": True,
        }
        if model_name not in {
            "GangMemberDispatchPlan",
            "GangMemberStateFact",
            "GangRendezvousPortLease",
            "GangRendezvousSecretBinding",
            "JobAllocationGuard",
        }:
            expected_idempotency["null"] = True
        assert fields["idempotency_key"] == expected_idempotency
    for model_name in _COMPUTE_MODELS:
        fields = definitions[model_name]["fields"]
        assert fields["version"] == {"type": "bigint", "default": 1}
        assert fields["idempotency_key"] == {
            "type": "str", "max_length": 160, "unique": True,
        }


def test_training_core_0068_is_the_single_migration_materializing_scheduler_tables():
    """校验 0068 是训练核心链中唯一物化调度器表的迁移，且携带全部模型定义。"""
    from src.apps.plugin.core.database import normalize_database_models
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    migration_path = PLUGIN_DIR / "backend" / "plugin_migrations" / _MIGRATION_0068
    tree = ast.parse(migration_path.read_text(encoding="utf-8"))
    assignments: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                assignments[target.id] = ast.literal_eval(node.value)

    assert assignments["PLUGIN_ID"] == "training-core"
    assert assignments["DEPENDENCIES"] == ["0067_auto_20261125_030750"]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": model_name}
        for model_name in sorted(_MODELS + _COMPUTE_MODELS)
    ]

    state_by_name = {
        str(model["name"]): model
        for model in normalize_database_models(assignments["PLUGIN_MODEL_STATE"])
    }
    expected = {
        model["name"]: model
        for model in normalize_database_models(SCHEDULER_DATABASE_MODELS)
    }
    assert expected.keys() <= state_by_name.keys()
    assert {
        name: state_by_name[name] for name in expected
    } == expected

    # 自成一体：核心迁移链不再保留旧插件 0001-0012 的调度器链。
    legacy_chain = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("00[01][0-9]_auto_*.py")
    )
    assert [path for path in legacy_chain if "scheduler" in path.read_text(encoding="utf-8").lower()] == []


def test_gang_secret_invalidation_contract_shape():
    """Secret 失效语义（choices/null）是契约对外承诺的一部分。"""
    definition = _contract_models()["GangRendezvousSecretBinding"]

    fields = definition["fields"]
    assert fields["state"]["choices"] == [
        ["active", "active"],
        ["released", "released"],
        ["invalid", "invalid"],
    ]
    assert fields["invalid_reason"]["null"] is True
    assert fields["invalid_reason"]["choices"] == [
        ["missing", "missing"],
        ["expired", "expired"],
        ["replaced", "replaced"],
        ["stale", "stale"],
    ]
    assert fields["invalidated_at"]["null"] is True


def test_gang_model_declares_completion_state_and_member_counter():
    """校验 GangSet 声明完成态与已完成成员计数字段。"""
    fields = _contract_models()["GangSet"]["fields"]

    assert ["completed", "completed"] in fields["state"]["choices"]
    assert fields["members_completed"] == {"type": "int", "default": 0}
