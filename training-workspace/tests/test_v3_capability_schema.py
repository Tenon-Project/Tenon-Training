from __future__ import annotations

import ast
import copy
from datetime import datetime, timezone
from pathlib import Path
import shutil
import uuid

import pytest


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _migration_assignments(path: Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    assignments: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                assignments[target.id] = ast.literal_eval(node.value)
    return assignments


def test_capability_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS

    migration_dir = PLUGIN_ROOT / "backend" / "plugin_migrations"
    migrations = sorted(migration_dir.glob("[0-9][0-9][0-9][0-9]_*.py"))
    generated = [path for path in migrations if path.name.startswith("0014_auto_")]

    assert len(generated) == 1
    generated_index = migrations.index(generated[0])
    assert generated_index > 0
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [migrations[generated_index - 1].stem]
    assert assignments["OPERATIONS"] == [
        {
            "operation": "add_field",
            "model": "WorkspaceCapabilityGrant",
            "field": "idempotency_key",
        },
        {
            "operation": "add_field",
            "model": "WorkspaceCapabilityGrant",
            "field": "version",
        },
    ]

    expected_state = assignments["PLUGIN_MODEL_STATE"]
    capability = next(
        model
        for model in expected_state
        if model["name"] == "WorkspaceCapabilityGrant"
    )
    assert capability["fields"]["version"] == {
        "type": "bigint",
        "default": 0,
    }
    assert capability["fields"]["idempotency_key"] == {
        "type": "str",
        "max_length": 160,
        "null": True,
        "unique": True,
    }

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    for migration in migrations:
        shutil.copy2(migration, copied_migration_dir / migration.name)
    assert generate_plugin_model_migration(
        "training-workspace",
        tmp_path,
        normalize_database_models(DATABASE_MODELS),
    ) == ""


def test_capability_durability_fields_build_exact_django_fields():
    from django.db import models
    from django.db.models import NOT_PROVIDED

    from src.apps.plugin.core.database import _field_from_definition

    version_field = _field_from_definition(
        "version",
        {"type": "bigint", "default": 0},
    )
    assert type(version_field) is models.BigIntegerField
    assert type(version_field.default) is int
    assert version_field.default == 0

    idempotency_field = _field_from_definition(
        "idempotency_key",
        {
            "type": "str",
            "max_length": 160,
            "null": True,
            "unique": True,
        },
    )
    assert type(idempotency_field) is models.CharField
    assert idempotency_field.max_length == 160
    assert idempotency_field.null is True
    assert idempotency_field.unique is True
    assert idempotency_field.default is NOT_PROVIDED


@pytest.mark.parametrize('filename,dependency,operations', [
    ('0033_auto_workspace_code_access_policy.py', '0032_auto_20260826_195143', [
        {'operation': 'create_model', 'model': 'WorkspaceCodeAccessPolicy'},
    ]),
    ('0034_auto_capability_secret_claims.py', '0033_auto_workspace_code_access_policy', [
        {'operation': 'add_field', 'model': 'WorkspaceCapabilityGrant', 'field': 'secret_claim_id'},
        {'operation': 'add_field', 'model': 'WorkspaceCapabilityGrant', 'field': 'secret_claim_generation'},
        {'operation': 'add_field', 'model': 'WorkspaceCapabilityGrant', 'field': 'secret_deleted_at'},
    ]),
    ('0035_auto_capability_intent_checkpoint.py', '0034_auto_capability_secret_claims', [
        {'operation': 'add_field', 'model': 'WorkspaceOperation', 'field': 'capability_cleanup_state'},
    ]),
    ('0036_auto_runtime_start_cleanup.py', '0035_auto_capability_intent_checkpoint', [
        {'operation': 'add_field', 'model': 'WorkspaceOperation', 'field': 'runtime_start_cleanup_state'},
    ]),
    ('0037_auto_20261223_064106.py', '0036_auto_runtime_start_cleanup', [
        {'operation': 'create_model', 'model': 'WorkspaceEnv' + suffix}
        for suffix in ('Attempt', 'Build', 'Head', 'Outbox', 'Preview', 'Request', 'Revision', 'Target')
    ]),
    ('0038_auto_20261223_090321.py', '0037_auto_20261223_064106', [
        {'operation': 'add_field', 'model': 'WorkspaceEnvAttempt', 'field': 'image_digest'},
    ]),
    ('0039_auto_20261223_092408.py', '0038_auto_20261223_090321', [
        {'operation': 'add_field', 'model': model, 'field': field}
        for model, fields in (
            ('Workspace', ('desired_disk_bytes', 'storage_recovery_mode')),
            ('WorkspaceEnvAttempt', ('stage',)),
            ('WorkspaceEnvPreview', ('pool_id',)),
            ('WorkspaceEnvTarget', ('image_digest',)),
            ('WorkspaceImageBinding', ('active_revision_id', 'pending_revision_id', 'resolved_arch')),
            ('WorkspaceOperation', ('arch', 'artifact_id', 'env_revision_id', 'resource_snapshot_json')),
            ('WorkspaceRuntimeTemplateVersion', ('base_image_digest', 'lock_ref', 'origin', 'recipe_hash', 'scan_ref', 'startup_digest')),
        ) for field in fields
    ]),
    ('0040_auto_20261223_092511.py', '0039_auto_20261223_092408', [
        {'operation': 'add_field', 'model': 'Workspace', 'field': 'volume_capacity_bytes'},
    ]),
    ('0041_auto_20261223_110424.py', '0040_auto_20261223_092511', [
        {'operation': 'alter_field', 'model': model, 'field': field}
        for model, fields in (
            ('Workspace', ('storage_recovery_mode',)),
            ('WorkspaceImageBinding', ('resolved_arch',)),
            ('WorkspaceOperation', ('arch', 'resource_snapshot_json')),
            ('WorkspaceRuntimeTemplateVersion', ('base_image_digest', 'lock_ref', 'origin', 'recipe_hash', 'scan_ref', 'startup_digest')),
        ) for field in fields
    ]),
    ('0042_auto_20261223_122018.py', '0041_auto_20261223_110424', [
        {'operation': 'add_field', 'model': 'WorkspaceEnvRequest', 'field': 'guard_kind'},
    ]),
])
def test_code_access_and_recovery_migrations_are_discovered_exact_and_idempotent(tmp_path, filename, dependency, operations):
    """冻结状态、完整依赖与宿主实际文件发现使用同一迁移链。"""
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import _migration_files, generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS

    migration = PLUGIN_ROOT / 'backend' / 'plugin_migrations' / filename
    assignments = _migration_assignments(migration)
    assert migration in _migration_files(PLUGIN_ROOT)
    assert assignments['PLUGIN_ID'] == 'training-workspace'
    assert assignments['DEPENDENCIES'] == [dependency]
    assert assignments['OPERATIONS'] == operations
    expected = {item['name']: item for item in copy.deepcopy(normalize_database_models(DATABASE_MODELS))}
    number = int(filename[:4])
    def remove_fields(model, names):
        declaration = expected[model]
        for name in names:
            declaration["fields"].pop(name)
            access = declaration.get("access", {})
            for key in ("readable_fields", "writable_fields"):
                if name in access.get(key, []):
                    access[key].remove(name)
            access.get("filters", {}).pop(name, None)
    if number < 42:
        remove_fields("WorkspaceEnvRequest", ("guard_kind",))
    if number < 41:
        # 0041 retained the database defaults during a rolling deployment.
        for model, fields in (
            ("Workspace", ("storage_recovery_mode",)),
            ("WorkspaceImageBinding", ("resolved_arch",)),
            ("WorkspaceOperation", ("arch", "resource_snapshot_json")),
            ("WorkspaceRuntimeTemplateVersion", ("base_image_digest", "lock_ref", "origin", "recipe_hash", "scan_ref", "startup_digest")),
        ):
            for field in fields:
                assert expected[model]["fields"][field].pop("retain_db_default") is True
    if number < 40:
        remove_fields("Workspace", ("volume_capacity_bytes",))
    if number < 39:
        remove_fields("Workspace", ("desired_disk_bytes", "storage_recovery_mode"))
        remove_fields("WorkspaceEnvAttempt", ("stage",))
        remove_fields("WorkspaceEnvPreview", ("pool_id",))
        remove_fields("WorkspaceEnvTarget", ("image_digest",))
        remove_fields("WorkspaceImageBinding", ("active_revision_id", "pending_revision_id", "resolved_arch"))
        remove_fields("WorkspaceOperation", ("arch", "artifact_id", "env_revision_id", "resource_snapshot_json"))
        remove_fields("WorkspaceRuntimeTemplateVersion", ("base_image_digest", "lock_ref", "origin", "recipe_hash", "scan_ref", "startup_digest"))
    if number == 37:
        expected['WorkspaceEnvAttempt']['fields'].pop('image_digest')
    if number < 37:
        for suffix in ('Attempt', 'Build', 'Head', 'Outbox', 'Preview', 'Request', 'Revision', 'Target'):
            expected.pop('WorkspaceEnv' + suffix)
    if number < 36:
        expected['WorkspaceOperation']['fields'].pop('runtime_start_cleanup_state')
    if number < 35:
        expected['WorkspaceOperation']['fields'].pop('capability_cleanup_state')
    if number < 34:
        expected['WorkspaceCapabilityGrant']['fields'].pop('secret_claim_id')
        expected['WorkspaceCapabilityGrant']['fields'].pop('secret_claim_generation')
        expected['WorkspaceCapabilityGrant']['fields'].pop('secret_deleted_at')
    state = sorted(expected.values(), key=lambda item: item['name'])
    actual = sorted(normalize_database_models(assignments['PLUGIN_MODEL_STATE']), key=lambda item: item['name'])
    assert actual == state
    directory = tmp_path / 'backend' / 'plugin_migrations'
    directory.mkdir(parents=True)
    for source in _migration_files(PLUGIN_ROOT):
        if source.name <= filename:
            shutil.copy2(source, directory / source.name)
    before = sorted(path.name for path in directory.iterdir())
    assert generate_plugin_model_migration('training-workspace', tmp_path, state) == ''
    assert sorted(path.name for path in directory.iterdir()) == before


@pytest.mark.django_db(transaction=True)
def test_runtime_schema_sync_preserves_historical_capability_rows():
    from django.apps import apps as django_apps
    from django.db import connection

    from src.apps.plugin.core.database import (
        _create_dynamic_model,
        ensure_model_table,
        normalize_database_models,
    )
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    previous_migration = (
        PLUGIN_ROOT
        / "backend"
        / "plugin_migrations"
        / "0013_auto_20260716_010053.py"
    )
    previous_state = _migration_assignments(previous_migration)["PLUGIN_MODEL_STATE"]
    previous_capability = next(
        model
        for model in previous_state
        if model["name"] == "WorkspaceCapabilityGrant"
    )
    current_capability = DATABASE_MODELS_BY_NAME["WorkspaceCapabilityGrant"]
    probe_plugin_id = f"workspace_schema_{uuid.uuid4().hex[:8]}"
    created_models = []

    def probe_definition(source: object, *, name: str) -> dict[str, object]:
        definition = copy.deepcopy(source)
        definition["name"] = name
        definition["indexes"] = []
        return normalize_database_models([definition])[0]

    historical_definition = probe_definition(
        previous_capability,
        name="HistoricalWorkspaceCapabilityGrant",
    )
    current_definition = probe_definition(
        current_capability,
        name="CurrentWorkspaceCapabilityGrant",
    )

    try:
        historical_model = _create_dynamic_model(
            probe_plugin_id,
            historical_definition,
        )
        created_models.append(historical_model)
        ensure_model_table(historical_model)

        project_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        lease_id = uuid.uuid4()
        expires_at = datetime(2026, 7, 18, tzinfo=timezone.utc)
        historical_rows = []
        for index, token_character in enumerate(("a", "b"), start=1):
            row_id = uuid.uuid4()
            historical_rows.append((row_id, token_character * 64))
            historical_model.objects.create(
                id=row_id,
                workspace_id=workspace_id,
                project_id=project_id,
                user_id=index,
                scopes_json=["git:read"],
                token_hash=token_character * 64,
                token_hash_prefix=token_character * 16,
                secret_ref=f"plugin-secret://training-workspace/probe/{index}",
                lease_id=lease_id,
                fencing_epoch=index,
                expires_at=expires_at,
            )

        migrated_model = _create_dynamic_model(probe_plugin_id, current_definition)
        created_models.append(migrated_model)
        ensure_model_table(migrated_model)

        with connection.cursor() as cursor:
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor,
                    migrated_model._meta.db_table,
                )
            }
        assert {"version", "idempotency_key", "secret_claim_id", "secret_claim_generation", "secret_deleted_at"} <= columns

        migrated_rows = list(
            migrated_model.objects.order_by("token_hash").values(
                "id",
                "workspace_id",
                "project_id",
                "user_id",
                "scopes_json",
                "token_hash",
                "token_hash_prefix",
                "secret_ref",
                "lease_id",
                "fencing_epoch",
                "expires_at",
                "version",
                "idempotency_key",
                "secret_claim_id",
                "secret_claim_generation",
                "secret_deleted_at",
            ),
        )
        assert len(migrated_rows) == 2
        assert [row["id"] for row in migrated_rows] == [
            row_id for row_id, _ in historical_rows
        ]
        assert [row["token_hash"] for row in migrated_rows] == [
            token_hash for _, token_hash in historical_rows
        ]
        assert all(row["workspace_id"] == workspace_id for row in migrated_rows)
        assert all(row["project_id"] == project_id for row in migrated_rows)
        assert all(row["scopes_json"] == ["git:read"] for row in migrated_rows)
        assert all(row["lease_id"] == lease_id for row in migrated_rows)
        assert all(row["expires_at"] == expires_at for row in migrated_rows)
        assert all(type(row["version"]) is int and row["version"] == 0 for row in migrated_rows)
        assert all(row["idempotency_key"] is None for row in migrated_rows)
        assert all(row['secret_claim_id'] is None and row['secret_claim_generation'] == 0 and row['secret_deleted_at'] is None for row in migrated_rows)
    finally:
        deleted_tables: set[str] = set()
        for model_class in reversed(created_models):
            table_name = model_class._meta.db_table
            if (
                table_name in deleted_tables
                or table_name not in connection.introspection.table_names()
            ):
                continue
            with connection.schema_editor() as schema_editor:
                schema_editor.delete_model(model_class)
            deleted_tables.add(table_name)
        registered_models = django_apps.all_models.get(probe_plugin_id, {})
        for model_class in created_models:
            registered_models.pop(model_class._meta.model_name, None)
        if not registered_models:
            django_apps.all_models.pop(probe_plugin_id, None)
        django_apps.clear_cache()
        remaining_tables = set(connection.introspection.table_names())
        assert all(
            model_class._meta.db_table not in remaining_tables
            for model_class in created_models
        )
        assert probe_plugin_id not in django_apps.all_models


@pytest.mark.django_db(transaction=True)
def test_storage_schema_sync_preserves_logical_bytes_and_backfills_inode_limit():
    from django.apps import apps as django_apps
    from django.db import connection

    from src.apps.plugin.core.database import (
        _create_dynamic_model,
        ensure_model_table,
        normalize_database_models,
    )
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    previous_state = _migration_assignments(
        PLUGIN_ROOT
        / "backend"
        / "plugin_migrations"
        / "0022_auto_20260717_153913.py"
    )["PLUGIN_MODEL_STATE"]
    previous_by_name = {model["name"]: model for model in previous_state}
    probe_plugin_id = f"workspace_storage_schema_{uuid.uuid4().hex[:8]}"
    created_models = []

    def probe_definition(source: object, *, name: str) -> dict[str, object]:
        definition = copy.deepcopy(source)
        definition["name"] = name
        definition["indexes"] = []
        definition["constraints"] = []
        definition["unique_together"] = []
        return normalize_database_models([definition])[0]

    try:
        historical_workspace = _create_dynamic_model(
            probe_plugin_id,
            probe_definition(
                previous_by_name["Workspace"],
                name="HistoricalWorkspace",
            ),
        )
        historical_reservation = _create_dynamic_model(
            probe_plugin_id,
            probe_definition(
                previous_by_name["WorkspaceReservation"],
                name="HistoricalWorkspaceReservation",
            ),
        )
        created_models.extend((historical_workspace, historical_reservation))
        ensure_model_table(historical_workspace)
        ensure_model_table(historical_reservation)

        workspace_id = uuid.uuid4()
        pool_id = uuid.uuid4()
        operation_id = uuid.uuid4()
        historical_workspace.objects.create(
            id=workspace_id,
            project_id=uuid.uuid4(),
            owner_user_id=7,
            name="historical-workspace",
            state="stopped",
            desired_state="stopped",
            runtime_pool_id=pool_id,
            runtime_template_version_id=uuid.uuid4(),
            resource_class="cpu-small",
            volume_ref=f"workspace-volume://{workspace_id}",
            storage_bytes=987_654_321,
        )
        historical_reservation.objects.create(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            pool_id=pool_id,
            operation_id=operation_id,
            state="reserved",
            cpu_millicores=1000,
            memory_bytes=2 * 1024**3,
            disk_bytes=20 * 1024**3,
            expires_at=datetime(2026, 7, 21, tzinfo=timezone.utc),
        )

        current_workspace = _create_dynamic_model(
            probe_plugin_id,
            probe_definition(
                DATABASE_MODELS_BY_NAME["Workspace"],
                name="CurrentWorkspace",
            ),
        )
        current_reservation = _create_dynamic_model(
            probe_plugin_id,
            probe_definition(
                DATABASE_MODELS_BY_NAME["WorkspaceReservation"],
                name="CurrentWorkspaceReservation",
            ),
        )
        created_models.extend((current_workspace, current_reservation))
        ensure_model_table(current_workspace)
        ensure_model_table(current_reservation)

        migrated_workspace = current_workspace.objects.get(id=workspace_id)
        migrated_reservation = current_reservation.objects.get(
            operation_id=operation_id
        )
        assert migrated_workspace.storage_logical_bytes == 987_654_321
        assert migrated_workspace.storage_usage_generation == 0
        assert migrated_workspace.storage_status == "unknown"
        assert migrated_reservation.disk_inodes == 100_000
        with connection.cursor() as cursor:
            workspace_columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor,
                    current_workspace._meta.db_table,
                )
            }
        assert "storage_bytes" in workspace_columns
        assert "storage_logical_bytes" not in workspace_columns
    finally:
        deleted_tables: set[str] = set()
        for model_class in reversed(created_models):
            table_name = model_class._meta.db_table
            if (
                table_name in deleted_tables
                or table_name not in connection.introspection.table_names()
            ):
                continue
            with connection.schema_editor() as schema_editor:
                schema_editor.delete_model(model_class)
            deleted_tables.add(table_name)
        registered_models = django_apps.all_models.get(probe_plugin_id, {})
        for model_class in created_models:
            registered_models.pop(model_class._meta.model_name, None)
        if not registered_models:
            django_apps.all_models.pop(probe_plugin_id, None)
        django_apps.clear_cache()
