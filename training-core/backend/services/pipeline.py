"""Pipeline DAG service — create, validate, run, advance.

Pipeline is a DAG of training steps. Each step references a job submission
template (job_spec_json). Edges define step dependencies. When a pipeline
run is triggered, the service:

1. Validates the DAG (no cycles, all edges reference existing steps).
2. Creates a PipelineRun + PipelineStepRun records.
3. Dispatches steps with no dependencies (entry steps).
4. On step completion, checks if downstream steps are unblocked and dispatches them.

Safety:
- DAG validation rejects cycles (topological sort).
- PipelineRun state machine: pending → running → completed/failed/cancelled.
- PipelineStepRun state machine: pending → waiting_deps → running → completed/failed/skipped/cancelled.
- All multi-model writes use transaction.atomic().
- Step dispatch goes through the normal job submission path (approval gating applies).
"""
from __future__ import annotations

import uuid as uuid_mod
from collections import defaultdict
from typing import Mapping, Sequence

from src.plugin_sdk import Log

from . import pipeline_operations as _operations


PIPELINE_RUN_STATES = frozenset({'pending', 'running', 'completed', 'failed', 'cancelled'})
STEP_RUN_STATES = frozenset({'pending', 'waiting_deps', 'running', 'completed', 'failed', 'skipped', 'cancelled'})
TERMINAL_STEP_STATES = frozenset({'completed', 'failed', 'skipped', 'cancelled'})
TERMINAL_RUN_STATES = frozenset({'completed', 'failed', 'cancelled'})


def validate_dag(
    step_ids: Sequence[str],
    edges: Sequence[Mapping[str, str]],
) -> tuple[bool, str]:
    """Validate that steps + edges form a valid DAG (no cycles).

    Returns (is_valid, error_message).
    """
    if not step_ids:
        return False, '流水线至少需要一个步骤'

    step_id_set = set(step_ids)

    # Check all edges reference existing steps
    for edge in edges:
        from_id = str(edge.get('from_step_id', ''))
        to_id = str(edge.get('to_step_id', ''))
        if from_id not in step_id_set:
            return False, f'边引用不存在的步骤: {from_id}'
        if to_id not in step_id_set:
            return False, f'边引用不存在的步骤: {to_id}'
        if from_id == to_id:
            return False, f'自环边不允许: {from_id}'

    # Check for cycles using Kahn's algorithm (topological sort)
    in_degree = defaultdict(int)
    adj = defaultdict(list)
    for sid in step_ids:
        in_degree[sid] = 0
    for edge in edges:
        from_id = str(edge['from_step_id'])
        to_id = str(edge['to_step_id'])
        adj[from_id].append(to_id)
        in_degree[to_id] += 1

    queue = [sid for sid in step_ids if in_degree[sid] == 0]
    sorted_count = 0
    while queue:
        node = queue.pop(0)
        sorted_count += 1
        for neighbor in adj[node]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if sorted_count != len(step_ids):
        return False, '流水线存在循环依赖'

    return True, ''


def _get_entry_steps(
    step_ids: Sequence[str],
    edges: Sequence[Mapping[str, str]],
) -> list[str]:
    """Get step IDs with no incoming edges (entry points)."""
    has_incoming = set()
    for edge in edges:
        has_incoming.add(str(edge['to_step_id']))
    return [sid for sid in step_ids if sid not in has_incoming]


def _get_downstream_steps(
    step_id: str,
    edges: Sequence[Mapping[str, str]],
) -> list[str]:
    """Get step IDs that depend on the given step (outgoing edges)."""
    return [str(edge['to_step_id']) for edge in edges if str(edge['from_step_id']) == step_id]


def _get_transitive_downstream_steps(
    step_id: str,
    edges: Sequence[Mapping[str, str]],
) -> list[str]:
    """Get ALL step IDs transitively dependent on the given step (outgoing BFS).

    步骤失败/跳过时其全部传递后代都不可再执行，必须整棵子树跳过，
    否则隔层后代永远停在 waiting_deps、运行无法收敛。seen 集合保证
    环安全（DAG 已在创建时校验，此处为防御性去重）。
    """
    seen: set[str] = set()
    frontier = [str(step_id)]
    while frontier:
        current = frontier.pop()
        for edge in edges:
            if str(edge['from_step_id']) != current:
                continue
            target = str(edge['to_step_id'])
            if target in seen:
                continue
            seen.add(target)
            frontier.append(target)
    return sorted(seen)


def _get_upstream_steps(
    step_id: str,
    edges: Sequence[Mapping[str, str]],
) -> list[str]:
    """Get step IDs that the given step depends on (incoming edges)."""
    return [str(edge['from_step_id']) for edge in edges if str(edge['to_step_id']) == step_id]


create_pipeline = _operations.create_pipeline
get_pipeline = _operations.get_pipeline


trigger_pipeline_run = _operations.trigger_pipeline_run
advance_pipeline_run = _operations.advance_pipeline_run
mark_step_failed = _operations.mark_step_failed
cancel_pipeline_run = _operations.cancel_pipeline_run
get_pipeline_run = _operations.get_pipeline_run


def _event_generation(event_type: str, aggregate_id: str, payload: dict):
    """确定性事件生成键：同一事件重放命中幂等，不产生重复 outbox 行。"""
    return uuid_mod.uuid5(
        uuid_mod.NAMESPACE_URL,
        f'{event_type}:{aggregate_id}:{repr(sorted(payload.items()))}',
    )


def _emit_pipeline_event_tx(
    tx, event_type: str, aggregate_id: str, project_id: str, payload: dict,
) -> None:
    """在调用方事务内写事件 outbox，与状态变更原子提交。

    事件 outbox 行是数据库写入（非外部副作用），必须与状态写入同处一个
    事务边界：瞬时锁冲突时整体回滚，客户端可安全重试；不得先提交状态
    再补写事件（补写失败会丢失事件并让 API 误报 500）。
    """
    tx.emit_event(
        event_type=event_type, aggregate_id=aggregate_id, project_id=project_id,
        payload=payload,
        generation=_event_generation(event_type, aggregate_id, payload),
    )


def _emit_pipeline_event(event_type: str, aggregate_id: str, project_id: str, payload: dict) -> None:
    """Emit a pipeline event to the outbox for downstream consumers.

    Uses JobOutboxEvent as the outbox table (pipeline events share the
    same event sourcing infrastructure as job events).

    用于 worker 侧（reconcile tick）等无调用方事务的场景：best-effort，
    瞬时冲突只记日志不抛错，避免单个事件写失败中断整轮收敛。
    """
    try:
        _operations.repo().emit_event(
            event_type=event_type, aggregate_id=aggregate_id, project_id=project_id,
            payload=payload,
            generation=_event_generation(event_type, aggregate_id, payload),
        )
    except Exception as exc:
        Log.warning(
            f'[training-core/pipeline] 事件 outbox 写入失败 event={event_type} '
            f'aggregate={aggregate_id} error={type(exc).__name__}: {exc}'
        )


def _emit_pipeline_audit(action: str, actor_user_id: int, content: str) -> None:
    """Emit a pipeline audit action via the plugin host."""
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(actor_user_id, action, 'TrainingPipelines', content)
    except Exception as exc:
        Log.warning(f'[training-core/pipeline] 审计写入失败 action={action}: {exc}')


dispatch_step_job = _operations.dispatch_step_job


# 流水线缓存、步骤契约、条件分支、血缘与 CRUD


list_pipelines = _operations.list_pipelines
update_pipeline = _operations.update_pipeline
validate_pipeline_definition = _operations.validate_pipeline_definition
delete_pipeline = _operations.delete_pipeline
list_pipeline_runs = _operations.list_pipeline_runs


compute_cache_key = _operations.compute_cache_key
lookup_cache = _operations.lookup_cache
save_cache_entry = _operations.save_cache_entry
invalidate_cache = _operations.invalidate_cache
set_step_contract = _operations.set_step_contract
get_step_contracts = _operations.get_step_contracts
validate_contract_output = _operations.validate_contract_output
set_conditional_edge = _operations.set_conditional_edge
get_conditionals = _operations.get_conditionals


def evaluate_condition(
    condition_type: str,
    condition_expr: str,
    step_context: dict,
) -> bool:
    """评估条件是否满足。

    参数:
        condition_type: 条件类型
        condition_expr: 条件表达式
        step_context: 步骤上下文（含 status、metrics、params 等）

    返回:
        bool: 条件是否满足
    """
    if condition_type == 'always':
        return True
    if condition_type == 'on_success':
        return str(step_context.get('status', '')) == 'completed'
    if condition_type == 'on_failure':
        return str(step_context.get('status', '')) == 'failed'
    if condition_type == 'expr':
        # 安全的表达式评估：仅支持简单的 == 和 != 比较
        # 不使用 eval()，而是解析简单的条件表达式
        expr = condition_expr.strip()
        if not expr:
            return True
        # 支持 key == "value" 和 key != "value" 格式
        if '==' in expr:
            left, right = expr.split('==', 1)
            left = left.strip()
            right = right.strip().strip('"\'')
            actual = str(step_context.get(left, ''))
            return actual == right
        if '!=' in expr:
            left, right = expr.split('!=', 1)
            left = left.strip()
            right = right.strip().strip('"\'')
            actual = str(step_context.get(left, ''))
            return actual != right
        # 无操作符的条件表达式视为键存在性检查
        return bool(step_context.get(expr))
    return True


advance_with_conditionals = _operations.advance_with_conditionals


get_pipeline_lineage = _operations.get_pipeline_lineage
reconcile_stale_runs = _operations.reconcile_stale_runs
pipeline_reconcile_handler = _operations.pipeline_reconcile_handler
advance_linked_pipeline_for_job = _operations.advance_linked_pipeline_for_job


__all__ = [
    'validate_dag',
    'create_pipeline',
    'get_pipeline',
    'update_pipeline',
    'delete_pipeline',
    'list_pipelines',
    'list_pipeline_runs',
    'trigger_pipeline_run',
    'advance_pipeline_run',
    'advance_with_conditionals',
    'mark_step_failed',
    'cancel_pipeline_run',
    'get_pipeline_run',
    'dispatch_step_job',
    '_emit_pipeline_event',
    '_emit_pipeline_event_tx',
    '_event_generation',
    '_emit_pipeline_audit',
    'compute_cache_key',
    'lookup_cache',
    'save_cache_entry',
    'invalidate_cache',
    'set_step_contract',
    'get_step_contracts',
    'validate_contract_output',
    'set_conditional_edge',
    'get_conditionals',
    'evaluate_condition',
    'get_pipeline_lineage',
    'reconcile_stale_runs',
    'pipeline_reconcile_handler',
    'advance_linked_pipeline_for_job',
]
