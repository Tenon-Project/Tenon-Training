"""training-core 业务审批的 Guard 执行器。

插件在 ``plugin.yaml`` 声明业务审批类型；审批通过后由 Guard outbox 直接
调用本模块。删除/修改类操作复用已在同一插件事务内做幂等收敛的重放函数，
其余操作按原幂等令牌重新进入业务入口。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from decimal import Decimal

from src.plugin_sdk import guard


def _json_safe(value: object) -> object:
    """递归把执行结果转换为可 JSON 序列化结构。

    Guard 会把 detail 写入 jsonb 字段；dataclass/Decimal 等对象必须
    先转换，否则派发落库抛 TypeError 导致 at-least-once 无限重试。
    """
    if is_dataclass(value) and not isinstance(value, type):
        return _json_safe(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _context(ctx: guard.ExecuteContext) -> dict[str, object]:
    """读取业务上下文。"""
    value = ctx.payload.get("context")
    return dict(value) if isinstance(value, Mapping) else {}


def _resource_name(payload: Mapping[str, object]) -> str:
    """从业务上下文读取待操作资源的展示名，缺失时返回空串。"""
    context = payload.get("context")
    return str(context.get("resource_name") or "") if isinstance(context, Mapping) else ""


def _actor(ctx: guard.ExecuteContext):
    """按执行上下文恢复最终用户身份。"""
    from .dtos import ActorContext

    context = _context(ctx)
    user_id = ctx.actor_user_id
    if user_id is None:
        user_id = context.get("requester_user_id")
    return ActorContext(
        user_id=int(user_id or 0),
        is_superuser=bool(context.get("actor_is_superuser", False)),
    )


def _token(ctx: guard.ExecuteContext) -> str:
    """返回发起审批时使用的原始幂等令牌。"""
    return str(ctx.payload.get("idempotency_token") or "")


def _replay_request(ctx: guard.ExecuteContext) -> dict[str, object]:
    """把 Guard 执行上下文还原为审批重放函数使用的公开结构。"""
    context = _context(ctx)
    context.pop("resource_name", None)
    return {
        "approval_id": ctx.guard_id,
        "subject_type": str(ctx.payload.get("operation") or ""),
        "subject_id": str(ctx.payload.get("resource_id") or ""),
        "requester_id": int(
            ctx.actor_user_id or context.get("requester_user_id") or 0
        ),
        "decision": "approved",
        "pending_context": context,
    }


def _result(ok: bool, detail: Mapping[str, object] | None = None) -> guard.ExecuteResult:
    """构造执行结果；detail 统一转成可 JSON 序列化结构。"""
    raw = dict(detail or {})
    safe = {str(key): _json_safe(value) for key, value in raw.items()}
    return guard.ExecuteResult(
        ok=ok,
        status="succeeded" if ok else "failed",
        detail=safe,
    )


def _failed(error: str, exc: Exception | None = None) -> guard.ExecuteResult:
    """构造失败结果；异常消息截断后进入 Guard 结果。"""
    detail: dict[str, object] = {"error": error}
    if exc is not None:
        detail["message"] = str(exc)[:500]
    return _result(False, detail)


@guard.summary("envpreset_delete")
def _summary_envpreset_delete(payload: Mapping[str, object]) -> str:
    """生成环境预设删除审批的摘要。"""
    return f"删除环境预设 {_resource_name(payload)}".strip()


@guard.executor("envpreset_delete")
def _execute_envpreset_delete(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行环境预设或版本删除。"""
    try:
        from .services.approval_callback import replay_approved_envpreset_delete

        result = replay_approved_envpreset_delete(_replay_request(ctx))
    except Exception as exc:
        return _failed("envpreset_delete_failed", exc)
    return _result(result.get("success") is True, result)


@guard.summary("envpreset_modify")
def _summary_envpreset_modify(payload: Mapping[str, object]) -> str:
    """生成环境预设修改审批的摘要。"""
    return f"修改环境预设：{payload.get('resource_id')}"


@guard.executor("envpreset_modify")
def _execute_envpreset_modify(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行环境预设修改。"""
    try:
        from .services.approval_callback import replay_approved_envpreset_modify

        result = replay_approved_envpreset_modify(_replay_request(ctx))
    except Exception as exc:
        return _failed("envpreset_modify_failed", exc)
    return _result(result.get("success") is True, result)


@guard.summary("dataset_delete")
def _summary_dataset_delete(payload: Mapping[str, object]) -> str:
    """生成数据集删除审批的摘要，按操作类型区分版本、分支与标签。"""
    label = {
        "training.delete.dataset_version": "数据集版本",
        "training.delete.dataset_branch": "数据集分支",
        "training.delete.dataset_tag": "数据集标签",
    }.get(str(payload.get("operation")), "数据集")
    return f"删除{label} {_resource_name(payload)}".strip()


@guard.executor("dataset_delete")
def _execute_dataset_delete(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行数据集或版本删除。"""
    try:
        from .services.approval_callback import replay_approved_dataset_delete

        result = replay_approved_dataset_delete(_replay_request(ctx))
    except Exception as exc:
        return _failed("dataset_delete_failed", exc)
    return _result(result.get("success") is True, result)


@guard.summary("project_delete")
def _summary_project_delete(payload: Mapping[str, object]) -> str:
    """生成项目删除审批的摘要，按删除范围与影响面给出可释放配额说明。"""
    context = payload.get("context")
    counts = context.get("preview_counts") if isinstance(context, Mapping) else None
    quota_bytes = context.get("preview_quota_bytes") if isinstance(context, Mapping) else None
    if isinstance(counts, Mapping) and isinstance(quota_bytes, str) and quota_bytes.isdigit() and len(quota_bytes) <= 20:
        labels = (("jobs", "任务"), ("experiments", "实验"), ("datasets", "数据集"),
                  ("dataset_versions", "数据集版本"), ("environments", "环境"), ("models", "模型"),
                  ("reports", "报告"), ("pipelines", "流水线"), ("workspaces", "工作区"),
                  ("recovery_points", "恢复点"), ("repositories", "专属仓库"))
        parts = [f"{label}{counts[key]}个" for key, label in labels
                 if type(counts.get(key)) is int and 0 < counts[key] <= 100000]
        size = int(quota_bytes)
        quota = next((f"{size / scale:.2f} {unit}" for scale, unit in ((1 << 30,"GiB"),(1 << 20,"MiB"),(1 << 10,"KiB")) if size >= scale), f"{size} B")
        action = "继续删除" if payload.get("operation") == "training.delete.project_assets_resume" else "永久删除"
        details = "、".join(parts) or "项目及关联资产"
        return (f"{action}训练项目 {_resource_name(payload)}：{details}。预计可释放用户存储配额 {quota}；"
                "已停止工作区含未提交、未保存恢复内容及恢复点；专属仓库含全部Git历史；外部、共享资源保留，操作不可恢复")
    if payload.get("operation") == "training.delete.project_assets_resume":
        context = payload.get("context")
        workspace_count = len(context.get("workspace_scope") or []) if isinstance(context, Mapping) else 0
        repo_count = len(context.get("repository_scope") or []) if isinstance(context, Mapping) else 0
        return (f"继续完成训练项目 {_resource_name(payload)} 删除；回收剩余 {workspace_count} 个已停止工作区及恢复点、"
                f"{repo_count} 个专属托管 Gitea 仓库及其它所属资产，外部及共享数据受保护")
    if payload.get("operation") == "training.delete.project_assets_repositories":
        context = payload.get("context")
        workspace_count = len(context.get("workspace_scope") or []) if isinstance(context, Mapping) else 0
        repo_count = len(context.get("repository_scope") or []) if isinstance(context, Mapping) else 0
        return (f"永久删除训练项目 {_resource_name(payload)} 及所属资产；"
                f"回收 {workspace_count} 个已停止工作区、恢复点、持久文件及未提交或未保存内容；"
                f"永久删除 {repo_count} 个专属托管 Gitea 仓库、分支、标签及提交历史（不可恢复），外部及共享仓库保留")
    if payload.get("operation") == "training.delete.project_assets_workspaces":
        context = payload.get("context")
        count = len(context.get("workspace_scope") or []) if isinstance(context, Mapping) else 0
        return f"删除训练项目 {_resource_name(payload)} 及全部所属资产；回收 {count} 个已停止工作区及其恢复点、持久文件、未提交内容与可能可恢复的未保存缓冲（不可恢复）"
    if payload.get("operation") == "training.delete.project_assets":
        return f"删除训练项目 {_resource_name(payload)} 及其任务、实验、数据集、环境、运行记录、模型、报告和流水线"
    return f"删除训练项目 {_resource_name(payload)}".strip()


@guard.executor("project_delete")
def _execute_project_delete(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行项目删除。"""
    try:
        from .services.approval_callback import replay_approved_project_delete

        result = replay_approved_project_delete(_replay_request(ctx))
    except Exception as exc:
        from .services.project_deletion_saga import fail_review_intent
        from .exceptions import TrainingCoreError
        try:
            fail_review_intent(str(ctx.guard_id), exc.message if isinstance(exc, TrainingCoreError) else "项目删除检查失败，请重新查看范围")
        except Exception:
            pass
        return _failed("project_delete_failed", exc)
    if result.get("success") is True and result.get("state") == "reclaiming":
        return guard.ExecuteResult(ok=True, accepted=True, status="accepted", detail=result)
    return _result(result.get("success") is True, result)


@guard.summary("job_delete")
def _summary_job_delete(payload: Mapping[str, object]) -> str:
    """生成训练任务删除审批的摘要。"""
    return f"永久删除训练任务及所属数据 {_resource_name(payload)}".strip()


@guard.executor("job_delete")
def _execute_job_delete(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行训练任务删除。"""
    try:
        from .services.approval_callback import replay_approved_job_delete
        result = replay_approved_job_delete(_replay_request(ctx))
    except Exception as exc:
        return _failed("job_delete_failed", exc)
    return _result(result.get("success") is True, result)


@guard.summary("experiment_delete")
def _summary_experiment_delete(payload: Mapping[str, object]) -> str:
    """生成实验删除审批的摘要。"""
    return f"删除实验 {_resource_name(payload)}".strip()


@guard.executor("experiment_delete")
def _execute_experiment_delete(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行实验删除。"""
    try:
        from .services.approval_callback import replay_approved_experiment_delete

        result = replay_approved_experiment_delete(_replay_request(ctx))
    except Exception as exc:
        return _failed("experiment_delete_failed", exc)
    return _result(result.get("success") is True, result)


@guard.summary("model_promotion")
def _summary_model_promotion(payload: Mapping[str, object]) -> str:
    """生成模型版本晋级审批的摘要。"""
    return f"模型版本晋级：{payload.get('resource_id')}"


@guard.executor("model_promotion")
def _execute_model_promotion(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行模型版本晋级；已由审批端点完成时按成功收敛。"""
    try:
        from .services import model_registry_operations

        context = _context(ctx)
        version_id = str(context.get("version_id") or ctx.payload.get("resource_id") or "")
        key = str(context.get("idempotency_key") or _token(ctx))
        promotion = model_registry_operations.repo().promotion_by_token(version_id, key)
        if promotion is not None and promotion.state == "approved":
            return _result(True, {"state": "approved", "version_id": version_id})
        result = model_registry_operations.transition_stage(
            _actor(ctx),
            str(context.get("project_id") or ""),
            version_id,
            to_stage=str(context.get("to_stage") or ""),
            reason=str(context.get("reason") or ""),
            approval_token=key,
        )
    except Exception as exc:
        return _failed("model_promotion_failed", exc)
    return _result(True, {"state": "approved", "result": result})


@guard.summary("project_budget_transfer")
def _summary_project_budget_transfer(payload: Mapping[str, object]) -> str:
    """生成项目预算源转移审批的摘要。"""
    return f"转移项目预算源：{payload.get('resource_id')}"


@guard.executor("project_budget_transfer")
def _execute_project_budget_transfer(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行项目预算源转移。"""
    try:
        from .services import project_operations

        context = _context(ctx)
        result = project_operations.transfer_budget_source(
            _actor(ctx),
            str(ctx.payload.get("resource_id") or ""),
            new_user_id=int(context.get("new_user_id") or 0),
            approval_token=_token(ctx),
        )
    except Exception as exc:
        return _failed("project_budget_transfer_failed", exc)
    return _result(True, {"state": "transferred", "project": result})


@guard.summary("artifact_discard_unpublished")
def _summary_artifact_discard(payload: Mapping[str, object]) -> str:
    """生成放弃未上传训练产物审批的摘要。"""
    return f"永久放弃未上传训练产物并清理节点原文件：{_resource_name(payload)}"


@guard.executor("artifact_discard_unpublished")
def _execute_artifact_discard(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行未上传产物放弃；必须由真人审批且审批人身份完整。"""
    try:
        from .services.artifact_delivery import DISCARD_OPERATION, execute_publication_discard
        if (ctx.kind_id not in ("artifact_discard_unpublished","plugin:training-core/artifact_discard_unpublished") or ctx.payload.get("operation") != DISCARD_OPERATION
                or not ctx.approved_by or not all(type(v) is int and v > 0 for v in ctx.approved_by)):
            return _failed("artifact_discard_human_approval_required")
        result = execute_publication_discard(_actor(ctx),scope=_context(ctx).get("scope"),
            resource=str(ctx.payload.get("resource_id") or ""),approval_id=ctx.guard_id)
    except Exception as exc:
        return _failed("artifact_discard_failed",exc)
    return _result(result.get("accepted") is True,result)


@guard.summary("runner_cleanup_replay")
def _summary_runner_cleanup_replay(payload: Mapping[str, object]) -> str:
    """生成 Runner 清理重放审批的摘要。"""
    return f"重放 Runner 清理：{payload.get('resource_id')}"


@guard.executor("runner_cleanup_replay")
def _execute_runner_cleanup_replay(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行 Runner 清理重放。"""
    try:
        from .services import timeline

        context = _context(ctx)
        result = timeline.replay_runner_cleanup_for_diagnosis(
            _actor(ctx),
            str(context.get("job_id") or ctx.payload.get("resource_id") or ""),
            str(context.get("diagnosis_code") or ""),
            reason=str(context.get("reason") or ""),
            idempotency_key=_token(ctx),
        )
    except Exception as exc:
        return _failed("runner_cleanup_replay_failed", exc)
    return _result(result.get("replayed") is True, result)


@guard.summary("hpo_study_start")
def _summary_hpo_study_start(payload: Mapping[str, object]) -> str:
    """生成 HPO Study 启动审批的摘要。"""
    return f"启动 HPO Study：{payload.get('resource_id')}"


@guard.executor("hpo_study_start")
def _execute_hpo_study_start(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """执行 HPO Study 启动。"""
    try:
        from .services import hpo

        context = _context(ctx)
        result = hpo.start_study(
            _actor(ctx),
            str(context.get("project_id") or ""),
            str(context.get("study_id") or ctx.payload.get("resource_id") or ""),
            approval_token=_token(ctx),
        )
    except Exception as exc:
        return _failed("hpo_study_start_failed", exc)
    return _result(result.get("state") == "running", {"state": result.get("state"), "study": result})
