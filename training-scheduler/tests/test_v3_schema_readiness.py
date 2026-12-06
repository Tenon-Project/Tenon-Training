"""training-scheduler API V2 原子切换前的技术字段门禁。"""

from __future__ import annotations

import ast
from pathlib import Path
import shutil

import pytest
import yaml


pytestmark = pytest.mark.unit


PLUGIN_DIR = Path(__file__).resolve().parents[1]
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
_TECHNICAL_FIELD_MIGRATION_MODELS = (
    "GangSet",
    "GpuAllocation",
    "GpuDevice",
    "GpuResourcePool",
    "GpuResourcePoolDevice",
    "GpuResourcePoolNode",
    "QueueEntry",
)


def _hook_model_definitions() -> dict[str, dict[str, object]]:
    tree = ast.parse((PLUGIN_DIR / "backend" / "hooks.py").read_text(encoding="utf-8"))
    result: dict[str, dict[str, object]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or not node.decorator_list:
            continue
        decorator = node.decorator_list[0]
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Name) or decorator.func.id != "model":
            continue
        if len(decorator.keywords) != 1 or decorator.keywords[0].arg is not None:
            continue
        definition = ast.literal_eval(decorator.keywords[0].value)
        if isinstance(definition, dict) and isinstance(definition.get("name"), str):
            result[definition["name"]] = definition
    return result


def test_all_scheduler_models_expose_v3_version_and_idempotency_fields():
    definitions = _hook_model_definitions()

    assert tuple(sorted(definitions)) == _MODELS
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


def test_v3_technical_field_migration_depends_on_current_scheduler_head():
    migration_files = sorted((PLUGIN_DIR / "backend" / "plugin_migrations").glob("0003_auto_*.py"))
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0002_auto_20260713_201123"]
    operations = namespace["OPERATIONS"]
    assert len(operations) == 13
    assert {
        (operation["operation"], operation["model"], operation["field"])
        for operation in operations
    } == {
        ("add_field", model_name, "idempotency_key")
        for model_name in _TECHNICAL_FIELD_MIGRATION_MODELS
    } | {
        ("add_field", model_name, "version")
        for model_name in _TECHNICAL_FIELD_MIGRATION_MODELS
        if model_name != "GpuAllocation"
    }


def test_job_allocation_guard_migration_depends_on_v3_technical_fields():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0004_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0003_auto_20260714_161301"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "JobAllocationGuard"},
    ]
    model_state = {
        definition["name"]: definition
        for definition in namespace["PLUGIN_MODEL_STATE"]
    }
    guard = model_state["JobAllocationGuard"]
    assert guard["table"] == "job_allocation_guard"
    assert guard["fields"] == {
        "id": {"type": "uuid", "primary_key": True},
        "job_id": {"type": "uuid", "unique": True},
        "version": {"type": "bigint", "default": 1},
        "idempotency_key": {
            "type": "str", "max_length": 160, "unique": True,
        },
        "created_at": {"type": "datetime", "auto_now_add": True},
        "updated_at": {"type": "datetime", "auto_now": True},
    }
    assert guard["foreign_keys"] == {}
    assert guard["indexes"] == []
    assert guard["constraints"] == []


def test_maintenance_drain_lease_migration_follows_current_scheduler_head():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0005_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0004_auto_20260716_003328"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "MaintenanceDrainLease"},
    ]


def test_gang_member_state_fact_migration_follows_maintenance_lease():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0006_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0005_auto_20260716_043236"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "GangMemberStateFact"},
    ]


def test_gang_rendezvous_port_lease_migration_follows_member_facts():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0007_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0006_auto_20260717_021254"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "GangRendezvousPortLease"},
    ]


def test_gang_rendezvous_secret_binding_migration_follows_port_leases():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0008_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0007_auto_20260717_024100"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "GangRendezvousSecretBinding"},
    ]


def test_gang_secret_invalidation_migration_precedes_member_dispatch_plans():
    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0009_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0008_auto_20260717_043513"]
    assert namespace["OPERATIONS"] == [
        {
            "operation": "add_field",
            "model": "GangRendezvousSecretBinding",
            "field": "invalid_reason",
        },
        {
            "operation": "add_field",
            "model": "GangRendezvousSecretBinding",
            "field": "invalidated_at",
        },
        {
            "operation": "alter_field",
            "model": "GangRendezvousSecretBinding",
            "field": "state",
        },
    ]
    assert "GangMemberDispatchPlan" not in {
        definition["name"] for definition in namespace["PLUGIN_MODEL_STATE"]
    }


def test_gang_member_dispatch_plan_migration_is_current_generator_head(tmp_path):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    migration_files = sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("0010_auto_*.py")
    )
    assert len(migration_files) == 1
    namespace: dict[str, object] = {}
    exec(migration_files[0].read_text(encoding="utf-8"), namespace)

    assert namespace["DEPENDENCIES"] == ["0009_auto_20260717_060352"]
    assert namespace["OPERATIONS"] == [
        {"operation": "create_model", "model": "GangMemberDispatchPlan"},
    ]
    historical = next(model for model in namespace["PLUGIN_MODEL_STATE"] if model["name"] == "GangMemberDispatchPlan")
    assert "queue_entry_version" not in historical["fields"]
    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    definitions = normalize_database_models(manifest["database_models"])

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    for migration in sorted(
        (PLUGIN_DIR / "backend" / "plugin_migrations").glob("*.py")
    ):
        shutil.copy2(migration, copied_migration_dir / migration.name)
    assert generate_plugin_model_migration(
        "training-scheduler",
        tmp_path,
        definitions,
    ) == ""


def test_gang_secret_invalidation_schema_matches_hook_and_yaml():
    hook_definition = _hook_model_definitions()["GangRendezvousSecretBinding"]
    raw_manifest = yaml.safe_load(
        (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"),
    )
    yaml_definition = next(
        definition
        for definition in raw_manifest["database_models"]
        if definition["name"] == "GangRendezvousSecretBinding"
    )
    for key in ("name", "table", "fields", "indexes"):
        assert yaml_definition[key] == hook_definition[key]

    fields = hook_definition["fields"]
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
    fields = _hook_model_definitions()["GangSet"]["fields"]

    assert ["completed", "completed"] in fields["state"]["choices"]
    assert fields["members_completed"] == {"type": "int", "default": 0}
