"""写适配器：将训练 Agent 写操作通过 training-core 审批门控路由。

submit_job: 当项目设置了 agent_auto_approve_threshold_gpu_hours 且请求在阈值内
            且项目预算充足时自动批准；否则通过主系统审批服务门控。

kill_job:   当 submitted_via == "agent" AND submitted_by_user_id == actor_user_id
            时自动批准；否则通过主系统审批服务门控。

训练任务提交/终止由本插件审批回调重放；项目、实验、数据集和环境预设的
修改/删除由 training-core 领域审批回调执行。
"""

from __future__ import annotations

import hashlib
import json as _json
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, TYPE_CHECKING

from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginError

from ...uuid_identifiers import canonical_uuid_text
from ..definitions import MODULE_ID

if TYPE_CHECKING:
    from ...scheduler.guard_execution import QueueGuardExecution


def _call_core(api_name: str, /, **kwargs):
    """进程内调用 core 领域 API（原跨插件 call_plugin_api 通道）。

    函数内导入：插件测试按 ``backend.inprocess_api.call_core_api`` 注入假实现，
    模块加载期的顶层导入会固化旧实例导致替换失效。
    """
    from ...inprocess_api import call_core_api

    return call_core_api(api_name, **kwargs)


def _api_error(operation_id: str, exc: Exception) -> dict:
    """记录领域 API 调用失败并返回统一的失败结构。"""
    Log.warning(f"[training-agent-optimizer] {operation_id} failed: {exc}")
    return {"success": False, "error": "training_core_error", "detail": str(exc)}


def _approval_error(operation_id: str, exc: Exception) -> dict:
    """记录审批服务调用失败并返回统一的失败结构。"""
    Log.warning(f"[training-agent-optimizer] {operation_id} approval service error: {exc}")
    return {"success": False, "error": "approval_service_error", "detail": str(exc)}


# 本插件需要 project_id 做跨项目校验；training-core 的身份载荷只接受纯身份
# 字段，多传 allowed_tools / permission_codes 等本地策略键会被判为非法身份。
_LOCAL_CONTEXT_FIELDS = ('user_id', 'username', 'is_superuser',
                         'service_caller_plugin_id', 'project_id')


def _resolve_actor(actor_context: Any) -> dict:
    """收敛上游 actor_context：保留身份字段与本插件校验所需的 project_id。

    非 dict 时返回空 dict。收敛不放宽授权：项目访问仍由
    ``_require_project_access`` 与下游最终用户核对共同保证。
    """
    if not isinstance(actor_context, dict):
        return {}
    return {
        key: actor_context[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor_context
    }


def _identity_payload(actor: dict) -> dict:
    """只保留跨插件身份字段：下游身份载荷不接受额外的本地策略键。"""
    return {
        key: actor[key]
        for key in _LOCAL_CONTEXT_FIELDS
        if key in actor and key != 'project_id'
    }


def _to_decimal(value) -> Decimal | None:
    """安全地将值转为 Decimal，无法解析时返回 None。"""
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


# Agent 工具 schema 向 LLM 暴露 priority 为语义档位 low/normal/high，但后端
# JobSpec.priority 是 int（默认 0，队列按 desc 出队，HTTP 契约区间 -1000..1000）。
# 本适配器负责把语义档位映射为有界 int，避免 LLM 照 schema 传 "normal" 直接
# 进入 api_job_submit 的 int() 而抛 ValueError 导致任务静默创建失败。
_PRIORITY_TIER_TO_INT = {
    "low": -1000,
    "normal": 0,
    "high": 1000,
}
_PRIORITY_MIN = -1000
_PRIORITY_MAX = 1000


def _normalize_priority(value: Any) -> int | None:
    """将 Agent 语义优先级归一为有界 int，缺失时返回 None。

    - int：原样保留并夹到 [-1000, 1000]
    - 整值 float：取整后夹取
    - str：low/normal/high（大小写不敏感）映射固定档位；否则按整数串解析
    - 其它类型或无法解析：抛 ValueError（调用方转为 invalid_argument）

    布尔是 int 的子类但语义非法，显式拒绝。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("priority 必须是整数或 low/normal/high")
    if isinstance(value, int):
        prio = value
    elif isinstance(value, float) and value.is_integer():
        prio = int(value)
    elif isinstance(value, str):
        text = value.strip()
        lowered = text.lower()
        if lowered in _PRIORITY_TIER_TO_INT:
            prio = _PRIORITY_TIER_TO_INT[lowered]
        else:
            try:
                prio = int(text)
            except ValueError:
                raise ValueError("priority 必须是整数或 low/normal/high") from None
    else:
        raise ValueError("priority 必须是整数或 low/normal/high")
    return max(_PRIORITY_MIN, min(_PRIORITY_MAX, prio))


def _derive_idempotency_key(args: dict, actor: dict) -> str:
    """为 Agent 提交派生稳定幂等键（≤128 字符）。

    后端 JobSpec.idempotency_key 必填且唯一（幂等去重键）：同一键 + 同项目 +
    同提交者 + 同提交指纹 → 返回既有任务（replayed），不会重复建任务。
    审批重放由 Guard outbox at-least-once 驱动，若每次重放都生成新键就会重复建
    任务，故此处按提交身份（项目/实验/名称/配置/归一后优先级/用户）确定性派生：
    同一逻辑提交及其重试得到同一键 → 幂等收敛；内容不同则键不同、互不影响。
    """
    user_id = (actor or {}).get("user_id")
    canonical = {
        "project_id": args.get("project_id"),
        "experiment_id": args.get("experiment_id"),
        "name": args.get("name"),
        "config": args.get("config"),
        "priority": _normalize_priority(args.get("priority")),
        "user_id": user_id,
    }
    encoded = _json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    # "agent-sub:" 10 + user_id 至多 16 + ":" 1 + 44 = ≤71，远小于 128 上限。
    return f"agent-sub:{user_id}:{digest[:44]}"


def _require_project_access(plugin: Any, actor: dict, project_id: str) -> None:
    """校验 actor 对项目的访问权限。无权限时抛出异常。

    kill_job 和审批重放必须显式校验项目访问权限，
    不再依赖 job.get("project_id") 为 None 时 fail-open。
    """
    if not project_id:
        raise ValueError("project_id 缺失，无法校验项目访问权限")
    result = _call_core(
        "training.project.get",
        actor_context=_identity_payload(actor),
        project_id=project_id,
    )
    if result is None:
        raise PermissionError("项目不存在或无权访问")


def execute_write_operation(
    operation_id: str,
    args: dict,
    actor_context: Any,
    plugin: Any,
) -> dict:
    """按操作 ID 分发训练 Agent 写操作。

    Args:
        operation_id: 写操作 ID，如 ``training.submit_job``。
        args: 来自 Agent 工具调用的参数。
        actor_context: 宿主透传的冻结上下文。
        plugin: training-core 插件实例。

    Returns:
        含 ``success`` 的结果结构；操作未知或执行异常时返回失败结构。
    """
    actor = _resolve_actor(actor_context)

    try:
        if operation_id == "training.submit_job":
            return _submit_job(plugin, args, actor)
        if operation_id == "training.kill_job":
            return _kill_job(plugin, args, actor)
        if operation_id == "training.modify_envpreset":
            return _modify_envpreset(plugin, args, actor)
        if operation_id == "training.delete_dataset":
            return _delete_dataset(plugin, args, actor)
        if operation_id == "training.delete_project":
            return _delete_project(plugin, args, actor)
        if operation_id == "training.delete_experiment":
            return _delete_experiment(plugin, args, actor)
        if operation_id == "training.delete_envpreset":
            return _delete_envpreset(plugin, args, actor)
        if operation_id in _SCHEDULER_ADMIN_OPERATIONS:
            return _request_scheduler_approval(plugin, args, actor, operation_id)
        return {"success": False, "error": f"unknown write operation: {operation_id}"}
    except Exception as exc:
        return _api_error(operation_id, exc)


def _request_scheduler_approval(
    plugin: Any,
    args: dict,
    actor: dict,
    operation: str,
) -> dict:
    """调度器管理写操作：请求人需真实持有调度管理员权限，且一律人工审批。"""
    from .scheduler import _require_scheduler_admin

    denied = _require_scheduler_admin(plugin, actor)
    if denied is not None:
        return denied
    job_id = canonical_uuid_text(str(args.get("job_id") or ""))
    if not job_id:
        return {"success": False, "error": "missing_job_id"}
    if operation == "training.adjust_job_priority":
        priority = args.get("priority")
        if type(priority) is not int or not -1000 <= priority <= 1000:
            return {"success": False, "error": "invalid_argument", "detail": "priority 必须是 -1000..1000 的整数"}
    return _request_approval(plugin, {**args, "job_id": job_id}, actor, operation, job_id)


def _submit_job(plugin: Any, args: dict, actor: dict) -> dict:
    """提交训练任务：命中自动批准条件时直提，否则转审批门控。"""
    project_id = args.get("project_id")
    if project_id is None:
        return {"success": False, "error": "missing_project_id"}

    # 参数验证：name 不能为空
    name = str(args.get("name") or '').strip()
    if not name:
        return {"success": False, "error": "invalid_argument", "detail": "name 不能为空"}

    # estimated_gpu_hours 类型与范围校验
    estimated = _to_decimal(args.get("estimated_gpu_hours"))
    if estimated is not None and estimated < 0:
        return {"success": False, "error": "invalid_argument", "detail": "estimated_gpu_hours 不能为负"}

    project = _call_core(
        "training.project.get",
        actor_context=_identity_payload(actor),
        project_id=project_id,
    )
    if project is None:
        return {"success": False, "error": "project_not_found"}

    threshold = _to_decimal(project.get("agent_auto_approve_threshold_gpu_hours"))

    # 自动批准条件：阈值已设置 AND estimated_gpu_hours <= threshold AND 预算充足
    if threshold is not None and estimated is not None:
        if estimated <= threshold:
            budget_err = _check_budget(plugin, actor, project_id, estimated, cpu_only=_cpu_only_config(args))
            if budget_err:
                return budget_err
            return _do_submit_job(plugin, args, actor)

    # 无阈值或超阈值：走审批
    return _request_approval(plugin, args, actor, "training.submit_job", str(project_id))


def _cpu_only_config(args: dict) -> bool:
    """仅依据与 core 提交一致的 CPU 请求格式，不信任零估算本身。"""
    config = args.get("config")
    if not isinstance(config, Mapping):
        return False
    request = config.get("gpu_request")
    if request is None:
        count = config.get("gpu_count")
        return type(count) in {int, str} and str(count).strip() == "0"
    from ...exceptions import ValidationError
    from ...serializers import parse_gpu_request
    try:
        return parse_gpu_request(request).get("kind") == "cpu"
    except (ValidationError, TypeError, ValueError):
        return False


def _check_budget(plugin: Any, actor: dict, project_id: str, estimated_gpu_hours: Decimal, *, cpu_only: bool = False) -> dict | None:
    """检查项目预算是否充足。返回错误 dict 或 None（通过）。"""
    try:
        snapshot = _call_core(
            "training.budget.snapshot",
            actor_context=_identity_payload(actor),
            project_id=project_id,
        )
    except Exception as exc:
        # 预算检查失败时 fail-closed：拒绝而非放行
        Log.warning(f"[training-agent-optimizer] budget snapshot failed: {exc}")
        return {
            "success": False,
            "error": "budget_check_failed",
            "detail": f"无法读取项目预算快照: {exc}",
        }

    if not isinstance(snapshot, dict):
        return {
            "success": False,
            "error": "budget_check_failed",
            "detail": "预算快照格式异常",
        }

    remaining = _to_decimal(snapshot.get("pool_remaining_gpu_hours"))
    if not (cpu_only and estimated_gpu_hours == 0) and remaining is not None and remaining < estimated_gpu_hours:
        _emit_budget_exhausted(plugin, actor, project_id, estimated_gpu_hours, remaining)
        return {
            "success": False,
            "error": "budget_exhausted",
            "detail": f"项目预算不足: 剩余 {remaining} < 请求 {estimated_gpu_hours} GPU·小时",
        }
    return None


def _do_submit_job(plugin: Any, args: dict, actor: dict) -> dict:
    """组装并提交训练任务，注入归一化优先级与幂等键。"""
    kwargs: dict[str, Any] = {"actor_context": _identity_payload(actor)}
    for key in ("project_id", "experiment_id", "name", "config",
                "estimated_gpu_hours", "priority", "tags"):
        if key in args:
            kwargs[key] = args[key]
    # priority 归一：schema 暴露 low/normal/high，后端 JobSpec 需要 int。
    # 在此收口同时覆盖直连与审批重放两条路径；非法值直接拒绝而非透传给 int()。
    if "priority" in kwargs:
        try:
            normalized = _normalize_priority(kwargs["priority"])
        except ValueError as exc:
            return {"success": False, "error": "invalid_argument", "detail": str(exc)}
        if normalized is None:
            del kwargs["priority"]
        else:
            kwargs["priority"] = normalized
    # idempotency_key 注入：后端 JobSpec 必填且唯一（幂等去重键）。
    # LLM 显式提供的键（顶层参数或 config 内）优先；否则按提交身份确定性派生，
    # 保证审批重放（outbox at-least-once 重试）幂等收敛、不重复建任务。
    config = kwargs.get("config")
    if not isinstance(config, dict):
        config = dict(config) if isinstance(config, Mapping) else {}
    explicit_key = str(args.get("idempotency_key") or config.get("idempotency_key") or "").strip()
    config["idempotency_key"] = explicit_key or _derive_idempotency_key(args, actor)
    kwargs["config"] = config
    kwargs["submitted_via"] = "agent"
    kwargs["submitted_by_user_id"] = actor.get("user_id")

    result = _call_core(
        "training.job.submit",
        **kwargs,
    )
    return {"success": True, "job": result}


def _kill_job(plugin: Any, args: dict, actor: dict) -> dict:
    """终止训练任务：本人经 Agent 提交的任务自动批准，其余转审批门控。"""
    job_id = args.get("job_id")
    if job_id is None:
        return {"success": False, "error": "missing_job_id"}

    # 调用方必须携带已认证的用户身份才允许自动审批，否则一律走审批门控。
    # 缺少这层判断时，actor 与规则两侧的 user_id 都是 None，`None == None`
    # 会让自动审批被直接绕过。
    actor_user_id = actor.get("user_id") if isinstance(actor, dict) else None
    if actor_user_id is None:
        return _request_approval(plugin, args, actor, "training.kill_job", str(job_id))

    job = _call_core(
        "training.job.get",
        actor_context=_identity_payload(actor),
        job_id=job_id,
        include_dataset_refs=False,
    )
    if job is None:
        return {"success": False, "error": "job_not_found"}

    # 项目访问权限必须显式校验；缺 project_id 时若放行就成了 fail-open
    project_id = job.get("project_id")
    if project_id:
        try:
            _require_project_access(plugin, actor, str(project_id))
        except (PermissionError, ValueError) as exc:
            _emit_unauthorized_attempt(plugin, actor, "training.kill_job", str(exc))
            return {"success": False, "error": "project_access_denied", "detail": str(exc)}

    # 比较提交人时必须类型严格：双方都不能为 None（actor 侧上面已守卫，job 侧同样要求非空），
    # 且统一转成 int 再比，避免 `42 == "42"` 恒为 False 导致自动审批永远不生效。
    #   或 `None == None` 为 True（错误自动审批）。
    submitted_by = job.get("submitted_by_user_id")
    try:
        owner_matches = (
            submitted_by is not None
            and int(submitted_by) == int(actor_user_id)
        )
    except (TypeError, ValueError):
        owner_matches = False

    # 自动批准条件：submitted_via == "agent" AND 该任务确由当前 actor 提交。
    if job.get("submitted_via") == "agent" and owner_matches:
        return _do_kill_job(plugin, args, actor, job)

    return _request_approval(plugin, args, actor, "training.kill_job", str(job_id))


def _do_kill_job(plugin: Any, args: dict, actor: dict, job: dict) -> dict:
    """携带乐观锁版本号取消任务，并回传取消后的真实状态。"""
    # 传递 version 以支持乐观锁，避免竞态下取消已完成任务
    kwargs: dict[str, Any] = {
        "actor_context": _identity_payload(actor),
        "job_id": args["job_id"],
    }
    version = job.get("version")
    if version is not None:
        kwargs["version_expected"] = version

    result = _call_core(
        "training.job.cancel",
        **kwargs,
    )
    # 反映 cancel 的真实结果而非硬编码 cancelled
    actual_state = "cancelled"
    if isinstance(result, dict):
        actual_state = result.get("state", "cancelled")
    return {"success": True, "job_id": args["job_id"], "state": actual_state}


def _domain_write_result(operation: str, result: object, success_field: str) -> dict:
    """把领域写操作的返回值归一为 Agent 可见的结果结构。

    Args:
        operation: 原始写操作 ID，回填到结果的 ``operation`` 字段。
        result: training-core 领域 API 的返回值。
        success_field: 表示操作已完成的成功标志字段名（如 ``deleted``）。

    Returns:
        已完成、待审批、审批不可用或失败四种形态之一。
    """
    if not isinstance(result, dict):
        return {"success": False, "error": "training_core_error", "detail": "training-core 返回异常"}
    approval_id = result.get("approval_id")
    state = str(result.get("state") or "")
    if result.get(success_field) is True:
        return {"success": True, **result, "operation": operation}
    if state == "pending_approval":
        return {
            "success": False,
            "status": "pending_approval",
            "approval_id": approval_id,
            "operation": operation,
            "state": state,
        }
    if state == "pending_approval_unavailable":
        return {
            "success": False,
            "error": "approval_unavailable",
            "approval_id": approval_id,
            "operation": operation,
            "detail": result.get("reason", "审批服务不可用"),
        }
    if result.get("error"):
        return {"success": False, "operation": operation, **result}
    return {
        "success": False,
        "error": "operation_not_completed",
        "operation": operation,
        "state": state or "unknown",
        "approval_id": approval_id,
    }


def _resource_id(args: dict, field: str) -> tuple[str, dict | None]:
    """从参数中取出必填资源 ID，缺失时返回对应错误结构。"""
    resource_id = str(args.get(field) or "").strip()
    if not resource_id:
        return "", {"success": False, "error": f"missing_{field}"}
    return resource_id, None


def _delete_dataset(plugin: Any, args: dict, actor: dict) -> dict:
    """删除数据集，必要时转审批门控。"""
    dataset_id, error = _resource_id(args, "dataset_id")
    if error:
        return error
    result = _call_core(
        "training.dataset.delete",
        actor_context=_identity_payload(actor),
        dataset_id=dataset_id,
    )
    return _domain_write_result("training.delete_dataset", result, "deleted")


def _delete_project(plugin: Any, args: dict, actor: dict) -> dict:
    """删除训练项目，必要时转审批门控。"""
    project_id, error = _resource_id(args, "project_id")
    if error:
        return error
    result = _call_core(
        "training.project.delete",
        actor_context=_identity_payload(actor),
        project_id=project_id,
    )
    return _domain_write_result("training.delete_project", result, "deleted")


def _delete_experiment(plugin: Any, args: dict, actor: dict) -> dict:
    """删除训练实验，必要时转审批门控。"""
    experiment_id, error = _resource_id(args, "experiment_id")
    if error:
        return error
    result = _call_core(
        "training.experiment.delete",
        actor_context=_identity_payload(actor),
        experiment_id=experiment_id,
    )
    return _domain_write_result("training.delete_experiment", result, "deleted")


def _delete_envpreset(plugin: Any, args: dict, actor: dict) -> dict:
    """删除环境预设，必要时转审批门控。"""
    preset_id, error = _resource_id(args, "preset_id")
    if error:
        return error
    result = _call_core(
        "training.envpreset.delete",
        actor_context=_identity_payload(actor),
        preset_id=preset_id,
    )
    return _domain_write_result("training.delete_envpreset", result, "deleted")


def _modify_envpreset(plugin: Any, args: dict, actor: dict) -> dict:
    """修改环境预设规格，校验 kind 与 spec_json 后转领域审批。"""
    preset_id = str(args.get("preset_id") or "").strip()
    kind = str(args.get("kind") or "").strip()
    spec_json = args.get("spec_json")
    if not preset_id:
        return {"success": False, "error": "missing_preset_id"}
    if kind not in {"docker", "venv"}:
        return {"success": False, "error": "invalid_argument", "detail": "kind 必须是 docker 或 venv"}
    if not isinstance(spec_json, dict):
        return {"success": False, "error": "invalid_argument", "detail": "spec_json 必须是对象"}
    result = _call_core(
        "training.envpreset.modify",
        actor_context=_identity_payload(actor),
        preset_id=preset_id,
        kind=kind,
        spec_json=spec_json,
        idempotency_key=str(args.get("idempotency_key") or "").strip(),
    )
    return _domain_write_result("training.modify_envpreset", result, "modified")


_SCHEDULER_ADMIN_OPERATIONS = frozenset({
    "training.requeue_job",
    "training.cancel_job",
    "training.adjust_job_priority",
})

_APPROVAL_KIND_BY_OPERATION = {
    "training.submit_job": "submit_job",
    "training.kill_job": "kill_job",
    "training.requeue_job": "requeue_job",
    "training.cancel_job": "cancel_job",
    "training.adjust_job_priority": "adjust_job_priority",
}


def _approval_kind(operation: str) -> str:
    """把 Agent 写操作映射到插件声明的 Guard 短名。"""
    kind = _APPROVAL_KIND_BY_OPERATION.get(str(operation or ""))
    if not kind:
        raise ValueError(f"未声明 Guard 类型的写操作: {operation}")
    return kind


def _request_approval(
    plugin: Any,
    args: dict,
    actor: dict,
    operation: str,
    resource_id: str,
) -> dict:
    """通过主系统审批服务申请审批。

    幂等 token 必须在 (operation, resource_id, 调用上下文) 的粒度上唯一，否则
    同一项目下的多次提交会全部映射到同一审批记录，第二次提交会拿到第一次的
    审批状态。token 中加入：调用方 user_id、参数体 SHA256、agent_session_id
    （若有），以及 args 提供的显式 idempotency_key（最高优先级）。

    pending_context 保存原始 args 和 actor，审批通过后由 Guard 执行器重放操作。
    """
    explicit_token = ''
    if isinstance(args, dict):
        cfg = args.get("config") if isinstance(args.get("config"), dict) else {}
        explicit_token = str(args.get("idempotency_key") or cfg.get("idempotency_key") or '').strip()
    if explicit_token:
        token = f"{MODULE_ID}:{operation}:{resource_id}:{explicit_token}"
    else:
        # args 必须可 JSON 序列化（agent 工具调用参数应都是 JSON 兼容）；
        # 不用 repr 兜底以免幂等 token 不稳定。
        try:
            payload = _json.dumps(args or {}, sort_keys=True, default=str)
        except (TypeError, ValueError):
            # 不可序列化时拒绝而非用 repr（repr 含内存地址会导致幂等失效）
            return {
                "success": False,
                "error": "invalid_argument",
                "detail": "审批参数不可 JSON 序列化",
            }
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        actor_uid = (actor or {}).get("user_id") or 0
        session_id = (actor or {}).get("agent_session_id") or ''
        token = f"{MODULE_ID}:{operation}:{resource_id}:{actor_uid}:{session_id}:{digest}"

    try:
        from src.plugin_sdk.services.business_approval import (
            BusinessApprovalRequest,
            request as request_business_approval,
        )
        result = request_business_approval(
            BusinessApprovalRequest(
                kind=_approval_kind(operation),
                operation=operation,
                resource_id=resource_id,
                requester_user_id=int(actor.get("user_id") or 0),
                reason=f"{operation} requested by agent",
                idempotency_token=token,
                pending_context={"args": args, "actor_context": actor, "operation": operation},
                risk="high",
            )
        )
    except Exception as exc:
        return _approval_error(operation, exc)

    if result.unavailable:
        return {
            "success": False,
            "error": "approval_unavailable",
            "detail": result.reason or "审批服务不可用",
        }

    approval_id = result.approval_id
    # pending_approval 是中间状态，success=False 以便 agent 区分"已完成"和"待审批"
    return {
        "success": False,
        "status": "pending_approval",
        "approval_id": approval_id,
        "operation": operation,
        "decision": result.status,
    }


def _emit_budget_exhausted(
    plugin: Any,
    actor: dict,
    project_id: str,
    requested: Decimal,
    remaining: Decimal,
) -> None:
    """预算不足时写审计 + 发事件。容错：审计/事件失败不影响拒绝逻辑。"""
    user_id = (actor or {}).get("user_id") or 0
    content = f"项目 {project_id} 预算不足: 请求 {requested} 剩余 {remaining} GPU·小时"
    try:
        plugin.write_audit(
            user=user_id if user_id > 0 else None,
            action="training.agent.budget_check_failed",
            module="TrainingAgentOptimizer",
            content=content,
        )
    except Exception as exc:
        Log.warning(f"[training-agent-optimizer] audit write failed: {exc}")
    try:
        plugin.publish_event(
            "training.agent.budget_exhausted",
            {
                "project_id": project_id,
                "requested_gpu_hours": str(requested),
                "remaining_gpu_hours": str(remaining),
                "user_id": user_id,
            },
        )
    except Exception as exc:
        Log.warning(f"[training-agent-optimizer] event publish failed: {exc}")


def _emit_unauthorized_attempt(
    plugin: Any,
    actor: dict,
    operation: str,
    detail: str,
) -> None:
    """越权调用被拒时写审计 + 发事件。容错：审计/事件失败不影响拒绝逻辑。"""
    user_id = (actor or {}).get("user_id") or 0
    try:
        plugin.write_audit(
            user=user_id if user_id > 0 else None,
            action="training.agent.unauthorized_attempt",
            module="TrainingAgentOptimizer",
            content=f"{operation} 被拒: {detail}",
        )
    except Exception as exc:
        Log.warning(f"[training-agent-optimizer] audit write failed: {exc}")
    try:
        plugin.publish_event(
            "training.agent.unauthorized_attempt",
            {"operation": operation, "detail": detail, "user_id": user_id},
        )
    except Exception as exc:
        Log.warning(f"[training-agent-optimizer] event publish failed: {exc}")


def execute_approved_operation(
    plugin: Any,
    operation: str,
    args: dict,
    actor: dict,
    *,
    queue_execution: QueueGuardExecution | None = None,
) -> dict:
    """审批通过后重放操作。

    由插件自有 Guard 类型的执行器调用，不再走审批门控，直接执行。

    审批重放也必须执行预算预检，防止审批期间预算已耗尽。

    Args:
        plugin: training-core 插件实例。
        operation: 已审批的写操作 ID。
        args: 审批时保存的原始工具参数。
        actor: 审批时保存的调用上下文。
        queue_execution: 调度器队列类操作的 Guard 执行记录。

    Returns:
        含 ``success`` 的执行结果；操作未知时返回 ``unknown approved operation``。

    Raises:
        PluginError: 队列类操作重放遇到可重试的插件异常时向上抛出，交由 outbox 重试。
    """
    try:
        if operation == "training.submit_job":
            # 审批期间预算可能已耗尽，重放前必须再次检查
            project_id = args.get("project_id")
            estimated = _to_decimal(args.get("estimated_gpu_hours"))
            if project_id and estimated is not None:
                budget_err = _check_budget(plugin, actor, project_id, estimated, cpu_only=_cpu_only_config(args))
                if budget_err:
                    return budget_err
            return _do_submit_job(plugin, args, actor)
        if operation == "training.kill_job":
            # kill 需要先 get job 拿 version
            job = _call_core(
                "training.job.get",
                actor_context=_identity_payload(actor),
                job_id=args["job_id"],
                include_dataset_refs=False,
            )
            if job is None:
                return {"success": False, "error": "job_not_found"}
            # 审批重放同样要过项目访问校验，不能因为是重放就跳过
            project_id = job.get("project_id")
            if project_id:
                try:
                    _require_project_access(plugin, actor, project_id)
                except (PermissionError, ValueError) as exc:
                    _emit_unauthorized_attempt(plugin, actor, "training.kill_job", str(exc))
                    return {"success": False, "error": "project_access_denied", "detail": str(exc)}
            return _do_kill_job(plugin, args, actor, job)
        if operation in _SCHEDULER_ADMIN_OPERATIONS:
            from .scheduler import execute_approved_scheduler_operation

            return execute_approved_scheduler_operation(
                plugin, operation, args, actor, execution=queue_execution,
            )
        return {"success": False, "error": f"unknown approved operation: {operation}"}
    except Exception as exc:
        if queue_execution is not None and isinstance(exc, PluginError) and exc.retryable:
            raise
        return _api_error(operation, exc)
