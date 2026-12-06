from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.plugin_sdk.data import RecordDTO, RecordKey
from src.plugin_sdk.testing import FakeHost


def _data_host():
    return (
        FakeHost(plugin_id="training-cvat")
        .with_user(71, "operator")
        .with_projects("project-a")
        .declare_model(
            "CvatConnection",
            fields={
                "project_id": "str",
                "name": "str",
                "base_url": "str",
                "token_secret_ref": "str",
                "organization_slug": "str",
                "enabled": "bool",
                "created_by_user_id": "int",
                "last_test_status": "str",
                "last_tested_at": "datetime",
                "last_test_version": "str",
                "last_test_template_count": "int",
                "last_test_error_code": "str",
                "version": "int",
                "idempotency_key": "str",
            },
            operations=("get", "list", "create", "update", "delete"),
            readable_fields=(
                "project_id", "name", "base_url", "token_secret_ref",
                "organization_slug", "enabled", "created_by_user_id",
                "last_test_status", "last_tested_at", "last_test_version",
                "last_test_template_count", "last_test_error_code",
                "version", "idempotency_key",
            ),
            writable_fields=(
                "project_id", "name", "base_url", "token_secret_ref", "organization_slug", "enabled",
                "created_by_user_id", "last_test_status", "last_tested_at", "last_test_version",
                "last_test_template_count", "last_test_error_code",
            ),
            filters={"project_id": ("eq",), "name": ("eq",)},
            ordering=("name", "id"),
            scope="plugin",
            idempotency_field="idempotency_key",
        )
        .declare_model(
            "CvatImportRun",
            fields={
                "project_id": "str",
                "connection_id": "str",
                "status": "str",
                "idempotency_key": "str",
                "version": "int",
            },
            operations=("get", "list", "create", "update"),
            readable_fields=("project_id", "connection_id", "status", "idempotency_key", "version"),
            writable_fields=("project_id", "connection_id", "status"),
            filters={"project_id": ("eq",), "connection_id": ("eq",), "status": ("eq",), "idempotency_key": ("eq",)},
            ordering=("id",),
            scope="plugin",
            idempotency_field="idempotency_key",
        )
        .declare_relation(
            "CvatConnection",
            name="import_runs",
            target="CvatImportRun",
            direction="reverse",
            local_field="id",
            remote_field="connection_id",
            cardinality="many",
        )
    )


def test_declared_repository_scopes_connections_and_uses_optimistic_updates():
    from backend.repositories import CvatDataRepository

    repository = CvatDataRepository(_data_host().context().data)

    created = repository.create_connection(
        project_id="project-a",
        name="main",
        base_url="https://cvat.example",
        token_secret_ref="plugin-secret://training-cvat/project-a/connection-a",
        organization_slug="",
        enabled=True,
        created_by_user_id=71,
        idempotency_key="connection-a",
    )
    assert created.project_id == "project-a"
    assert created.created is True
    assert tuple(row.id for row in repository.list_connections("project-a")) == (created.id,)

    replayed = repository.create_connection(
        project_id="project-a",
        name="main",
        base_url="https://cvat.example",
        token_secret_ref="plugin-secret://training-cvat/project-a/connection-a",
        organization_slug="",
        enabled=True,
        created_by_user_id=71,
        idempotency_key="connection-a",
    )
    assert replayed.created is False

    rotated = repository.update_connection(
        created,
        {"token_secret_ref": "plugin-secret://training-cvat/project-a/connection-b"},
    )
    assert rotated.version == created.version + 1
    assert rotated.token_secret_ref.endswith("connection-b")


def test_repository_interprets_legacy_naive_record_timestamps_in_system_timezone():
    from backend.repositories import CvatConnectionRecord

    record = RecordDTO(
        key=RecordKey('connection-a'),
        version=1,
        fields={
            'project_id': 'project-a',
            'name': 'main',
            'base_url': 'https://cvat.example',
            'token_secret_ref': 'plugin-secret://training-cvat/project-a/connection-a',
            'organization_slug': '',
            'enabled': True,
            'created_by_user_id': 71,
            'created_at': '2026-07-14T09:30:00',
            'updated_at': '2026-07-14T09:30:00+00:00',
        },
    )

    with patch('src.plugin_sdk.time.system_time_zone', return_value=ZoneInfo('Asia/Shanghai')):
        row = CvatConnectionRecord.from_record(record)

    assert row.created_at == datetime(2026, 7, 14, 9, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
    assert row.updated_at == datetime(2026, 7, 14, 9, 30, tzinfo=ZoneInfo('UTC'))
