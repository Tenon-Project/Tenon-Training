"""训练资源删除/修改的审批重放函数。

历史实现由周期任务轮询已批准记录后重放；现在改由插件自有 Guard 类型的
``@guard.executor`` 在审批通过后直接调用这里的函数，不再存在轮询入口。
重放前仍重新校验项目归属、请求者权限与资源关系。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import IDORError
from ..repositories.env_presets import EnvPresetRepository
from . import envpreset


_ENVPRESET_DELETE_OPERATIONS = frozenset({
    "training.delete.envpreset",
    "training.delete.envpreset_version",
})
_DATASET_DELETE_OPERATIONS = frozenset({
    "training.delete.dataset",
    "training.delete.dataset_version",
    "training.delete.dataset_tag",
    "training.delete.dataset_branch",
})
_PROJECT_DELETE_OPERATIONS = frozenset({"training.delete.project", "training.delete.project_assets", "training.delete.project_assets_workspaces", "training.delete.project_assets_repositories", "training.delete.project_assets_resume"})
_EXPERIMENT_DELETE_OPERATIONS = frozenset({"training.delete.experiment"})
_ENVPRESET_MODIFY_OPERATIONS = frozenset({"training.modify.envpreset"})
_MAX_REQUEST_CONTEXT_LENGTH = 64


@dataclass(frozen=True, slots=True)
class EnvPresetDeleteApproval:
    approval_id: str
    operation: str
    subject_id: str
    requester_id: int
    project_id: str
    preset_id: str
    version_id: str = ""
    actor_is_superuser: bool = False


@dataclass(frozen=True, slots=True)
class DatasetDeleteApproval:
    approval_id: str
    operation: str
    subject_id: str
    requester_id: int
    project_id: str
    dataset_id: str
    version_id: str = ""
    tag_id: str = ""
    branch_id: str = ""
    actor_is_superuser: bool = False


@dataclass(frozen=True, slots=True)
class ProjectDeleteApproval:
    include_assets: bool
    workspace_scope: tuple
    repository_scope: tuple
    supersedes_approval_id: str
    approval_id: str
    requester_id: int
    project_id: str
    actor_is_superuser: bool
    preview_asset_digest: str = ""
    preview_project_version: int | None = None


@dataclass(frozen=True, slots=True)
class ExperimentDeleteApproval:
    approval_id: str
    requester_id: int
    project_id: str
    experiment_id: str
    actor_is_superuser: bool


@dataclass(frozen=True, slots=True)
class EnvPresetModifyApproval:
    approval_id: str
    requester_id: int
    project_id: str
    preset_id: str
    kind: str
    spec_json: dict[str, object]
    idempotency_key: str
    actor_is_superuser: bool


def _uuid_text(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 类型无效")
    text = value.strip()
    if not text or len(text) > _MAX_REQUEST_CONTEXT_LENGTH:
        raise ValueError(f"{field_name} 无效")
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{field_name} 必须是 UUID") from exc


def _parse_request(request: Mapping[str, object]) -> EnvPresetDeleteApproval:
    if not isinstance(request, Mapping):
        raise ValueError("审批请求不是对象")

    approval_id = _uuid_text(request.get("approval_id") or request.get("uuid"), "approval_id")
    operation = request.get("subject_type")
    if not isinstance(operation, str) or operation not in _ENVPRESET_DELETE_OPERATIONS:
        raise ValueError("审批操作不受支持")
    subject_id = _uuid_text(request.get("subject_id"), "subject_id")

    requester_id = request.get("requester_id")
    if isinstance(requester_id, bool) or not isinstance(requester_id, int) or requester_id <= 0:
        raise ValueError("审批请求者无效")

    decision = request.get("decision") or request.get("status")
    if decision != "approved":
        raise ValueError("审批请求尚未处于 approved 状态")

    context = request.get("pending_context")
    if not isinstance(context, Mapping):
        raise ValueError("审批上下文无效")
    allowed = {"project_id", "preset_id", "version_id", "actor_is_superuser"}
    if set(context) - allowed:
        raise ValueError("审批上下文包含未知字段")

    project_id = _uuid_text(context.get("project_id"), "project_id")
    preset_id = _uuid_text(context.get("preset_id"), "preset_id")
    version_id = ""
    if operation == "training.delete.envpreset_version":
        version_id = _uuid_text(context.get("version_id"), "version_id")
        if version_id != subject_id:
            raise ValueError("版本审批对象与上下文不一致")
    elif subject_id != preset_id:
        raise ValueError("预设审批对象与上下文不一致")

    actor_is_superuser = context.get("actor_is_superuser", False)
    if not isinstance(actor_is_superuser, bool):
        raise ValueError("actor_is_superuser 类型无效")

    return EnvPresetDeleteApproval(
        approval_id=approval_id,
        operation=operation,
        subject_id=subject_id,
        requester_id=requester_id,
        project_id=project_id,
        preset_id=preset_id,
        version_id=version_id,
        actor_is_superuser=actor_is_superuser,
    )


def _parse_dataset_request(request: Mapping[str, object]) -> DatasetDeleteApproval:
    if not isinstance(request, Mapping):
        raise ValueError("审批请求不是对象")

    approval_id = _uuid_text(request.get("approval_id") or request.get("uuid"), "approval_id")
    operation = request.get("subject_type")
    if not isinstance(operation, str) or operation not in _DATASET_DELETE_OPERATIONS:
        raise ValueError("审批操作不受支持")
    subject_id = _uuid_text(request.get("subject_id"), "subject_id")

    requester_id = request.get("requester_id")
    if isinstance(requester_id, bool) or not isinstance(requester_id, int) or requester_id <= 0:
        raise ValueError("审批请求者无效")

    decision = request.get("decision") or request.get("status")
    if decision != "approved":
        raise ValueError("审批请求尚未处于 approved 状态")

    context = request.get("pending_context")
    if not isinstance(context, Mapping):
        raise ValueError("审批上下文无效")
    allowed = {"project_id", "dataset_id", "version_id", "tag_id", "branch_id", "actor_is_superuser"}
    if set(context) - allowed:
        raise ValueError("审批上下文包含未知字段")

    project_id = _uuid_text(context.get("project_id"), "project_id")
    dataset_id = _uuid_text(context.get("dataset_id"), "dataset_id")
    version_id = ""
    tag_id = ""
    branch_id = ""
    if operation == "training.delete.dataset_version":
        version_id = _uuid_text(context.get("version_id"), "version_id")
        if version_id != subject_id:
            raise ValueError("版本审批对象与上下文不一致")
    elif operation == "training.delete.dataset_tag":
        tag_id = _uuid_text(context.get("tag_id"), "tag_id")
        if tag_id != subject_id:
            raise ValueError("标签审批对象与上下文不一致")
    elif operation == "training.delete.dataset_branch":
        branch_id = _uuid_text(context.get("branch_id"), "branch_id")
        if branch_id != subject_id:
            raise ValueError("分支审批对象与上下文不一致")
    elif subject_id != dataset_id:
        raise ValueError("数据集审批对象与上下文不一致")

    actor_is_superuser = context.get("actor_is_superuser", False)
    if not isinstance(actor_is_superuser, bool):
        raise ValueError("actor_is_superuser 类型无效")

    return DatasetDeleteApproval(
        approval_id=approval_id,
        operation=operation,
        subject_id=subject_id,
        requester_id=requester_id,
        project_id=project_id,
        dataset_id=dataset_id,
        version_id=version_id,
        tag_id=tag_id,
        branch_id=branch_id,
        actor_is_superuser=actor_is_superuser,
    )


def _approved_envelope(
    request: Mapping[str, object], operations: frozenset[str],
) -> tuple[str, str, str, int, Mapping[str, object]]:
    if not isinstance(request, Mapping):
        raise ValueError("审批请求不是对象")
    approval_id = _uuid_text(request.get("approval_id") or request.get("uuid"), "approval_id")
    operation = request.get("subject_type")
    if not isinstance(operation, str) or operation not in operations:
        raise ValueError("审批操作不受支持")
    subject_id = _uuid_text(request.get("subject_id"), "subject_id")
    requester_id = request.get("requester_id")
    if isinstance(requester_id, bool) or not isinstance(requester_id, int) or requester_id <= 0:
        raise ValueError("审批请求者无效")
    decision = request.get("decision") or request.get("status")
    if decision != "approved":
        raise ValueError("审批请求尚未处于 approved 状态")
    context = request.get("pending_context")
    if not isinstance(context, Mapping):
        raise ValueError("审批上下文无效")
    return approval_id, operation, subject_id, requester_id, context


def _context_superuser(context: Mapping[str, object]) -> bool:
    value = context.get("actor_is_superuser", False)
    if not isinstance(value, bool):
        raise ValueError("actor_is_superuser 类型无效")
    return value


def _parse_project_request(request: Mapping[str, object]) -> ProjectDeleteApproval:
    approval_id, _operation, subject_id, requester_id, context = _approved_envelope(
        request, _PROJECT_DELETE_OPERATIONS,
    )
    from .project_deletion_saga import OPERATION, REPOSITORY_OPERATION, RESUME_OPERATION, _scope, _optional_scope, _repo_scope
    allowed = {"project_id", "project_name", "actor_is_superuser"}
    workspace_scope = ()
    repository_scope = ()
    supersedes = ""
    if _operation == OPERATION:
        allowed.add("workspace_scope")
        workspace_scope = _scope(context.get("workspace_scope"))
    elif _operation == REPOSITORY_OPERATION:
        allowed.update({"workspace_scope", "repository_scope"})
        workspace_scope = _optional_scope(context.get("workspace_scope"))
        repository_scope = _repo_scope(context.get("repository_scope"))
        if not repository_scope:
            raise ValueError("专属仓库删除审批范围不能为空")
    elif _operation == RESUME_OPERATION:
        allowed.update({"workspace_scope", "repository_scope", "supersedes_approval_id"})
        workspace_scope = _optional_scope(context.get("workspace_scope"))
        repository_scope = _repo_scope(context.get("repository_scope"))
        supersedes = _uuid_text(context.get("supersedes_approval_id"), "supersedes_approval_id")
    preview_digest = context.get("preview_asset_digest", "")
    preview_project_version = context.get("preview_project_version")
    if "preview_asset_digest" in context or "preview_project_version" in context:
        import re
        if (_operation == "training.delete.project" or type(preview_digest) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", preview_digest)
                or type(preview_project_version) is not int or preview_project_version < 0):
            raise ValueError("删除预检范围无效")
        counts = context.get("preview_counts")
        quota_bytes = context.get("preview_quota_bytes")
        if (type(counts) is not dict or len(counts) > 24
                or not all(type(key) is str and re.fullmatch(r"[a-z_]{1,32}", key) and type(count) is int and 0 <= count <= 100000
                           for key, count in counts.items())
                or type(quota_bytes) is not str or not quota_bytes.isdigit() or len(quota_bytes) > 20):
            raise ValueError("删除预检显示摘要无效")
        allowed.update({"preview_asset_digest", "preview_project_version", "preview_counts", "preview_quota_bytes"})
    if set(context) - allowed:
        raise ValueError("审批上下文包含未知字段")
    project_id = _uuid_text(context.get("project_id"), "project_id")
    if subject_id != project_id:
        raise ValueError("项目审批对象与上下文不一致")
    return ProjectDeleteApproval(
        include_assets=_operation != "training.delete.project",
        workspace_scope=workspace_scope,
        repository_scope=repository_scope,
        supersedes_approval_id=supersedes,
        approval_id=approval_id,
        requester_id=requester_id,
        project_id=project_id,
        actor_is_superuser=_context_superuser(context),
        preview_asset_digest=preview_digest,
        preview_project_version=preview_project_version,
    )


def _parse_experiment_request(request: Mapping[str, object]) -> ExperimentDeleteApproval:
    approval_id, _operation, subject_id, requester_id, context = _approved_envelope(
        request, _EXPERIMENT_DELETE_OPERATIONS,
    )
    allowed = {"project_id", "experiment_id", "actor_is_superuser"}
    if set(context) - allowed:
        raise ValueError("审批上下文包含未知字段")
    project_id = _uuid_text(context.get("project_id"), "project_id")
    experiment_id = _uuid_text(context.get("experiment_id"), "experiment_id")
    if subject_id != experiment_id:
        raise ValueError("实验审批对象与上下文不一致")
    return ExperimentDeleteApproval(
        approval_id=approval_id,
        requester_id=requester_id,
        project_id=project_id,
        experiment_id=experiment_id,
        actor_is_superuser=_context_superuser(context),
    )


def _parse_envpreset_modify_request(request: Mapping[str, object]) -> EnvPresetModifyApproval:
    approval_id, _operation, subject_id, requester_id, context = _approved_envelope(
        request, _ENVPRESET_MODIFY_OPERATIONS,
    )
    allowed = {
        "preset_id", "project_id", "kind", "spec_json", "idempotency_key",
        "actor_is_superuser",
    }
    if set(context) - allowed:
        raise ValueError("审批上下文包含未知字段")
    project_id = _uuid_text(context.get("project_id"), "project_id")
    preset_id = _uuid_text(context.get("preset_id"), "preset_id")
    if subject_id != preset_id:
        raise ValueError("环境预设审批对象与上下文不一致")
    kind = context.get("kind")
    if kind not in {"docker", "venv"}:
        raise ValueError("环境预设类型无效")
    spec_json = context.get("spec_json")
    if not isinstance(spec_json, Mapping):
        raise ValueError("环境预设配置无效")
    idempotency_key = context.get("idempotency_key")
    if (not isinstance(idempotency_key, str) or not idempotency_key.strip()
            or len(idempotency_key) > 128):
        raise ValueError("环境预设幂等键无效")
    return EnvPresetModifyApproval(
        approval_id=approval_id,
        requester_id=requester_id,
        project_id=project_id,
        preset_id=preset_id,
        kind=kind,
        spec_json=dict(spec_json),
        idempotency_key=idempotency_key,
        actor_is_superuser=_context_superuser(context),
    )


def _data_from_loaded_plugin():
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError("training-core plugin is unavailable")
    return plugin.ctx.data


def _decision_is_still_approved(approval_id: str) -> bool:
    from .approval_gate import STATUS_APPROVED, get_decision

    return get_decision(approval_id).status == STATUS_APPROVED


def replay_approved_envpreset_delete(
    request: Mapping[str, object], *, data=None,
) -> dict[str, object]:
    """重放一条已批准的删除请求；成功后由调用方标记 resumed。"""
    parsed = _parse_request(request)
    if not _decision_is_still_approved(parsed.approval_id):
        return {"success": False, "error": "approval_not_approved"}

    client = data if data is not None else _data_from_loaded_plugin()
    repository = EnvPresetRepository(client)
    actor = ActorContext(
        user_id=parsed.requester_id,
        is_superuser=parsed.actor_is_superuser,
    )

    if parsed.operation == "training.delete.envpreset":
        preset = repository.get_preset(parsed.preset_id)
        if preset is None:
            already_deleted = repository.has_deletion_event(
                parsed.preset_id,
                event_type="training.envpreset.deleted",
                approval_id=parsed.approval_id,
                project_id=parsed.project_id,
            )
            return {
                "success": already_deleted,
                "state": "already_deleted" if already_deleted else "missing",
                "error": None if already_deleted else "resource_not_found",
                "approval_id": parsed.approval_id,
            }
        if preset.project_id != parsed.project_id:
            return {"success": False, "error": "project_mismatch"}
        envpreset._require_admin(client, actor, preset.project_id)
        repository.delete_preset(
            preset,
            approval_id=parsed.approval_id,
            actor_user_id=parsed.requester_id,
        )
        return {
            "success": True,
            "state": "deleted",
            "approval_id": parsed.approval_id,
            "preset_id": parsed.preset_id,
        }

    version = repository.get_version(parsed.version_id)
    if version is None:
        already_deleted = repository.has_deletion_event(
            parsed.version_id,
            event_type="training.envpreset.version.deleted",
            approval_id=parsed.approval_id,
            project_id=parsed.project_id,
        )
        return {
            "success": already_deleted,
            "state": "already_deleted" if already_deleted else "missing",
            "error": None if already_deleted else "resource_not_found",
            "approval_id": parsed.approval_id,
        }
    if version.project_id != parsed.project_id or version.preset_id != parsed.preset_id:
        return {"success": False, "error": "resource_project_mismatch"}
    envpreset._require_admin(client, actor, version.project_id)
    repository.delete_version(
        version,
        approval_id=parsed.approval_id,
        actor_user_id=parsed.requester_id,
    )
    return {
        "success": True,
        "state": "deleted",
        "approval_id": parsed.approval_id,
        "version_id": parsed.version_id,
    }


def replay_approved_dataset_delete(request: Mapping[str, object]) -> dict[str, object]:
    parsed = _parse_dataset_request(request)
    if not _decision_is_still_approved(parsed.approval_id):
        return {"success": False, "error": "approval_not_approved"}

    from . import dataset as dataset_service

    return dataset_service.replay_approved_delete(
        operation=parsed.operation,
        subject_id=parsed.subject_id,
        requester_id=parsed.requester_id,
        project_id=parsed.project_id,
        dataset_id=parsed.dataset_id,
        version_id=parsed.version_id,
        approval_id=parsed.approval_id,
        actor_is_superuser=parsed.actor_is_superuser,
        tag_id=parsed.tag_id,
        branch_id=parsed.branch_id,
    )


def replay_approved_project_delete(request: Mapping[str, object]) -> dict[str, object]:
    parsed = _parse_project_request(request)
    if not _decision_is_still_approved(parsed.approval_id):
        return {"success": False, "error": "approval_not_approved"}
    from ..repositories.project_management import ActiveProjectJobs, ProjectManagementRepository

    actor = ActorContext(
        user_id=parsed.requester_id,
        is_superuser=parsed.actor_is_superuser,
    )
    client = _data_from_loaded_plugin()
    repository = ProjectManagementRepository(client)
    project = repository.project(parsed.project_id)
    if project is None:
        return {
            "success": True,
            "state": "already_deleted",
            "approval_id": parsed.approval_id,
            "project_id": parsed.project_id,
        }
    from ..models import ProjectRole

    if parsed.include_assets:
        # The expanded approval must still authorize the original requester at
        # execution time, not rely on a historic superuser flag.
        from .. import _get_plugin
        users = _get_plugin().ctx.users
        permission = users.check_permission(
            user_id=parsed.requester_id, permissions=("plugin.training-core.project.admin",),
        )
        if permission.allowed is not True:
            raise IDORError("需要当前项目管理权限")
        if actor.is_superuser:
            profile = users.get_current_profile()
            actor = ActorContext(
                user_id=parsed.requester_id,
                is_superuser=profile.user_id == parsed.requester_id and profile.is_superuser is True,
            )
    if actor.is_superuser:
        role = "superuser"
    elif project.owner_user_id == actor.user_id:
        role = ProjectRole.OWNER
    else:
        member = repository.member(project.id, actor.user_id)
        role = "" if member is None else member.role
    if role not in {"superuser", ProjectRole.OWNER, ProjectRole.ADMIN}:
        raise IDORError("需要项目管理员权限")
    if parsed.workspace_scope or parsed.repository_scope or parsed.supersedes_approval_id or parsed.preview_asset_digest:
        from .project_deletion_saga import begin
        begin(parsed.approval_id, parsed.project_id, parsed.requester_id,
              parsed.workspace_scope, parsed.repository_scope, parsed.supersedes_approval_id,
              parsed.preview_asset_digest, parsed.preview_project_version)
        return {"success": True, "state": "reclaiming", "approval_id": parsed.approval_id,
                "project_id": parsed.project_id}
    try:
        repository.delete_project_tree(
            project,
            include_assets=parsed.include_assets,
            approval_id=parsed.approval_id,
            actor_user_id=parsed.requester_id,
        )
    except ActiveProjectJobs:
        return {"success": False, "error": "active_jobs", "approval_id": parsed.approval_id}
    return {
        "success": True,
        "state": "deleted",
        "approval_id": parsed.approval_id,
        "project_id": parsed.project_id,
    }


def replay_approved_job_delete(request: Mapping[str, object]) -> dict[str, object]:
    approval_id, _operation, subject_id, requester_id, context = _approved_envelope(request, frozenset({'training.delete.job'}))
    if set(context) - {'project_id', 'job_id', 'actor_is_superuser', 'resource_name'}:
        raise ValueError('审批上下文包含未知字段')
    # Display-only metadata from the Guard request; never use the name to
    # identify or authorize a target. The exact subject/job/project IDs and
    # current permission/capability are independently checked below.
    if 'resource_name' in context:
        name = context['resource_name']
        if not isinstance(name, str) or len(name) > 500 or any(ord(ch) < 32 for ch in name):
            raise ValueError('任务审批显示名称无效')
    project_id = _uuid_text(context.get('project_id'), 'project_id')
    job_id = _uuid_text(context.get('job_id'), 'job_id')
    if subject_id != job_id:
        raise ValueError('任务审批对象与上下文不一致')
    if not _decision_is_still_approved(approval_id):
        return {'success': False, 'error': 'approval_not_approved'}
    from .job_deletion import _approved_delete
    actor = ActorContext(user_id=requester_id, is_superuser=_context_superuser(context))
    result = _approved_delete(actor, job_id, project_id, approval_id, data=_data_from_loaded_plugin())
    return {'success': result.get('deleted') is True, **result}


def replay_approved_experiment_delete(request: Mapping[str, object]) -> dict[str, object]:
    parsed = _parse_experiment_request(request)
    if not _decision_is_still_approved(parsed.approval_id):
        return {"success": False, "error": "approval_not_approved"}
    from ..repositories.experiments import ExperimentRepository
    from ..repositories.project_authorization import ProjectAuthorizationRepository

    actor = ActorContext(
        user_id=parsed.requester_id,
        is_superuser=parsed.actor_is_superuser,
    )
    client = _data_from_loaded_plugin()
    repository = ExperimentRepository(client)
    experiment = repository.get(parsed.experiment_id)
    if experiment is None:
        return {
            "success": True,
            "state": "already_deleted",
            "approval_id": parsed.approval_id,
            "experiment_id": parsed.experiment_id,
        }
    if experiment.project_id != parsed.project_id:
        return {"success": False, "error": "resource_project_mismatch"}
    if not actor.is_superuser:
        try:
            ProjectAuthorizationRepository(client).require_admin(
                experiment.project_id,
                user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError("需要项目管理员权限") from exc
    repository.delete(
        experiment,
        approval_id=parsed.approval_id,
        actor_user_id=parsed.requester_id,
    )
    return {
        "success": True,
        "state": "deleted",
        "approval_id": parsed.approval_id,
        "experiment_id": parsed.experiment_id,
    }


def replay_approved_envpreset_modify(request: Mapping[str, object]) -> dict[str, object]:
    parsed = _parse_envpreset_modify_request(request)
    if not _decision_is_still_approved(parsed.approval_id):
        return {"success": False, "error": "approval_not_approved"}
    actor = ActorContext(
        user_id=parsed.requester_id,
        is_superuser=parsed.actor_is_superuser,
    )
    result = envpreset.request_env_preset_version(
        actor,
        preset_id=parsed.preset_id,
        kind=parsed.kind,
        spec_json=parsed.spec_json,
        idempotency_key=parsed.idempotency_key,
        approval_token=envpreset.env_preset_modify_token(
            parsed.preset_id, parsed.idempotency_key, parsed.requester_id,
        ),
        data=_data_from_loaded_plugin(),
    )
    if result.get("modified") is not True:
        return {
            "success": False,
            "error": "resource_state_changed",
            "state": result.get("state"),
            "approval_id": result.get("approval_id") or parsed.approval_id,
        }
    version = result.get("version")
    try:
        version_id = version.id
    except AttributeError:
        version_id = ""
    return {
        "success": True,
        "state": "created",
        "approval_id": result.get("approval_id") or parsed.approval_id,
        "preset_id": parsed.preset_id,
        "version_id": version_id,
    }


__all__ = (
    "replay_approved_dataset_delete",
    "replay_approved_envpreset_modify",
    "replay_approved_envpreset_delete",
    "replay_approved_experiment_delete",
    "replay_approved_job_delete",
    "replay_approved_project_delete",
)
