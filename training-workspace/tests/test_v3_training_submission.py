from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit

_ENV_PRESET_VERSION_ID = "5c8e7f4a-2d2b-4b6f-9a1c-1a2b3c4d5e6f"


def _host() -> FakeHost:
    """创建测试宿主，声明训练提交所需的模型"""
    host = FakeHost(plugin_id="training-workspace")
    host.declare_model(
        "Workspace", fields={"id": "uuid", "deleted_at": "datetime", "project_id": "uuid", "owner_user_id": "int", "state": "str"},
        operations=("get",), readable_fields=("id", "deleted_at", "project_id", "owner_user_id", "state"),
        writable_fields=(), filters={}, ordering=(),
    )
    fields = {
        "id": "uuid", "workspace_id": "uuid", "actor_user_id": "int",
        "kind": "str", "idempotency_key": "str", "state": "str",
        "expected_workspace_version": "int", "request_json": "json",
        "result_json": "json", "error_code": "str", "error_message": "str",
        "attempts": "int", "version": "int", "started_at": "datetime",
        "completed_at": "datetime",
    }
    return host.declare_model(
        "WorkspaceOperation", fields=fields, operations=("get", "update"),
        readable_fields=tuple(fields),
        writable_fields=("state", "result_json", "error_code", "error_message", "attempts", "started_at", "completed_at"),
        filters={}, ordering=(), version_field="version", idempotency_field="idempotency_key",
    )


def _seed(host: FakeHost):
    """构建训练提交的测试数据，创建工作区和操作记录"""
    workspace_id, operation_id, project_id, repository_id = (str(uuid4()) for _ in range(4))
    host.gateway.declared_v3_models["Workspace"].rows.append({"id": workspace_id, "deleted_at": None,
        'project_id': project_id, 'owner_user_id': 7, 'state': 'running'})
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "workspace_id": workspace_id, "actor_user_id": 7,
        "kind": "submit_training", "idempotency_key": f"submit:{operation_id}",
        "state": "pending", "expected_workspace_version": 1,
        "request_json": {
            "project_id": project_id, "repository_id": repository_id,
            "commit_sha": "a" * 40, "snapshot_id": "",
            "options": {
                "experiment_id": "", "name": "job", "priority": 1,
                "config": {"env_preset_version_id": _ENV_PRESET_VERSION_ID},
            },
        },
        "result_json": {}, "error_code": "", "error_message": "", "attempts": 0,
        "version": 1, "started_at": None, "completed_at": None,
    })
    return workspace_id, operation_id, project_id, repository_id


def test_v3_training_submission_persists_progress_around_external_calls() -> None:
    """验证 v3 训练提交在外部调用周围持久化进度"""
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id, job_id = str(uuid4()), str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=lambda _actor, payload: {
            "job_id": job_id, "state": "queued", "reserved_gpu_hours": "0",
            "estimated_gpu_hours": "0",
        },
        clock=lambda: now,
    )

    result = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0,
    })
    replay = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id, "attempt": 1,
    })

    assert result == replay == {"operation_id": operation_id, "state": "succeeded", "job_id": job_id}
    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert row["state"] == "succeeded"
    assert row["result_json"] == {"snapshot_id": snapshot_id, "job_id": job_id, "job_state": "queued"}
    assert row["version"] == 4


def test_v3_training_submission_invalid_config_fails_fast_without_snapshot() -> None:
    """缺少 env_preset_version_id 的训练配置必须直接终态失败。

    覆盖训练提交配置非法时不能继续创建快照或调用 training.job.submit，
    也不能被 maintenance 反复重派把 Worker 断路器打满。
    """
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    row["request_json"] = {
        **row["request_json"],
        "options": {
            "experiment_id": "", "name": "job", "priority": 1,
            "config": {},
        },
    }
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda *_args: pytest.fail("snapshot must not be created"),
        get_snapshot=lambda *_args: None,
        submit_job=lambda *_args: pytest.fail("job must not be submitted"),
        clock=lambda: now,
    )

    result = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0,
    })

    assert result == {"operation_id": operation_id, "state": "failed"}
    assert row["state"] == "failed"
    assert row["error_code"] == "training_config_invalid"
    assert "环境预设" in row["error_message"]
    assert row["result_json"] == {}


def test_v3_training_submission_snapshot_failure_commits_failed_terminal_state() -> None:
    """验证 v3 训练提交快照失败提交失败终态"""
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "", "object_key": "", "size_bytes": 0, "branch": "",
            "ref": "a" * 40, "archive_format": "tar.zst", "status": "failed",
            "error_message": "failed", "created_at": now,
        },
        get_snapshot=lambda *_args: None,
        submit_job=lambda *_args: pytest.fail("job must not be submitted"),
        clock=lambda: now,
    )

    result = service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})

    assert result == {"operation_id": operation_id, "state": "failed"}
    assert host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]["error_code"] == "code_snapshot_failed"


def test_v3_training_submission_reuses_preuploaded_snapshot_without_git_snapshot() -> None:
    """验证 v3 训练提交复用预上传快照且无 git 快照"""
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id, job_id = str(uuid4()), str(uuid4())
    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    row["request_json"] = {
        **row["request_json"], "snapshot_id": snapshot_id, "commit_sha": "",
    }
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda *_args: pytest.fail("preuploaded snapshot must be reused"),
        get_snapshot=lambda _actor, requested_id: {
            "id": requested_id, "project_id": project_id, "repository_id": None,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": str(uuid4()), "source_kind": "upload", "commit_sha": "",
            "content_hash": "b" * 64, "object_key": "uploads/code.tar.gz",
            "size_bytes": 4096, "branch": "", "ref": "code.tar.gz",
            "archive_format": "tar.gz", "status": "ready", "error_message": "",
            "created_at": now,
        },
        submit_job=lambda _actor, payload: {
            "job_id": job_id, "state": "queued", "reserved_gpu_hours": "0",
            "estimated_gpu_hours": "0",
        },
        clock=lambda: now,
    )

    result = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0,
    })

    assert result == {"operation_id": operation_id, "state": "succeeded", "job_id": job_id}
    assert row["result_json"] == {
        "snapshot_id": snapshot_id, "job_id": job_id, "job_state": "queued",
    }


def test_v3_training_submission_non_retryable_rejection_terminates_operation() -> None:
    """不可重试的 training.job.submit 拒绝必须把操作置为 failed 终态。

    覆盖 R49：训练提交被训练控制面以权限/配额/校验原因拒绝时，不能无限重试
    产生重复快照/Job，也不能留下已预留额度但没有 Job 的非终态。
    """
    from src.plugin_sdk.errors import PluginPermissionError, PluginQuotaError
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=lambda _actor, _payload: (_ for _ in ()).throw(
            PluginQuotaError("gpu quota exceeded")
        ),
        clock=lambda: now,
    )

    result = service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})

    assert result == {"operation_id": operation_id, "state": "failed"}
    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert row["state"] == "failed"
    assert row["error_code"] == "training_submit_rejected"
    assert "gpu quota exceeded" in row["error_message"]
    # 快照在 submit 前已绑定并持久化到 result_json，但 Job 未创建。
    assert row["result_json"] == {"snapshot_id": snapshot_id}


def test_v3_training_submission_retryable_unavailable_propagates_for_worker_retry() -> None:
    """可重试的瞬时不可用错误必须向上抛出，由 Worker 退避重试，操作保持 running。

    覆盖 R49：training.job.submit 瞬时不可用时不能把操作错误终止为终态，
    避免在配额持久化暂时抖动时丢失合法提交。
    """
    from src.plugin_sdk.errors import PluginUnavailableError
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=lambda _actor, _payload: (_ for _ in ()).throw(
            PluginUnavailableError("training-core temporarily unavailable")
        ),
        clock=lambda: now,
    )

    with pytest.raises(PluginUnavailableError, match="training-core temporarily unavailable"):
        service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})

    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    # 操作保持 running（begin 已递增 attempts 并设置 state=running），
    # 未被错误标记为 failed，等待 Worker 重试。
    assert row["state"] == "running"
    assert row["error_code"] == ""
    # 快照已绑定并持久化，重试时不会重新创建快照。
    assert row["result_json"] == {"snapshot_id": snapshot_id}


def test_v3_training_submission_retryable_rate_limit_propagates() -> None:
    """明确声明 retryable=True 的 PluginError（如限流）也必须向上抛出。"""
    from src.plugin_sdk.errors import PluginRateLimitError
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=lambda _actor, _payload: (_ for _ in ()).throw(
            PluginRateLimitError("training-core rate limited", retry_after=5)
        ),
        clock=lambda: now,
    )

    with pytest.raises(PluginRateLimitError):
        service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})

    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert row["state"] == "running"
    assert row["error_code"] == ""


def test_v3_training_submission_non_retryable_unavailable_terminates_operation() -> None:
    """显式声明 retryable=False 的 PluginUnavailableError 必须终止为终态。

    PluginUnavailableError 默认 retryable=True，但调用方可显式覆盖为 False。
    此时若仍向上抛出，操作会永久卡在 running；因此必须像不可重试的
    PluginError 一样标记 failed 并返回终态。
    """
    from src.plugin_sdk.errors import PluginUnavailableError
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=lambda _actor, _payload: (_ for _ in ()).throw(
            PluginUnavailableError("training-core permanently unavailable", retryable=False)
        ),
        clock=lambda: now,
    )

    result = service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})

    assert result == {"operation_id": operation_id, "state": "failed"}
    row = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    assert row["state"] == "failed"
    assert row["error_code"] == "training_submit_rejected"
    assert "permanently unavailable" in row["error_message"]


def test_v3_training_submission_rejection_does_not_create_duplicate_on_replay() -> None:
    """不可重试拒绝后的重放必须返回已有终态，不重复调用 submit_job。"""
    from src.plugin_sdk.errors import PluginPermissionError
    from backend.repositories import WorkspaceTrainingSubmissionRepository
    from backend.services.training_submission import WorkspaceTrainingSubmissionService

    host = _host()
    workspace_id, operation_id, project_id, repository_id = _seed(host)
    snapshot_id = str(uuid4())
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    submit_calls = {"count": 0}

    def _submit(_actor, _payload):
        submit_calls["count"] += 1
        raise PluginPermissionError("user lacks submit permission")

    service = WorkspaceTrainingSubmissionService(
        WorkspaceTrainingSubmissionRepository(host.context().data),
        create_snapshot=lambda _actor, _request: {
            "id": snapshot_id, "project_id": project_id, "repository_id": repository_id,
            "commit_subject": "", "commit_author": "", "committed_at": None,
            "upload_package_id": None, "source_kind": "git", "commit_sha": "a" * 40,
            "content_hash": "b" * 64, "object_key": "snapshots/code.tar.zst", "size_bytes": 1,
            "branch": "", "ref": "a" * 40, "archive_format": "tar.zst",
            "status": "ready", "error_message": "", "created_at": now,
        },
        get_snapshot=lambda _actor, _snapshot_id: None,
        submit_job=_submit,
        clock=lambda: now,
    )

    first = service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 0})
    replay = service.process({"operation_id": operation_id, "workspace_id": workspace_id, "attempt": 1})

    assert first == replay == {"operation_id": operation_id, "state": "failed"}
    # 重放命中 begin 的 terminal-state early return，不再调用 submit_job。
    assert submit_calls["count"] == 1
