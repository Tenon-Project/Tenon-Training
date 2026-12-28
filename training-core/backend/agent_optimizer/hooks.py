"""Agent 工具调用 Hook：agent-core 把 Agent 的工具调用派发到此处。"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk import get_plugin
from src.plugin_sdk.hooks import audit_action, event, plugin_hook, scheduler_job


_INVOKE_OPERATION_ALLOWED_FIELDS = frozenset({"operation_id", "args", "actor_context"})


@dataclass(frozen=True)
class InvokeOperationPayload:
    """Agent invoke_operation Hook 的冻结请求载荷。"""

    operation_id: str
    args: dict[str, object]
    actor_context: dict[str, object]


def _invalid_payload(error: str, detail: str = "", **extra: object) -> dict[str, object]:
    """构造统一的 Hook payload 校验错误响应。"""
    response: dict[str, object] = {"success": False, "error": error}
    if detail:
        response["detail"] = detail
    response.update(extra)
    return response


def _dict_payload(value: object, field_name: str) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """校验并返回 dict 载荷，保留原始 dict 对象以便下游可审计传递。"""
    if isinstance(value, dict):
        return value, None
    if isinstance(value, Mapping):
        return dict(value), None
    return None, _invalid_payload("invalid_argument", f"{field_name} 必须是 dict")


def _parse_invoke_payload(payload: object) -> tuple[InvokeOperationPayload | None, dict[str, object] | None]:
    """解析 Agent 工具调用 Hook 载荷，并拒绝未知字段。"""
    if not isinstance(payload, Mapping):
        return None, _invalid_payload("invalid_argument", "payload 必须是 dict")
    unknown_fields = sorted(str(field) for field in set(payload.keys()) - _INVOKE_OPERATION_ALLOWED_FIELDS)
    if unknown_fields:
        return None, _invalid_payload("unknown_field", "invoke_operation payload 含未知字段", fields=unknown_fields)

    operation_id = payload.get("operation_id")
    if operation_id is None:
        return None, _invalid_payload("missing_operation_id")
    if not isinstance(operation_id, str) or not operation_id.strip():
        return None, _invalid_payload("invalid_argument", "operation_id 必须是非空字符串")

    raw_args = payload.get("args", {})
    args, args_error = _dict_payload(raw_args, "args")
    if args_error:
        return None, args_error

    raw_actor = payload.get("actor_context", {})
    actor_context, actor_error = _dict_payload(raw_actor, "actor_context")
    if actor_error:
        return None, actor_error

    return InvokeOperationPayload(
        operation_id=operation_id.strip(),
        args=args or {},
        actor_context=actor_context or {},
    ), None


def _operation_arg_schema_fields(operation_id: str) -> set[str] | None:
    """读取 operation 注册 schema 中声明的顶层参数字段。"""
    from .operations import get_spec

    spec = get_spec(operation_id)
    if not isinstance(spec, Mapping):
        return None
    schema = spec.get("parameters_schema")
    if not isinstance(schema, Mapping) or schema.get("additionalProperties") is not False:
        return None
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return set()
    return {str(field) for field in properties.keys()}


def _validate_operation_args(operation_id: str, args: Mapping[str, object]) -> dict[str, object] | None:
    """按 operation schema 拒绝 args 顶层未知字段。"""
    allowed_fields = _operation_arg_schema_fields(operation_id)
    if allowed_fields is None:
        return None
    unknown_fields = sorted(str(field) for field in set(args.keys()) - allowed_fields)
    if not unknown_fields:
        return None
    return _invalid_payload(
        "unknown_field",
        f"{operation_id} args 含未知字段",
        fields=[f"args.{field}" for field in unknown_fields],
    )


@plugin_hook("invoke_operation", description="agent-core dispatches Agent tool calls here")
def invoke_operation(payload: object) -> dict[str, object]:
    """处理 Agent 工具调用请求，按操作类别分发到只读、写、分析与调度器适配器。

    Args:
        payload: Hook 原始载荷，须含 ``operation_id``，可含 ``args`` 与 ``actor_context``。

    Returns:
        执行结果结构；载荷非法、操作未知或插件实例不可用时返回对应错误结构。
    """
    parsed, error = _parse_invoke_payload(payload)
    if error:
        return error
    assert parsed is not None
    operation_id = parsed.operation_id
    args = parsed.args
    actor_context = parsed.actor_context

    from .definitions import (
        PHASE_1A_READONLY_OPERATIONS,
        PHASE_4_ANALYSIS_OPERATIONS,
        SCHEDULER_READ_OPERATIONS,
        WRITE_OPERATIONS,
    )
    known_operations = (
        PHASE_1A_READONLY_OPERATIONS
        + WRITE_OPERATIONS
        + PHASE_4_ANALYSIS_OPERATIONS
    )
    if operation_id in known_operations:
        arg_error = _validate_operation_args(operation_id, args)
        if arg_error:
            return arg_error

    if operation_id in SCHEDULER_READ_OPERATIONS:
        from .adapters.scheduler import execute_scheduler_read

        return execute_scheduler_read(operation_id, args, actor_context)

    if operation_id in WRITE_OPERATIONS:
        try:
            plugin = get_plugin("training-core")
        except Exception as exc:
            Log.warning(f"[training-core/agent-optimizer] cannot resolve plugin instance: {exc}")
            return {"success": False, "error": "plugin_unavailable", "operation_id": operation_id}

        from .adapters.training_write import execute_write_operation
        return execute_write_operation(operation_id, args, actor_context, plugin)

    if operation_id in PHASE_4_ANALYSIS_OPERATIONS:
        try:
            if operation_id == "training.analyze_curves":
                from .services.curve_analysis import analyze_training_curves

                analysis_args = dict(args)
                analysis_args["actor_context"] = actor_context
                return {
                    "success": True,
                    "analysis": analyze_training_curves(analysis_args),
                }
            if operation_id == "training.propose_hpo":
                from .services.hpo import propose_hpo_trials

                return {"success": True, **propose_hpo_trials(args)}
        except Exception as exc:
            Log.warning(
                f"[training-core/agent-optimizer] analysis operation failed "
                f"operation={operation_id}: {exc}"
            )
            return {
                "success": False,
                "error": "operation_failed",
                "operation_id": operation_id,
                "detail": str(exc),
            }

    if operation_id not in PHASE_1A_READONLY_OPERATIONS:
        return {"success": False, "error": f"unknown operation: {operation_id}"}

    try:
        plugin = get_plugin("training-core")
    except Exception as exc:
        Log.warning(f"[training-core/agent-optimizer] cannot resolve plugin instance: {exc}")
        return {"success": False, "error": "plugin_unavailable", "operation_id": operation_id}

    from .adapters.training import execute_operation
    return execute_operation(operation_id, args, actor_context, plugin)


@event("training.agent.suggestion_proposed")
def _event_training_agent_suggestion_proposed(*args, **kwargs):
    """声明 Agent 提议变更事件的订阅点，无额外处理逻辑。"""
    return None


@event("training.agent.unauthorized_attempt")
def _event_training_agent_unauthorized_attempt(*args, **kwargs):
    """声明 Agent 越权调用被拒事件的订阅点，无额外处理逻辑。"""
    return None


@event("training.agent.budget_exhausted")
def _event_training_agent_budget_exhausted(*args, **kwargs):
    """声明项目预算不足事件的订阅点，无额外处理逻辑。"""
    return None


@audit_action(
    "training.agent.tool_invoked",
    module="TrainingAgentOptimizer",
    description="Agent 调用了工具",
)
def _audit_training_agent_tool_invoked():
    """声明工具调用审计动作。"""
    return None


@audit_action(
    "training.agent.unauthorized_attempt",
    module="TrainingAgentOptimizer",
    description="Agent 越权调用被拒(高优)",
)
def _audit_training_agent_unauthorized_attempt():
    """声明越权调用被拒审计动作。"""
    return None


@audit_action(
    "training.agent.suggestion_proposed",
    module="TrainingAgentOptimizer",
    description="Agent 提议变更",
)
def _audit_training_agent_suggestion_proposed():
    """声明 Agent 提议变更的审计动作。"""
    return None


@audit_action(
    "training.agent.budget_check_failed",
    module="TrainingAgentOptimizer",
    description="项目池预算不足",
)
def _audit_training_agent_budget_check_failed():
    """声明项目预算不足的审计动作。"""
    return None


@audit_action(
    "training.agent.curve_analyzed",
    module="TrainingAgentOptimizer",
    description="Agent 分析训练曲线",
)
def _audit_training_agent_curve_analyzed():
    """声明训练曲线分析的审计动作。"""
    return None


@audit_action(
    "training.agent.hpo_proposed",
    module="TrainingAgentOptimizer",
    description="Agent 生成 HPO 试验方案",
)
def _audit_training_agent_hpo_proposed():
    """声明 HPO 试验方案生成的审计动作。"""
    return None
