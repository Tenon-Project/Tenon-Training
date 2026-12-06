from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_context

from ..dtos import CvatImportRunDTO, CreateCvatImportCommand, actor_plugin_payload
from ..exceptions import CvatConflict, CvatNotFound, CvatValidationError
from ..repositories import CvatDataRepository, CvatImportRunRecord
from .connections import assert_project_member, build_client, get_connection_config
from .templates import TEMPLATES


_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
_ACTIVE_STATES = frozenset({"queued", "exporting", "waiting_cvat", "importing", "validating"})
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,100}$")
_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_SECRET_RE = re.compile(r"(?i)(authorization\s*:\s*[^\s]+(?:\s+[^\s]+)?|token\s*[=:]\s*[^\s]+)")


def _uuid(value: object, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise CvatValidationError(f"{field} 必须是有效 UUID") from exc


def _text(value: object, field: str, *, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CvatValidationError(f"{field} 不能为空")
    normalized = value.strip()
    if "\x00" in normalized or len(normalized) > max_length:
        raise CvatValidationError(f"{field} 非法或过长")
    return normalized


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f"{field} 必须是正整数")
    return value


def _template(template_id: object):
    normalized = _text(template_id, "template_id", max_length=100)
    template = next((item for item in TEMPLATES if item.id == normalized), None)
    if template is None:
        raise CvatValidationError("未知 CVAT 模板", code="training_cvat.template_not_found")
    return template


def _idempotency_key(
    connection_id: str,
    source_kind: str,
    source_id: int,
    template_id: str,
    include_images: bool,
    version: str,
) -> str:
    material = ":".join((
        connection_id,
        source_kind,
        str(source_id),
        template_id,
        "1" if include_images else "0",
        version,
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _retry_idempotency_key(run: CvatImportRunRecord) -> str:
    return hashlib.sha256(f"retry:{run.id}:{run.idempotency_key}".encode("utf-8")).hexdigest()


def _worker_payload(import_run_id: object) -> dict[str, str]:
    return {"import_run_id": _uuid(import_run_id, "import_run_id")}


def _enqueue_export(plugin_service, import_run_id: str) -> None:
    plugin_service.host_enqueue_task(
        "default",
        "training_cvat.export",
        _worker_payload(import_run_id),
        idempotency_key=f"training-cvat:export:{import_run_id}",
    )


def _after_create(plugin_service, import_run_id: str) -> None:
    _enqueue_export(plugin_service, import_run_id)
    from .audit_events import emit_import_event

    row = _row(import_run_id)
    emit_import_event(plugin_service, "training.cvat.import.queued", row)


def _to_dto(row: CvatImportRunRecord) -> CvatImportRunDTO:
    if row.created_at is None or row.updated_at is None:
        raise RuntimeError("CVAT 导入记录缺少创建或更新时间")
    return CvatImportRunDTO(
        id=row.id,
        project_id=row.project_id,
        connection_id=row.connection_id,
        source_kind=row.source_kind,
        source_id=row.source_id,
        source_name_snapshot=row.source_name_snapshot,
        dataset_name=row.dataset_name,
        template_id=row.template_id,
        format_name_snapshot=row.format_name_snapshot,
        include_images=row.include_images,
        requested_version=row.requested_version,
        cvat_request_id=row.cvat_request_id,
        status=row.status,
        progress=row.progress,
        poll_count=row.poll_count,
        cancel_requested=row.cancel_requested,
        dataset_id=row.dataset_id,
        dataset_version_id=row.dataset_version_id,
        consumption_profile_id=row.consumption_profile_id,
        content_hash=row.content_hash,
        data_entry_path=row.data_entry_path,
        validation_summary=dict(row.validation_summary_json),
        error_code=row.error_code,
        error_summary=row.error_summary,
        created_by_user_id=row.created_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


def _row(
    import_run_id: object,
    *,
    project_id: str = "",
    repository: CvatDataRepository | None = None,
) -> CvatImportRunRecord:
    row = (repository or CvatDataRepository()).get_import_run(_uuid(import_run_id, "import_run_id"))
    if row is None or (project_id and row.project_id != _uuid(project_id, "project_id")):
        raise CvatNotFound("CVAT 导入记录不存在")
    return row


def _new_run_values(
    *,
    project_id: str,
    connection_id: str,
    source_kind: str,
    source_id: int,
    source_name_snapshot: str,
    dataset_name: str,
    template_id: str,
    include_images: bool,
    requested_version: str,
    created_by_user_id: int,
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "connection_id": connection_id,
        "source_kind": source_kind,
        "source_id": source_id,
        "source_name_snapshot": source_name_snapshot,
        "dataset_name": dataset_name,
        "template_id": template_id,
        "format_name_snapshot": "",
        "include_images": include_images,
        "requested_version": requested_version,
        "cvat_request_id": "",
        "external_lease_id": "",
        "created_blob_hashes_json": [],
        "status": "queued",
        "progress": 0,
        "poll_count": 0,
        "cancel_requested": False,
        "dataset_id": None,
        "dataset_version_id": None,
        "consumption_profile_id": None,
        "content_hash": "",
        "data_entry_path": "",
        "validation_summary_json": {},
        "error_code": "",
        "error_summary": "",
        "created_by_user_id": created_by_user_id,
    }


def create_import_run(actor, command: CreateCvatImportCommand, *, plugin_service) -> CvatImportRunDTO:
    if not isinstance(command, CreateCvatImportCommand):
        raise CvatValidationError("command 必须是 CreateCvatImportCommand")
    project_id = assert_project_member(actor, command.project_id, plugin_service)
    connection = get_connection_config(
        actor,
        project_id=project_id,
        connection_id=command.connection_id,
        plugin_service=plugin_service,
    )
    source_kind = _text(command.source_kind, "source_kind", max_length=16)
    if source_kind not in {"project", "task"}:
        raise CvatValidationError("source_kind 只能是 project 或 task")
    source_id = _positive_int(command.source_id, "source_id")
    source_name = _text(command.source_name, "source_name", max_length=200)
    dataset_name = _text(command.dataset_name, "dataset_name", max_length=200)
    version = _text(command.version, "version", max_length=100)
    template = _template(command.template_id)
    key = _idempotency_key(connection.id, source_kind, source_id, template.id, template.include_images, version)
    try:
        data = get_context().data
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current_connection = repository.get_connection(connection.id)
            if (
                current_connection is None
                or current_connection.project_id != project_id
                or not current_connection.enabled
                or current_connection.version != connection.version
            ):
                raise CvatConflict("CVAT 连接已变化、禁用或不存在，请刷新后重试")
            existing = repository.find_import_runs_by_idempotency(key)
            if existing:
                if existing[0].status in _ACTIVE_STATES:
                    return _to_dto(existing[0])
                raise CvatConflict("相同导入快照已结束；失败任务请使用重试操作")
            repository.update_connection(current_connection, {"enabled": True})
            row = repository.create_import_run(
                _new_run_values(
                    project_id=project_id,
                    connection_id=connection.id,
                    source_kind=source_kind,
                    source_id=source_id,
                    source_name_snapshot=source_name,
                    dataset_name=dataset_name,
                    template_id=template.id,
                    include_images=template.include_images,
                    requested_version=version,
                    created_by_user_id=int(actor.user_id),
                ),
                idempotency_key=key,
            )
    except PluginConflictError as exc:
        current = CvatDataRepository().find_import_runs_by_idempotency(key)
        if current and current[0].status in _ACTIVE_STATES:
            return _to_dto(current[0])
        raise CvatConflict("并发创建相同 CVAT 导入冲突，请重试") from exc
    if row.created:
        _after_create(plugin_service, row.id)
    return _to_dto(row)


def list_import_runs(actor, *, project_id: object, plugin_service) -> tuple[CvatImportRunDTO, ...]:
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return tuple(_to_dto(row) for row in CvatDataRepository().list_import_runs(normalized_project_id))


def get_import_run(actor, *, project_id: object, import_run_id: object, plugin_service) -> CvatImportRunDTO:
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    return _to_dto(_row(import_run_id, project_id=normalized_project_id))


def _sanitize_summary(value: object) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")

    def strip_query(match):
        parsed = urlsplit(match.group(0).rstrip(".,;"))
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    text = _URL_RE.sub(strip_query, text)
    text = _SECRET_RE.sub("[REDACTED]", text)
    return " ".join(text.split())[:500]


def _best_effort_abort_lease(plugin_service, actor, lease_id: str, created_blob_hashes) -> bool:
    try:
        plugin_service.call_plugin_api(
            "training-core",
            "training.dataset.external_tree_import.abort",
            actor_plugin_payload(actor),
            {"lease_id": lease_id, "created_blob_hashes": list(created_blob_hashes)},
        )
        return True
    except Exception:
        return False


def _now_for(row: CvatImportRunRecord) -> datetime:
    return datetime.now(timezone.utc)


def fail_import_run(import_run_id: object, *, code: object, summary: object = "") -> CvatImportRunDTO:
    normalized_code = str(code or "").strip().lower()
    if not _ERROR_CODE_RE.fullmatch(normalized_code):
        normalized_code = "import_failed"
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        row = _row(import_run_id, repository=repository)
        if row.status in {"completed", "cancelled"}:
            return _to_dto(row)
        failed = repository.update_import_run(row, {
            "status": "failed",
            "error_code": normalized_code,
            "error_summary": _sanitize_summary(summary),
            "completed_at": _now_for(row),
        })
    return _to_dto(failed)


def cancel_import_run(actor, *, project_id: object, import_run_id: object, plugin_service, client_factory=None) -> CvatImportRunDTO:
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    data = get_context().data
    cancelled = None
    for _attempt in range(8):
        try:
            with data.transaction() as transaction:
                repository = CvatDataRepository(transaction)
                row = _row(import_run_id, project_id=normalized_project_id, repository=repository)
                if row.status in _TERMINAL_STATES:
                    return _to_dto(row)
                cancelled = repository.update_import_run(row, {
                    "cancel_requested": True,
                    "status": "cancelled",
                    "completed_at": _now_for(row),
                })
            break
        except PluginConflictError:
            continue
    if cancelled is None:
        latest = _row(import_run_id, project_id=normalized_project_id)
        if latest.status in _TERMINAL_STATES:
            return _to_dto(latest)
        raise CvatConflict("CVAT 导入状态持续变化，取消请求未能提交，请重试")
    if cancelled.external_lease_id:
        _best_effort_abort_lease(plugin_service, actor, cancelled.external_lease_id, cancelled.created_blob_hashes_json)
    if cancelled.cvat_request_id:
        config = get_connection_config(
            actor,
            project_id=normalized_project_id,
            connection_id=cancelled.connection_id,
            plugin_service=plugin_service,
        )
        try:
            client = client_factory(config) if client_factory is not None else build_client(config, plugin_service)
            client.cancel_request(cancelled.cvat_request_id)
        except Exception:
            return _to_dto(cancelled)
    return _to_dto(cancelled)


def retry_import_run(actor, *, project_id: object, import_run_id: object, plugin_service) -> CvatImportRunDTO:
    normalized_project_id = assert_project_member(actor, project_id, plugin_service)
    repository = CvatDataRepository()
    old = _row(import_run_id, project_id=normalized_project_id, repository=repository)
    if old.status != "failed":
        raise CvatConflict("仅失败的 CVAT 导入可以重试")
    retry_key = _retry_idempotency_key(old)
    try:
        row = repository.create_import_run(
            _new_run_values(
                project_id=old.project_id,
                connection_id=old.connection_id,
                source_kind=old.source_kind,
                source_id=old.source_id,
                source_name_snapshot=old.source_name_snapshot,
                dataset_name=old.dataset_name,
                template_id=old.template_id,
                include_images=old.include_images,
                requested_version=old.requested_version,
                created_by_user_id=int(actor.user_id),
            ),
            idempotency_key=retry_key,
        )
    except PluginConflictError as exc:
        raise CvatConflict("重试导入发生并发冲突，请重试") from exc
    if row.created:
        _after_create(plugin_service, row.id)
    return _to_dto(row)


def record_audit_snapshot(*, import_run_id: object, resource_revision: str, content_hash: str, validation_summary: dict[str, object]) -> None:
    normalized_run_id = _uuid(import_run_id, "import_run_id")
    normalized_revision = _text(resource_revision, "resource_revision", max_length=200)
    repository = CvatDataRepository()
    if repository.find_audit_snapshot(import_run_id=normalized_run_id, resource_revision=normalized_revision) is not None:
        return
    key = hashlib.sha256(f"snapshot:{normalized_run_id}:{normalized_revision}".encode("utf-8")).hexdigest()
    try:
        repository.create_audit_snapshot(
            {
                "import_run_id": normalized_run_id,
                "resource_revision": normalized_revision,
                "label_schema_hash": "",
                "exported_at": None,
                "summary_json": {"content_hash": str(content_hash), "validation": dict(validation_summary)},
            },
            idempotency_key=key,
        )
    except PluginConflictError:
        # 同一不可变快照被并发 worker 重放时，已存在记录即为成功恢复。
        if repository.find_audit_snapshot(import_run_id=normalized_run_id, resource_revision=normalized_revision) is None:
            raise


__all__ = (
    "cancel_import_run",
    "create_import_run",
    "fail_import_run",
    "get_import_run",
    "list_import_runs",
    "record_audit_snapshot",
    "retry_import_run",
)
