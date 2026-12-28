"""CVAT 插件 v3 测试共用的纯 SDK 数据宿主声明夹具。"""
from __future__ import annotations

from time import time

from src.plugin_sdk.testing import FakeHost


def declared_data_host(*, user_id: int = 81) -> FakeHost:
    """构造与 CVAT V2 清单等价的纯 SDK 数据宿主。

    Args:
        user_id: 宿主内预置操作者的主键，数据网关按其身份判定可见性与写权限。

    Returns:
        已声明连接、导入任务、审计快照三个模型、四组关联关系与目录分页缓存命名空间的测试宿主；时钟冻结为当前时刻，供 worker 计算停滞与绝对超时。
    """
    # 导入 worker 用 progress_changed_at/created_at 判定停滞与绝对超时；测试宿主需模拟当前时钟。
    host = (
        FakeHost(plugin_id="training-cvat")
        .with_user(user_id, "operator")
        .freeze_time(int(time()))
    )
    host.declare_model(
        "CvatConnection",
        fields={
            "id": "uuid", "project_id": "uuid", "name": "str", "base_url": "str",
            "token_secret_ref": "str", "organization_slug": "str", "enabled": "bool",
            "created_by_user_id": "int", "version": "int", "idempotency_key": "str",
            "last_test_status": "str", "last_tested_at": "datetime", "last_test_version": "str",
            "last_test_template_count": "int", "last_test_error_code": "str",
            "created_at": "datetime", "updated_at": "datetime",
        },
        operations=("get", "list", "create", "update", "delete"),
        readable_fields=(
            "project_id", "name", "base_url", "token_secret_ref", "organization_slug",
            "enabled", "created_by_user_id", "idempotency_key", "created_at", "updated_at",
            "last_test_status", "last_tested_at", "last_test_version", "last_test_template_count",
            "last_test_error_code",
        ),
        writable_fields=(
            "project_id", "name", "base_url", "token_secret_ref", "organization_slug",
            "enabled", "created_by_user_id",
            "last_test_status", "last_tested_at", "last_test_version", "last_test_template_count",
            "last_test_error_code",
        ),
        filters={"project_id": ("eq",), "name": ("eq",)},
        ordering=("id", "name"),
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "CvatImportRun",
        fields={
            "id": "uuid", "project_id": "uuid", "connection_id": "uuid", "source_kind": "str",
            "source_id": "int", "source_name_snapshot": "str", "dataset_name": "str",
            "template_id": "str", "format_name_snapshot": "str", "include_images": "bool",
            "requested_version": "str", "cvat_request_id": "str", "external_lease_id": "str",
            "created_blob_hashes_json": "json", "status": "str", "progress": "int",
            "progress_changed_at": "datetime",
            "poll_count": "int", "cancel_requested": "bool", "dismissed": "bool", "card_cancelled": "bool", "superseded_by_id": "str", "dataset_id": "str", "bootstrap_main":"bool", "target_dataset_id": "str", "target_branch_id": "str", "source_version_id": "str",
            "dataset_version_id": "str", "consumption_profile_id": "str", "content_hash": "str",
            "data_entry_path": "str", "validation_summary_json": "json", "idempotency_key": "str",
            "error_code": "str", "error_summary": "str", "created_by_user_id": "int",
            "version": "int", "created_at": "datetime", "updated_at": "datetime", "completed_at": "datetime",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "project_id", "connection_id", "source_kind", "source_id", "source_name_snapshot",
            "dataset_name", "template_id", "format_name_snapshot", "include_images", "requested_version",
            "cvat_request_id", "external_lease_id", "created_blob_hashes_json", "status", "progress",
            "progress_changed_at", "poll_count", "cancel_requested", "dismissed", "card_cancelled", "superseded_by_id", "dataset_id", "dataset_version_id", "bootstrap_main", "target_dataset_id", "target_branch_id", "source_version_id",
            "consumption_profile_id",
            "content_hash", "data_entry_path", "validation_summary_json", "idempotency_key", "error_code",
            "error_summary", "created_by_user_id", "created_at", "updated_at", "completed_at",
        ),
        writable_fields=(
            "project_id", "connection_id", "source_kind", "source_id", "source_name_snapshot",
            "dataset_name", "template_id", "format_name_snapshot", "include_images", "requested_version",
            "cvat_request_id", "external_lease_id", "created_blob_hashes_json", "status", "progress",
            "progress_changed_at", "poll_count", "cancel_requested", "dismissed", "card_cancelled", "superseded_by_id", "dataset_id", "dataset_version_id", "bootstrap_main", "target_dataset_id", "target_branch_id", "source_version_id",
            "consumption_profile_id",
            "content_hash", "data_entry_path", "validation_summary_json", "error_code", "error_summary",
            "created_by_user_id", "completed_at",
        ),
        filters={
            "dataset_id": ("eq",), "dataset_version_id": ("eq",), "target_dataset_id": ("eq",), "target_branch_id": ("eq",),
            "project_id": ("eq",), "connection_id": ("eq",), "idempotency_key": ("eq",),
            "status": ("eq", "in"),
        },
        ordering=("id", "created_at"),
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "CvatImportAuditSnapshot",
        fields={
            "id": "uuid", "import_run_id": "uuid", "resource_revision": "str",
            "label_schema_hash": "str", "exported_at": "datetime", "summary_json": "json",
            "version": "int", "idempotency_key": "str", "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "import_run_id", "resource_revision", "label_schema_hash", "exported_at", "summary_json",
            "idempotency_key", "created_at",
        ),
        writable_fields=("import_run_id", "resource_revision", "label_schema_hash", "exported_at", "summary_json"),
        filters={"import_run_id": ("eq",), "resource_revision": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    host.declare_relation(
        "CvatConnection", name="import_runs", target="CvatImportRun", direction="reverse",
        local_field="id", remote_field="connection_id", cardinality="many",
    )
    host.declare_relation(
        "CvatImportRun", name="connection", target="CvatConnection", direction="forward",
        local_field="connection_id", remote_field="id", cardinality="one",
    )
    host.declare_relation(
        "CvatImportRun", name="audit_snapshots", target="CvatImportAuditSnapshot", direction="reverse",
        local_field="id", remote_field="import_run_id", cardinality="many",
    )
    host.declare_relation(
        "CvatImportAuditSnapshot", name="import_run", target="CvatImportRun", direction="forward",
        local_field="import_run_id", remote_field="id", cardinality="one",
    )
    host.declare_cache_namespace(
        "catalog_page",
        operations=("get", "set"),
        key_fields=(
            ("kind", "enum"), ("project_id", "uuid"), ("connection_id", "uuid"),
            ("resource_id", "int"), ("page", "int"), ("page_size", "int"),
        ),
        enum_values={"kind": ("projects", "tasks")},
        default_ttl_seconds=60,
        max_ttl_seconds=60,
        max_value_bytes=524288,
        recovery="refetch_from_cvat",
    )
    return host


__all__ = ("declared_data_host",)
