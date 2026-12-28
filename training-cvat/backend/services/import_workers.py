from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import base64
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.runtime import get_context, get_plugin
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import CvatExportFormat
from ..exceptions import CvatProtocolError, CvatValidationError, TrainingCvatError
from ..repositories import CvatDataRepository, CvatImportRunRecord
from .audit_events import emit_import_audit, emit_import_event
from .connections import build_client, config_for_project
from .import_continuation import call_import_core
from .import_runs import _row, fail_import_run, record_audit_snapshot
from .templates import ImportedTreeEntry, resolve_template, validate_imported_tree


_CORE_START = "training.dataset.external_tree_import.start"
_CORE_FINALIZE = "training.dataset.external_tree_import.finalize"
_CORE_ABORT = "training.dataset.external_tree_import.abort"
_CORE_INSPECT = "training.dataset.external_tree_import.inspect"
_CORE_REGISTER = "training.dataset.consumption.register"
_TERMINAL = frozenset({"completed", "failed", "cancelled"})
# 超时以「进度停滞时长」判定：进度推进即续命，停滞过久才判死（CVAT 大项目排队/导出
# 实测可超过 2 小时，但只要进度在动就不应被宿主误杀）；_MAX_WAIT 仅作绝对兜底。
_STALE_WAIT = timedelta(minutes=30)
_MAX_WAIT = timedelta(hours=6)
_MAX_POLL_COUNT = 360


def _plugin_service(plugin_service=None):
    return plugin_service if plugin_service is not None else get_plugin("training-cvat")


def _worker_payload(import_run_id: str) -> dict[str, str]:
    return {"import_run_id": str(import_run_id)}


def _parse_payload(payload: Mapping[str, object]) -> str:
    if not isinstance(payload, Mapping) or set(payload) != {"import_run_id"}:
        raise CvatValidationError("worker payload 只允许 import_run_id")
    value = payload.get("import_run_id")
    from .import_runs import _uuid

    return _uuid(value, "import_run_id")


def _client_for(row: CvatImportRunRecord, plugin_service, client_factory=None):
    call_import_core(plugin_service, row, 'training.project.get', row.project_id)
    config = config_for_project(row.project_id, row.connection_id)
    return client_factory(config) if client_factory is not None else build_client(config, plugin_service)


def _enqueue(plugin_service, task_type: str, import_run_id: str, attempt: int = 0, *, delay_seconds: int = 0) -> None:
    plugin_service.host_enqueue_task(
        "default",
        task_type,
        _worker_payload(import_run_id),
        idempotency_key=f"training-cvat:{task_type}:{import_run_id}:{attempt}",
        delay_seconds=delay_seconds,
    )


def _next_delay(poll_count: int) -> int:
    schedule = (5, 10, 20, 40, 60, 120)
    return schedule[min(max(int(poll_count) - 1, 0), len(schedule) - 1)]


def _poll_stale(row: CvatImportRunRecord) -> bool:
    anchor = row.progress_changed_at or row.created_at
    return anchor is not None and datetime.now(timezone.utc) - anchor > _STALE_WAIT


def _poll_hard_expired(row: CvatImportRunRecord) -> bool:
    return row.poll_count >= _MAX_POLL_COUNT or (row.created_at is not None
        and datetime.now(timezone.utc) - row.created_at > _MAX_WAIT)


def _poll_expired(row: CvatImportRunRecord) -> bool:
    return _poll_stale(row) or _poll_hard_expired(row)


def _status_for(row: CvatImportRunRecord) -> dict[str, object]:
    return {"status": row.status, "import_run_id": row.id, "progress": row.progress}


def _status(import_run_id: str) -> dict[str, object]:
    return _status_for(_row(import_run_id))


def _failure_code(exc: Exception, fallback: str) -> str:
    if read_optional_member(exc, lambda member: member.code, None) == "training.dataset_content_exists" or "源数据暂无变化，未创建新版本" in str(exc):
        return "dataset_content_unchanged"
    if not isinstance(exc, TrainingCvatError):
        return fallback
    code = str(exc.code or "").strip()
    return code.split(".", 1)[1][:100] if code.startswith("training_cvat.") else fallback


def _publish(plugin_service, event_name: str, row: CvatImportRunRecord) -> None:
    emit_import_event(plugin_service, event_name, row)
    action = {
        "training.cvat.import.completed": "training.cvat.import.completed",
        "training.cvat.import.failed": "training.cvat.import.failed",
    }.get(event_name)
    if action:
        emit_import_audit(plugin_service, action, row.created_by_user_id, row)


def _best_effort_cancel(client, request_id: str) -> bool:
    try:
        client.cancel_request(request_id)
        return True
    except Exception:
        return False


def _now_for(row: CvatImportRunRecord) -> datetime:
    return datetime.now(timezone.utc)


def _update_run(import_run_id: str, changes: Mapping[str, object]) -> CvatImportRunRecord:
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        current = _row(import_run_id, repository=repository)
        return repository.update_import_run(current, changes)


def export_worker_handler(payload: Mapping[str, object], *, plugin_service=None, client_factory=None) -> dict[str, object]:
    import_run_id = _parse_payload(payload)
    plugin_service = _plugin_service(plugin_service)
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        row = _row(import_run_id, repository=repository)
        if row.status in _TERMINAL or row.status == "waiting_cvat" or row.status not in {"queued", "exporting"}:
            return _status_for(row)
        if row.cancel_requested:
            cancelled = repository.update_import_run(row, {"status": "cancelled", "completed_at": _now_for(row)})
            return _status_for(cancelled)
        exporting = repository.update_import_run(row, {"status": "exporting", "progress": max(row.progress, 5)})

    try:
        client = _client_for(exporting, plugin_service, client_factory)
        template = resolve_template(exporting.template_id, client.list_formats())
        request_id = client.start_export(
            exporting.source_kind,
            exporting.source_id,
            template.runtime_format_name,
            exporting.include_images,
            **({"require_new": True} if exporting.target_dataset_id else {}),
        )
        cancel_request = False
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(import_run_id, repository=repository)
            if current.cancel_requested or current.status == "cancelled":
                current = repository.update_import_run(current, {"status": "cancelled", "completed_at": _now_for(current)})
                cancel_request = True
            else:
                current = repository.update_import_run(current, {
                    "cvat_request_id": str(request_id),
                    "format_name_snapshot": template.runtime_format_name,
                    "status": "waiting_cvat",
                    "progress": 10,
                    "poll_count": 0,
                })
        if cancel_request:
            _best_effort_cancel(client, str(request_id))
            return _status_for(current)
        _enqueue(plugin_service, "training_cvat.poll", import_run_id, 0)
        _publish(plugin_service, "training.cvat.import.progressed", current)
        return _status_for(current)
    except Exception as exc:
        failed = fail_import_run(import_run_id, code=_failure_code(exc, "cvat_export_start_failed"), summary=str(exc))
        _publish(plugin_service, "training.cvat.import.failed", _row(import_run_id))
        return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}


def _abort_core(plugin_service, row: CvatImportRunRecord, lease_id: str, created_hashes=(), imported=None) -> None:
    if not lease_id:
        return
    try:
        payload = {'lease_id': lease_id, 'created_blob_hashes': list(created_hashes)}
        if imported is not None:
            payload.update({'receipt': str(imported.receipt), 'original_entries': _original_tree_entries(imported)})
        call_import_core(plugin_service, row, _CORE_ABORT, payload)
    except Exception:
        return


def _resolved_template(row: CvatImportRunRecord):
    return resolve_template(
        row.template_id,
        (CvatExportFormat(
            name=row.format_name_snapshot,
            enabled=True,
            dimension="2d",
            importable=True,
            exportable=True,
        ),),
    )


def _complete_import_run(import_run_id: str, plugin_service, consumption_profile_id: str = "") -> dict[str, object]:
    data = get_context().data
    with data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        current = _row(import_run_id, repository=repository)
        if current.status in _TERMINAL:
            return _status_for(current)
        completed = repository.update_import_run(current, {
            "status": "completed",
            "progress": 100,
            "consumption_profile_id": consumption_profile_id or None,
            "error_code": "",
            "error_summary": "",
            "created_blob_hashes_json": [],
            "external_lease_id": "",
            "cancel_requested": False,
            "completed_at": _now_for(current),
        })
    _publish(plugin_service, "training.cvat.import.completed", completed)
    return _status_for(completed)


def _register_consumption_profile(row: CvatImportRunRecord, plugin_service) -> str:
    template = _resolved_template(row)
    if not template.entrypoint:
        return ""
    args = list(template.args)
    if template.id.startswith("ultralytics-yolo-"):
        args.append(f"data=${{SM_WORKSPACE_ROOT}}/datasets/{row.dataset_version_id}/{row.data_entry_path}")
    registered_profile = call_import_core(plugin_service, row, _CORE_REGISTER,
        {
            "dataset_version_id": str(row.dataset_version_id),
            "provider_plugin_id": "training-cvat",
            "template_id": template.id,
            "display_name": template.display_name,
            "data_entry_path": row.data_entry_path,
            "entrypoint": template.entrypoint,
            "args": args,
            "environment_requirement": template.environment_requirement,
            "validation_summary": dict(row.validation_summary_json),
        },
    )
    if not isinstance(registered_profile, Mapping) or not str(registered_profile.get("id") or ""):
        raise CvatProtocolError("training-core consumption register 缺少 profile id")
    return str(registered_profile["id"])


def _original_tree_entries(imported) -> list[dict[str, object]]:
    return [
        {
            "path": item.path,
            "sha256": item.sha256,
            "size_bytes": int(item.size_bytes),
            "object_key": item.object_key,
            "mime_type": "application/octet-stream",
        }
        for item in imported.entries
    ]


def _finalize_tree_payload(row: CvatImportRunRecord, imported) -> dict[str, object]:
    entries = _original_tree_entries(imported)
    payload: dict[str, object] = {
        "lease_id": str(imported.lease_id),
        "content_hash": str(imported.content_hash),
        "total_size_bytes": int(imported.total_size_bytes),
        "entries": entries,
        "original_entries": list(entries),
        "receipt": str(imported.receipt),
        "created_blob_hashes": list(imported.created_blob_hashes),
    }
    template = _resolved_template(row)
    paths = {str(item.path) for item in imported.entries}
    has_lowercase_train = "train.txt" in paths
    has_capitalized_train = "Train.txt" in paths
    if (
        row.source_kind == "task"
        and template.id.startswith("ultralytics-yolo-")
        and "data.yaml" in paths
        and (has_lowercase_train or has_capitalized_train)
    ):
        train_source_path = "train.txt" if has_lowercase_train else "Train.txt"
        append_text = b"\nval: train.txt\n"
        old_image_prefix = b"data/images/"
        new_image_prefix = b"./images/"
        image_count = sum(1 for item in imported.entries if str(item.path).startswith("images/"))
        path_line = b"path: .\n"
        if has_lowercase_train:
            data_replacements = [{
                "old_text_base64": base64.b64encode(path_line).decode("ascii"),
                "new_text_base64": "",
            }]
            data_size_delta = -len(path_line)
        else:
            data_replacements = [
                {
                    "old_text_base64": base64.b64encode(b"Train: Train.txt").decode("ascii"),
                    "new_text_base64": base64.b64encode(b"train: train.txt").decode("ascii"),
                },
                {
                    "old_text_base64": base64.b64encode(path_line).decode("ascii"),
                    "new_text_base64": "",
                },
            ]
            data_size_delta = -len(path_line)
        total_size_bytes = int(imported.total_size_bytes)
        for index, item in enumerate(imported.entries):
            item_path = str(item.path)
            if item_path == "data.yaml":
                entries[index] = {
                    "path": "data.yaml",
                    "source_sha256": str(item.sha256),
                    "source_object_key": str(item.object_key),
                    "text_replacements": data_replacements,
                    "append_text_base64": base64.b64encode(append_text).decode("ascii"),
                    "mime_type": "text/yaml",
                }
                total_size_bytes += data_size_delta + len(append_text)
            elif item_path == train_source_path:
                entries[index] = {
                    "path": "train.txt",
                    "source_sha256": str(item.sha256),
                    "source_object_key": str(item.object_key),
                    "text_replacements": [{
                        "old_text_base64": base64.b64encode(old_image_prefix).decode("ascii"),
                        "new_text_base64": base64.b64encode(new_image_prefix).decode("ascii"),
                        "expected_count": image_count,
                    }],
                    "mime_type": "text/plain",
                }
                total_size_bytes += image_count * (len(new_image_prefix) - len(old_image_prefix))
        payload.pop("content_hash", None)
        payload["total_size_bytes"] = total_size_bytes
    return payload


def _resume_profile_registration(row: CvatImportRunRecord, plugin_service) -> dict[str, object]:
    try:
        return _complete_import_run(row.id, plugin_service, _register_consumption_profile(row, plugin_service))
    except Exception as exc:
        expired = _row(row.id)
        if expired.status not in _TERMINAL and _poll_expired(expired):
            failed = fail_import_run(row.id, code="import_stage_timeout", summary=str(exc))
            _publish(plugin_service, "training.cvat.import.failed", _row(row.id))
            return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}
        data = get_context().data
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(row.id, repository=repository)
            if current.status in _TERMINAL:
                return _status_for(current)
            current = repository.update_import_run(current, {
                "status": "validating",
                "progress": max(current.progress, 90),
                "poll_count": current.poll_count + 1,
            })
            delay = _next_delay(current.poll_count)
        _enqueue(plugin_service, "training_cvat.import", current.id, current.poll_count, delay_seconds=delay)
        _publish(plugin_service, "training.cvat.import.progressed", current)
        result = _status_for(current)
        result["retry_after_seconds"] = delay
        return result


def _import_finished_export(row: CvatImportRunRecord, result_url: str, plugin_service) -> dict[str, object]:
    lease_id = ""
    imported = None
    created_hashes: tuple[str, ...] = ()
    try:
        data = get_context().data
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(row.id, repository=repository)
            if current.status in _TERMINAL:
                return _status_for(current)
            if current.cancel_requested:
                cancelled = repository.update_import_run(current, {"status": "cancelled", "completed_at": _now_for(current)})
            elif current.status != "waiting_cvat" or current.external_lease_id:
                # Another delivery already claimed importing or still owns an
                # earlier lease. Never issue a second download lease.
                return _status_for(current)
            else:
                cancelled = None
                current = repository.update_import_run(current, {"status": "importing",
                    "progress": max(current.progress, 45), "progress_changed_at":_now_for(current)})
        if cancelled is not None:
            return _status_for(cancelled)

        started = call_import_core(plugin_service, current, _CORE_START,
            {
                "project_id": row.project_id,
                "dataset_name": row.dataset_name,
                "version": row.requested_version,
                "caller_plugin_id": "training-cvat",
                "actor_user_id": row.created_by_user_id,
                "source_uri": f"cvat://connection/{row.connection_id}/{row.source_kind}/{row.source_id}",
                "egress": "cvat_api",
                **({"target_dataset_id": row.target_dataset_id, "target_branch_id": row.target_branch_id,
                    "source_version_id": row.source_version_id, "bootstrap_main": row.bootstrap_main} if row.target_dataset_id else {}),
            },
        )
        if not isinstance(started, Mapping):
            raise CvatProtocolError("training-core start 返回非法结果")
        lease_id = str(started.get("lease_id") or "")
        lease_token = str(started.get("lease") or "")
        if not lease_id or not lease_token:
            raise CvatProtocolError("training-core start 缺少 lease")
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(row.id, repository=repository)
            if current.status != "importing" or current.cancel_requested or current.external_lease_id:
                # No download happened. An unbound issued lease is left to
                # expiry/GC rather than attaching it to a cancelled/other run.
                return _status_for(current)
            current = repository.update_import_run(current, {"external_lease_id": lease_id})

        call_import_core(plugin_service, current, 'training.project.get', row.project_id)
        connection = config_for_project(row.project_id, row.connection_id)
        imported = plugin_service.host_import_external_archive(
            lease_token=lease_token,
            download_url=result_url,
            secret_ref=connection.token_secret_ref,
            authorization_scheme="Bearer",
        )
        if str(imported.lease_id) != lease_id:
            raise CvatProtocolError("外部归档结果 lease_id 不匹配")
        created_hashes = tuple(str(item) for item in imported.created_blob_hashes)
        current = _update_run(row.id, {"created_blob_hashes_json": list(created_hashes)})
        template = _resolved_template(current)
        validation = validate_imported_tree(
            template,
            tuple(ImportedTreeEntry(path=item.path, size_bytes=int(item.size_bytes)) for item in imported.entries),
        )
        if not validation.valid:
            raise CvatValidationError("; ".join(validation.errors), code="training_cvat.template_validation_failed")

        abort_after_commit = False
        with data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(row.id, repository=repository)
            if current.cancel_requested or current.status == "cancelled":
                current = repository.update_import_run(current, {"status": "cancelled", "completed_at": _now_for(current)})
                abort_after_commit = True
            else:
                current = repository.update_import_run(current, {
                    "status": "validating", "progress": 80,
                    "data_entry_path": validation.data_entry_path,
                    "validation_summary_json": dict(validation.summary),
                    "content_hash": str(imported.content_hash),
                })
        if abort_after_commit:
            _abort_core(plugin_service, current, lease_id, created_hashes, imported)
            return _status_for(current)

        finalized = call_import_core(plugin_service, current, _CORE_FINALIZE,
            _finalize_tree_payload(current, imported),
        )
        if not isinstance(finalized, Mapping):
            raise CvatProtocolError("training-core finalize 返回非法结果")
        dataset_version_id = str(finalized.get("id") or "")
        dataset_id = str(finalized.get("dataset_id") or "")
        content_hash = str(finalized.get("content_hash") or "")
        if not dataset_version_id or not dataset_id or not content_hash:
            raise CvatProtocolError("training-core finalize 缺少数据集标识或内容哈希")
        if row.target_dataset_id and (dataset_id != row.target_dataset_id
                or str(finalized.get("branch_id") or "") != row.target_branch_id
                or dataset_version_id == row.source_version_id):
            raise CvatProtocolError("training-core finalize 未返回更新目标分支的新版本")
        record_audit_snapshot(
            import_run_id=row.id,
            resource_revision=row.cvat_request_id,
            content_hash=str(imported.content_hash),
            validation_summary=dict(validation.summary),
        )
        current = _update_run(row.id, {
            "status": "validating",
            "progress": 90,
            "dataset_id": dataset_id,
            "dataset_version_id": dataset_version_id,
            "content_hash": content_hash,
            "data_entry_path": validation.data_entry_path,
            "validation_summary_json": dict(validation.summary),
            "error_code": "",
            "error_summary": "",
            "created_blob_hashes_json": [],
        })
        return _resume_profile_registration(current, plugin_service)
    except PluginConflictError:
        # Competing deliveries may lose the row CAS before they obtain a
        # download lease. Losing that claim must not fail the winner's task.
        current = _row(row.id)
        if not lease_id or current.external_lease_id != lease_id:
            return _status_for(current)
        # The owned lease is still recoverable through the status-poll path;
        # never abort a potentially committed/finalizing lease on a CAS loss.
        _enqueue(plugin_service, "training_cvat.poll", row.id, current.poll_count + 1, delay_seconds=5)
        return _status_for(current)
    except Exception as exc:
        _abort_core(plugin_service, _row(row.id), lease_id, created_hashes, imported)
        failed = fail_import_run(row.id, code=_failure_code(exc, "dataset_import_failed"), summary=str(exc))
        _publish(plugin_service, "training.cvat.import.failed", _row(row.id))
        return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}


def _fail_stage(row, plugin_service, code, message):
    failed = fail_import_run(row.id, code=code, summary=message)
    _publish(plugin_service, "training.cvat.import.failed", _row(row.id))
    return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}


def _recover_committed_lease(row, version, plugin_service):
    if not isinstance(version, Mapping) or not all(version.get(k) for k in ("id", "dataset_id", "content_hash")):
        raise CvatProtocolError("已提交导入缺少版本标识")
    if not row.data_entry_path or not row.validation_summary_json:
        return _fail_stage(row, plugin_service, "import_finalize_uncertain",
            "数据版本已提交，但校验记录不完整，请检查数据集版本；不会重复导入")
    if row.target_dataset_id and (str(version["dataset_id"]) != row.target_dataset_id
            or str(version.get("branch_id") or "") != row.target_branch_id
            or str(version["id"]) == row.source_version_id):
        raise CvatProtocolError("已提交导入的目标分支与原任务不一致")
    # Audit the original archive tree, not the derived YOLO dataset tree.
    # Persist the idempotent snapshot before replacing the raw hash in the row.
    if row.content_hash:
        record_audit_snapshot(import_run_id=row.id, resource_revision=row.cvat_request_id,
            content_hash=row.content_hash, validation_summary=dict(row.validation_summary_json))
    with get_context().data.transaction() as transaction:
        repository = CvatDataRepository(transaction)
        current = _row(row.id, repository=repository)
        if current.status in _TERMINAL or current.cancel_requested:
            return _status_for(current)
        current = repository.update_import_run(current, {"status":"validating", "progress":90,
            "dataset_id":str(version["dataset_id"]), "dataset_version_id":str(version["id"]),
            "content_hash":str(version["content_hash"]), "created_blob_hashes_json": [],
            "error_code":"", "error_summary":""})
    return _resume_profile_registration(current, plugin_service)


def _reconcile_previous_lease(row, plugin_service):
    """Never start a second download while a previous lease is live or finalizing.
    The waiting_cvat + lease state is written only by an explicit user retry.
    Importing/validating redelivery is automatic and never refetches a large archive.
    """
    detail = call_import_core(plugin_service, row, _CORE_INSPECT, {"lease_id": row.external_lease_id})
    if not isinstance(detail, Mapping) or str(detail.get("lease_id") or "") != row.external_lease_id:
        raise CvatProtocolError("导入 lease 查询结果不一致")
    status = detail.get("status")
    if status == "completed":
        return row, _recover_committed_lease(row, detail.get("dataset_version"), plugin_service), False
    if status in {"issuing", "issued", "finalizing"}:
        if _poll_hard_expired(row) or int(detail.get("expires_at") or 0) <= int(datetime.now(timezone.utc).timestamp()):
            return row, _fail_stage(row, plugin_service, "import_finalize_uncertain",
                "宿主导入尚未确认结束，请核对原数据版本；为避免重复下载和提交，未自动重启"), False
        current = _update_run(row.id, {"poll_count": row.poll_count + 1})
        delay = _next_delay(current.poll_count)
        _enqueue(plugin_service, "training_cvat.poll", row.id, current.poll_count, delay_seconds=delay)
        return current, {**_status_for(current), "retry_after_seconds":delay}, False
    if status not in {"expired", "aborted"}:
        raise CvatProtocolError("未知导入 lease 状态")
    if row.status == "waiting_cvat":
        # Explicit retry, and the previous lease cannot commit. Reacquire the
        # result URL from the CVAT request; never store or log signed URLs.
        with get_context().data.transaction() as transaction:
            repository = CvatDataRepository(transaction)
            current = _row(row.id, repository=repository)
            if current.status != "waiting_cvat" or current.external_lease_id != row.external_lease_id:
                return current, _status_for(current), False
            current = repository.update_import_run(current, {"external_lease_id":"", "created_blob_hashes_json":[],
                "data_entry_path":"", "validation_summary_json":{}, "content_hash":"",
                "progress":45, "progress_changed_at":_now_for(current)})
        return current, None, False
    return row, None, True


def poll_worker_handler(payload: Mapping[str, object], *, plugin_service=None, client_factory=None) -> dict[str, object]:
    import_run_id = _parse_payload(payload)
    plugin_service = _plugin_service(plugin_service)
    row = _row(import_run_id)
    if row.status in _TERMINAL or row.status not in {"waiting_cvat", "importing", "validating"}:
        return _status_for(row)
    try:
        if row.cancel_requested:
            return _status_for(_update_run(row.id, {"status":"cancelled", "completed_at":_now_for(row)}))
        if row.status == "validating" and row.dataset_version_id:
            return _resume_profile_registration(row, plugin_service)
        interrupted = False
        if row.external_lease_id:
            row, result, interrupted = _reconcile_previous_lease(row, plugin_service)
            if result is not None:
                return result
        elif row.status in {"importing", "validating"}:
            # A previous delivery owns the pre-lease interval. A live claim
            # cannot be re-entered; an abandoned one requires explicit retry.
            if not _poll_expired(row):
                current = _update_run(row.id, {"poll_count":row.poll_count+1})
                delay = _next_delay(current.poll_count)
                _enqueue(plugin_service, "training_cvat.poll", row.id, current.poll_count, delay_seconds=delay)
                return {**_status_for(current), "retry_after_seconds":delay}
            interrupted = True
        hard_expired = _poll_hard_expired(row)
        # A delayed poll is not evidence that upstream was stalled. Query it
        # first; a finished export must never be labelled an export timeout.
        client = _client_for(row, plugin_service, client_factory)
        request = client.get_request(row.cvat_request_id)
        if row.progress >= 45 and request.status in {"queued", "started"}:
            return _fail_stage(row, plugin_service, "cvat_export_result_expired",
                "原 CVAT 导出结果已不可用，请重新创建导入")
        if request.status in {"queued", "started"}:
            # CVAT 原始进度为 0-1 小数，经 cvat_client 归一化为 0-100 后映射到 10-40 等待区间，
            # 避免大导出在 UI 上长时间原地不动。
            cvat_progress = 10 + int(float(request.progress) * 0.3)
            if hard_expired or (_poll_stale(row) and cvat_progress <= row.progress):
                return _fail_stage(row, plugin_service, "cvat_export_timeout",
                    "CVAT 导出仍未完成且进度停滞")
            data = get_context().data
            with data.transaction() as transaction:
                repository = CvatDataRepository(transaction)
                current = _row(import_run_id, repository=repository)
                if current.cancel_requested or current.status == "cancelled":
                    current = repository.update_import_run(current, {"status": "cancelled", "completed_at": _now_for(current)})
                    cancel_request = True
                    delay = 0
                else:
                    current = repository.update_import_run(current, {
                        "poll_count": current.poll_count + 1,
                        "progress": max(current.progress, cvat_progress),
                    })
                    cancel_request = False
                    delay = _next_delay(current.poll_count)
            if cancel_request:
                _best_effort_cancel(client, current.cvat_request_id)
                return _status_for(current)
            _enqueue(plugin_service, "training_cvat.poll", import_run_id, current.poll_count, delay_seconds=delay)
            result = _status_for(current)
            result["retry_after_seconds"] = delay
            return result
        if request.status == "failed":
            failed = fail_import_run(import_run_id, code="cvat_export_failed", summary=request.message)
            _publish(plugin_service, "training.cvat.import.failed", _row(import_run_id))
            return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}
        if request.status != "finished" or not request.result_url:
            raise CvatProtocolError("CVAT finished 请求缺少 result_url")
        if hard_expired and not interrupted:
            return _fail_stage(row, plugin_service, "cvat_export_completed_after_wait",
                "CVAT 已完成导出，但超过宿主等待上限。点击重试可使用当前结果；未自动启动下载")
        if interrupted:
            return _fail_stage(row, plugin_service, "import_stage_interrupted",
                "CVAT 已完成导出，但宿主下载/归档导入中断。点击重试可重新使用当前 CVAT 结果；未自动重复下载")
        return _import_finished_export(row, request.result_url, plugin_service)
    except PluginConflictError:
        return _status(import_run_id)
    except Exception as exc:
        failed = fail_import_run(import_run_id, code=_failure_code(exc, "cvat_poll_failed"), summary=str(exc))
        _publish(plugin_service, "training.cvat.import.failed", _row(import_run_id))
        return {"status": failed.status, "import_run_id": failed.id, "error_code": failed.error_code}


def import_worker_handler(payload: Mapping[str, object], *, plugin_service=None, client_factory=None) -> dict[str, object]:
    import_run_id = _parse_payload(payload)
    plugin_service = _plugin_service(plugin_service)
    row = _row(import_run_id)
    if row.status in _TERMINAL:
        return _status_for(row)
    if row.status == "validating" and row.dataset_version_id:
        return _resume_profile_registration(row, plugin_service)
    return poll_worker_handler(payload, plugin_service=plugin_service, client_factory=client_factory)


__all__ = ("export_worker_handler", "import_worker_handler", "poll_worker_handler")
