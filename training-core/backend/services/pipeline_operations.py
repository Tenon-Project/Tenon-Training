"""流水线定义与运行的状态机操作（声明式数据层）。

覆盖流水线的创建/校验/更新/删除、运行触发与推进（依赖解锁、条件分支、
步骤重试与传递跳过）、步骤任务派发与终态对账、产物绑定解析、步骤输入/
输出契约与缓存条目管理。所有写操作在事务内完成并带确定性 write_key 幂等。
"""

from __future__ import annotations

import uuid
import hashlib
import json
import traceback
from collections.abc import Mapping as ABCMapping, Sequence as ABCSequence
from datetime import timedelta
from typing import Any, Mapping, Sequence

from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.data import DataFilter, DataSort
from src.plugin_sdk.time import system_now

from ..artifact_delivery import ResolvedArtifactInput, parse_artifact_inputs, parse_artifact_outputs
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..errors import human_step_error
from ..models import JobState, ProjectRole, SubmittedVia
from ..repositories.pipelines import PipelineRepository, key
from ..repositories.project_management import ProjectManagementRepository
from ..serializers import parse_pipeline_edge, parse_pipeline_step

from . import pipeline as facade


def data():
    """取 training-core 插件的 DataClient；插件不可用时抛 RuntimeError。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin.ctx.data


def repo(source=None) -> PipelineRepository:
    """构造流水线仓储；传入事务对象时绑定到该事务。"""
    return PipelineRepository(source or data())


def _run_definition(repository, run):
    """取运行记录的冻结定义快照；定义损坏时返回 None。"""
    try:
        return repository.definition_for_run(run)
    except ValidationError:
        return None


def require_project(
    project_id: str,
    actor_user_id: int | None = None,
    *,
    actor_is_superuser: bool = False,
):
    """校验项目存在且操作者有成员资格（超管或缺省 actor 跳过成员校验）。

    Raises:
        NotFound: 项目不存在。
        IDORError: 操作者不是项目成员。
    """
    repository = ProjectManagementRepository(data())
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    if actor_user_id is None or actor_is_superuser:
        return project
    if project.owner_user_id == actor_user_id:
        return project
    member = repository.member(project_id, actor_user_id)
    if member is None or member.role not in ProjectRole.ALL:
        raise IDORError('不是项目成员')
    return project


def _definition_values(step_def: Mapping[str, Any]) -> tuple[str, dict]:
    """解析步骤定义，返回 (step_key, 规范化字段字典)。"""
    parsed = parse_pipeline_step(step_def)
    return parsed['step_key'], parsed


def _validate_definition(
    steps: Sequence[Mapping[str, Any]], edges: Sequence[Mapping[str, Any]],
) -> tuple[list[dict], list[dict[str, str]], list[dict[str, Any]]]:
    """校验步骤/边草稿：结构、step_key 唯一性、边引用、DAG 无环与产物绑定。

    Returns:
        (解析后的步骤, 规范化的边, 问题与告警列表) 三元组；
        ``step_incomplete`` 计入告警，其余计入错误。
    """
    if not isinstance(steps, ABCSequence) or isinstance(steps, (str, bytes, bytearray)):
        raise ValidationError('steps 必须是数组')
    if not isinstance(edges, ABCSequence) or isinstance(edges, (str, bytes, bytearray)):
        raise ValidationError('edges 必须是数组')

    parsed_steps = [parse_pipeline_step(value, index=index) for index, value in enumerate(steps)]
    step_keys = [str(value['step_key']) for value in parsed_steps]
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    for step_key in step_keys:
        if step_key in seen:
            issues.append({'code': 'duplicate_step_key', 'step_key': step_key})
        seen.add(step_key)

    normalized_edges: list[dict[str, str]] = []
    for index, value in enumerate(edges):
        edge = parse_pipeline_edge(value, index=index)
        if edge['from_step_key'] not in seen:
            issues.append({'code': 'missing_edge_step', 'step_key': edge['from_step_key']})
            continue
        if edge['to_step_key'] not in seen:
            issues.append({'code': 'missing_edge_step', 'step_key': edge['to_step_key']})
            continue
        if edge['from_step_key'] == edge['to_step_key']:
            issues.append({'code': 'self_edge', 'step_key': edge['from_step_key']})
        normalized_edges.append(edge)

    if not step_keys:
        issues.append({'code': 'no_steps'})
    elif not any(issue['code'] in {'duplicate_step_key', 'missing_edge_step', 'self_edge'} for issue in issues):
        # 编辑器草稿以稳定的 step_key 表达；共享 DAG 校验器接受不透明
        # 步骤标识，因此这一写前阶段直接用这些 key 作标识，而不传它
        # 不消费的 from_step_key/to_step_key 字段名。
        valid, _ = facade.validate_dag(
            step_keys,
            [
                {
                    'from_step_id': edge['from_step_key'],
                    'to_step_id': edge['to_step_key'],
                }
                for edge in normalized_edges
            ],
        )
        if not valid:
            issues.append({'code': 'cycle'})

    issues.extend(_artifact_binding_issues(parsed_steps, normalized_edges))
    warnings: list[dict[str, Any]] = []
    for step in parsed_steps:
        spec = step['job_spec_json']
        missing: list[str] = []
        if not spec.get('env_preset_version_id'):
            missing.append('environment')
        if not spec.get('entrypoint'):
            missing.append('entrypoint')
        gpu = spec.get('gpu_request')
        if not isinstance(gpu, dict) or not gpu.get('vendor'):
            missing.append('gpu')
        if missing:
            warnings.append({
                'code': 'step_incomplete',
                'step_key': step['step_key'],
                'fields': missing,
            })
    return parsed_steps, normalized_edges, issues + warnings


def _artifact_binding_issues(steps: list[dict], edges: list[dict[str, str]]) -> list[dict[str, str]]:
    """校验步骤间产物绑定：来源必须是依赖、输出必须已声明且非多文件。"""
    outputs_by_step = {
        step['step_key']: {output['name']: output.get('mode', 'file') for output in step['job_spec_json'].get('outputs', [])}
        for step in steps
    }
    dependencies = {(edge['from_step_key'], edge['to_step_key']) for edge in edges}
    issues = []
    for step in steps:
        target = step['step_key']
        for item in step['job_spec_json'].get('inputs', []):
            source = item['from_step_key']
            name = item['output_name']
            if source == target or (source, target) not in dependencies:
                code = 'artifact_source_not_dependency'
            elif name not in outputs_by_step[source]:
                code = 'artifact_output_not_declared'
            elif outputs_by_step[source][name] == 'files':
                code = 'artifact_output_multiple'
            else:
                continue
            issues.append({
                'code': code, 'step_key': target, 'from_step_key': source, 'output_name': name,
            })
    return issues


def _create_steps_edges(
    repository: PipelineRepository, pipeline_id: str,
    steps: Sequence[Mapping[str, Any]], edges: Sequence[Mapping[str, str]],
    *, generation: object,
):
    """在事务内批量创建步骤与边，写键按 generation 幂等；返回 (step_map, 边列表)。"""
    if not isinstance(steps, ABCSequence) or isinstance(steps, (str, bytes, bytearray)):
        raise ValidationError('steps 必须是数组')
    if not isinstance(edges, ABCSequence) or isinstance(edges, (str, bytes, bytearray)):
        raise ValidationError('edges 必须是数组')
    parsed_steps, _, issues = _validate_definition(steps, edges)
    binding_error = next((issue for issue in issues if issue['code'].startswith('artifact_')), None)
    if binding_error:
        raise ValidationError(
            f"步骤 {binding_error['step_key']} 无法引用 {binding_error['from_step_key']} 的产物 {binding_error['output_name']}"
        )
    step_map = {}
    for index, step_def in enumerate(parsed_steps):
        step_key, values = _definition_values(step_def)
        if step_key in step_map:
            raise ValidationError(f'重复 step_key: {step_key}')
        step = repository.create(
            'PipelineStep', {'pipeline_id': pipeline_id, **values},
            write_key=key('pipeline-step', pipeline_id, generation, index, step_key),
        )
        step_map[step_key] = step
    resolved = []
    for index, edge_def in enumerate(edges):
        normalized_edge = parse_pipeline_edge(edge_def, index=index)
        from_key = normalized_edge['from_step_key']
        to_key = normalized_edge['to_step_key']
        if from_key not in step_map:
            raise ValidationError(f'边引用不存在的 step_key: {from_key}')
        if to_key not in step_map:
            raise ValidationError(f'边引用不存在的 step_key: {to_key}')
        edge = repository.create('PipelineEdge', {
            'pipeline_id': pipeline_id, 'from_step_id': step_map[from_key].id,
            'to_step_id': step_map[to_key].id,
        }, write_key=key('pipeline-edge', pipeline_id, generation, index, from_key, to_key))
        resolved.append({'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id})
    return step_map, resolved


def create_pipeline(
    actor_user_id: int, *, project_id: str, name: str, description: str = '',
    steps: Sequence[Mapping[str, Any]] = (), edges: Sequence[Mapping[str, str]] = (),
) -> dict:
    """创建流水线：事务内写流水线、步骤与边，并落 DAG 校验结果。

    Raises:
        ValidationError: name 为空或步骤/边/产物绑定校验失败。
        Conflict: 写键冲突。
    """
    if not name or not name.strip():
        raise ValidationError('name 不能为空')
    require_project(project_id)
    write_key = f'pipeline-create:{uuid.uuid4()}'
    try:
        with data().transaction() as transaction:
            from .job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=str(project_id))
            repository = repo(transaction)
            pipeline = repository.create('Pipeline', {
                'project_id': project_id, 'name': name.strip(), 'description': description,
                'created_by_user_id': actor_user_id, 'version': 1,
                'is_valid': False, 'validation_error': None,
            }, write_key=write_key)
            step_map, resolved = _create_steps_edges(
                repository, pipeline.id, steps, edges, generation=pipeline.version,
            )
            valid, error = facade.validate_dag(
                [step.id for step in step_map.values()], resolved,
            )
            pipeline = repository.update('Pipeline', pipeline, {
                'is_valid': valid, 'validation_error': error or None,
            })
    except PluginConflictError as exc:
        raise Conflict('流水线创建冲突') from exc
    facade._emit_pipeline_audit(
        'training.pipeline.created', actor_user_id, f'流水线已创建: {pipeline.name}',
    )
    return {
        'pipeline_id': pipeline.id, 'name': pipeline.name, 'is_valid': valid,
        'validation_error': error or None, 'step_count': len(step_map),
        'edge_count': len(resolved),
    }


def validate_pipeline_definition(
    actor_user_id: int, *, pipeline_id: str, name: str | None = None,
    description: str | None = None, steps: Sequence[Mapping[str, Any]] | None = None,
    edges: Sequence[Mapping[str, Any]] | None = None,
    actor_is_superuser: bool = False,
) -> dict:
    """校验编辑器草稿但不写入新流水线版本；缺省字段取当前已存定义。"""
    pipeline = repo().pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    require_project(
        pipeline.project_id,
        actor_user_id,
        actor_is_superuser=actor_is_superuser,
    )
    if name is not None and not name.strip():
        raise ValidationError('name 不能为空')
    repository = repo()
    if steps is None:
        current_steps = repository.steps(pipeline.id)
        steps = [{
            'name': step.name, 'step_key': step.step_key, 'description': step.description,
            'job_spec_json': {key: value for key, value in step.job_spec_json.items() if key != 'code_snapshot_id'}, 'retry_limit': step.retry_limit,
            'order_index': step.order_index,
        } for step in current_steps]
    if edges is None:
        current_steps = {step.id: step.step_key for step in repository.steps(pipeline.id)}
        edges = [{
            'from_step_key': current_steps.get(edge.from_step_id, ''),
            'to_step_key': current_steps.get(edge.to_step_id, ''),
        } for edge in repository.edges(pipeline.id)]

    parsed_steps, normalized_edges, issues = _validate_definition(steps, edges)
    errors = [issue for issue in issues if issue['code'] != 'step_incomplete']
    warnings = [issue for issue in issues if issue['code'] == 'step_incomplete']
    return {
        'pipeline_id': pipeline.id,
        'is_valid': not errors,
        'ready_to_run': not errors and not warnings,
        'errors': errors,
        'warnings': warnings,
        'step_count': len(parsed_steps),
        'edge_count': len(normalized_edges),
    }


def _step_is_ready_to_run(step) -> bool:
    """判断步骤是否配置完整（环境、入口、GPU vendor）可执行。"""
    spec = step.job_spec_json if isinstance(step.job_spec_json, ABCMapping) else {}
    gpu = spec.get('gpu_request')
    return bool(
        spec.get('env_preset_version_id')
        and spec.get('entrypoint')
        and isinstance(gpu, ABCMapping)
        and gpu.get('vendor')
    )


def _pipeline_is_ready_to_run(pipeline, steps) -> bool:
    """把编辑器的完整性门槛投影到读 API。

    ``is_valid`` 仍仅作 DAG 校验标志供既有状态机消费；``ready_to_run``
    才是公开的执行门槛，未配置完整的草稿不会被当作可运行。
    """
    return bool(pipeline.is_valid and steps and all(_step_is_ready_to_run(step) for step in steps))


def _serialize_pipeline(repository: PipelineRepository, pipeline) -> dict:
    """序列化流水线详情：步骤、边、最近运行与创建者展示名。"""
    steps = repository.steps(pipeline.id)
    edges = repository.edges(pipeline.id)
    latest_run = repository.first(
        'PipelineRun', (DataFilter('pipeline_id', 'eq', pipeline.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id')),
    )
    owner_name = ''
    try:
        from .identity import user_summary_map

        summary = user_summary_map([pipeline.created_by_user_id]).get(pipeline.created_by_user_id)
        if summary:
            owner_name = str(summary.get('display_name') or summary.get('username') or '').strip()
    except Exception:
        owner_name = ''
    return {
        'pipeline_id': pipeline.id, 'project_id': pipeline.project_id,
        'name': pipeline.name, 'description': pipeline.description,
        'is_valid': pipeline.is_valid, 'validation_error': pipeline.validation_error,
        'ready_to_run': _pipeline_is_ready_to_run(pipeline, steps),
        'version': pipeline.version,
        'created_at': pipeline.created_at.isoformat() if pipeline.created_at else None,
        'updated_at': pipeline.updated_at.isoformat() if pipeline.updated_at else None,
        'step_count': len(steps),
        'trigger_mode': 'manual',
        'latest_run_state': latest_run.state if latest_run else None,
        'latest_run_at': (
            (latest_run.finished_at or latest_run.started_at or latest_run.created_at).isoformat()
            if latest_run and (latest_run.finished_at or latest_run.started_at or latest_run.created_at)
            else None
        ),
        'owner_name': owner_name,
        'steps': [{
            'step_id': step.id, 'step_key': step.step_key, 'name': step.name,
            'description': step.description, 'job_spec_json': {key: value for key, value in step.job_spec_json.items() if key != 'code_snapshot_id'},
            'retry_limit': step.retry_limit, 'order_index': step.order_index,
        } for step in steps],
        'edges': [{
            'edge_id': edge.id, 'from_step_id': edge.from_step_id,
            'to_step_id': edge.to_step_id,
        } for edge in edges],
    }


def get_pipeline(pipeline_id: str) -> dict:
    """取流水线详情；不存在时抛 NotFound。"""
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    return _serialize_pipeline(repository, pipeline)


def list_pipelines(
    actor_user_id: int,
    *,
    project_id: str,
    limit: int = 100,
    actor_is_superuser: bool = False,
) -> list[dict]:
    """列出项目内流水线概览：步骤数、校验状态、最近运行与创建者名。"""
    require_project(
        project_id,
        actor_user_id,
        actor_is_superuser=actor_is_superuser,
    )
    maximum = max(1, min(int(limit or 100), 500))
    repository = repo()
    rows = repository.list(
        'Pipeline', (DataFilter('project_id', 'eq', project_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id')),
        maximum=maximum,
    )
    if not rows:
        return []

    # 列表页需要真实的概览数据而不是让 UI 从定义端点猜测。这些都是
    # 本插件拥有的声明式数据读取；创建者标签经宿主公开用户端口获取，
    # 绝不暴露内部数字用户 ID。
    owner_names: dict[int, str] = {}
    try:
        from .identity import user_summary_map

        owner_summaries = user_summary_map(row.created_by_user_id for row in rows)
        owner_names = {
            user_id: str(summary.get('display_name') or summary.get('username') or '').strip()
            for user_id, summary in owner_summaries.items()
        }
    except Exception:
        owner_names = {}

    result: list[dict] = []
    for row in rows:
        steps = repository.steps(row.id)
        latest_run = repository.first(
            'PipelineRun', (DataFilter('pipeline_id', 'eq', row.id),),
            ordering=(DataSort('created_at', 'desc'), DataSort('id')),
        )
        result.append({
            'pipeline_id': row.id, 'project_id': row.project_id, 'name': row.name,
            'description': row.description, 'version': row.version, 'is_valid': row.is_valid,
            'validation_error': row.validation_error,
            'ready_to_run': _pipeline_is_ready_to_run(row, steps),
            'created_at': row.created_at.isoformat() if row.created_at else None,
            'updated_at': row.updated_at.isoformat() if row.updated_at else None,
            'step_count': len(steps),
            # 当前契约只有显式 run 入口，没有定时触发字段；不要在 UI
            # 暗示“定时”已经存在。
            'trigger_mode': 'manual',
            'latest_run_state': latest_run.state if latest_run else None,
            'latest_run_at': (
                (latest_run.finished_at or latest_run.started_at or latest_run.created_at).isoformat()
                if latest_run and (latest_run.finished_at or latest_run.started_at or latest_run.created_at)
                else None
            ),
            'owner_name': owner_names.get(row.created_by_user_id, ''),
        })
    return result


def update_pipeline(
    actor_user_id: int, *, pipeline_id: str, name: str | None = None,
    description: str | None = None, steps: Sequence[Mapping[str, Any]] | None = None,
    edges: Sequence[Mapping[str, str]] | None = None,
    actor_is_superuser: bool = False,
) -> dict:
    """更新流水线元数据；提供 steps 时事务内重建步骤/边并迁移契约与条件。

    重建按 step_key 对齐旧契约与条件分支；无法对齐的旧定义被丢弃。

    Raises:
        NotFound: 流水线不存在。
        ValidationError: name 为空或新定义校验失败。
        Conflict: 并发修改冲突。
    """
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    require_project(
        pipeline.project_id,
        actor_user_id,
        actor_is_superuser=actor_is_superuser,
    )
    if name is not None and not name.strip():
        raise ValidationError('name 不能为空')
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            pipeline = tx.pipeline(pipeline_id)
            if pipeline is None:
                raise NotFound('流水线不存在')
            pipeline = tx.update('Pipeline', pipeline, {'version': pipeline.version})
            changes = {}
            if name is not None:
                changes['name'] = name.strip()
            if description is not None:
                changes['description'] = description
            valid = pipeline.is_valid
            error = pipeline.validation_error or ''
            if steps is not None:
                old_steps = tx.steps(pipeline.id)
                old_contracts = tx.list(
                    'PipelineStepContract',
                    (DataFilter('pipeline_id', 'eq', pipeline.id),),
                )
                old_conditionals = tx.conditionals(pipeline_id=pipeline.id)
                for model, rows in (
                    ('PipelineConditional', old_conditionals),
                    ('PipelineStepContract', tx.list(
                        'PipelineStepContract',
                        (DataFilter('pipeline_id', 'eq', pipeline.id),),
                    )),
                    ('PipelineEdge', tx.edges(pipeline.id)),
                    ('PipelineStep', tx.steps(pipeline.id)),
                ):
                    for row in rows:
                        tx.delete(model, row)
                step_map, resolved = _create_steps_edges(
                    tx, pipeline.id, steps, edges or (), generation=pipeline.version + 1,
                )
                valid, error = facade.validate_dag(
                    [step.id for step in step_map.values()], resolved,
                )
                new_steps_by_key = {step_key: step for step_key, step in step_map.items()}
                for contract in old_contracts:
                    old_step = next(
                        (step for step in old_steps if step.id == contract.pipeline_step_id),
                        None,
                    )
                    new_step = new_steps_by_key.get(old_step.step_key) if old_step else None
                    if new_step is None:
                        continue
                    tx.create('PipelineStepContract', {
                        'pipeline_step_id': new_step.id, 'pipeline_id': pipeline.id,
                        'project_id': pipeline.project_id, 'contract_type': contract.contract_type,
                        'name': contract.name, 'schema_json': contract.schema_json,
                        'artifact_uri_pattern': contract.artifact_uri_pattern,
                        'required': contract.required,
                    }, write_key=key(
                        'pipeline-contract-version', pipeline.id, pipeline.version + 1,
                        new_step.step_key, contract.contract_type, contract.name,
                    ))
                new_edge_pairs = {(edge['from_step_id'], edge['to_step_id']) for edge in resolved}
                for conditional in old_conditionals:
                    old_from = next((step for step in old_steps if step.id == conditional.from_step_id), None)
                    old_to = next((step for step in old_steps if step.id == conditional.to_step_id), None)
                    new_from = new_steps_by_key.get(old_from.step_key) if old_from else None
                    new_to = new_steps_by_key.get(old_to.step_key) if old_to else None
                    if new_from is None or new_to is None or (new_from.id, new_to.id) not in new_edge_pairs:
                        continue
                    tx.create('PipelineConditional', {
                        'pipeline_id': pipeline.id, 'from_step_id': new_from.id,
                        'to_step_id': new_to.id, 'condition_expr': conditional.condition_expr,
                        'condition_type': conditional.condition_type, 'priority': conditional.priority,
                    }, write_key=key(
                        'pipeline-conditional-version', pipeline.id, pipeline.version + 1,
                        new_from.step_key, new_to.step_key,
                    ))
                changes.update({
                    'is_valid': valid, 'validation_error': error or None,
                    'version': pipeline.version + 1,
                })
            if changes:
                pipeline = tx.update('Pipeline', pipeline, changes)
    except PluginConflictError as exc:
        raise Conflict('流水线已被其他请求修改，请重试') from exc
    facade._emit_pipeline_audit(
        'training.pipeline.updated', actor_user_id, f'流水线更新: {pipeline.name}',
    )
    return {
        'pipeline_id': pipeline.id, 'name': pipeline.name, 'is_valid': pipeline.is_valid,
        'validation_error': pipeline.validation_error, 'version': pipeline.version,
    }


def trigger_pipeline_run(
    actor_user_id: int, *, pipeline_id: str, experiment_id: str | None = None,
    actor_is_superuser: bool = False,
) -> dict:
    """触发流水线运行：冻结定义快照、创建运行与步骤运行并派发入口步骤。

    必须指定项目内实验；DAG 无效或无步骤时拒绝。事务提交后以真实触发者
    身份派发入口步骤，派发失败即标记步骤失败驱动运行收敛。

    Raises:
        NotFound: 流水线不存在。
        ValidationError: 实验缺失/跨项目、流水线无效或无步骤。
        Conflict: 运行创建写键冲突。
    """
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    # 步骤任务必须归属实验（Job 模型实验非空）：缺省或跨项目实验在创建
    # 运行前拒绝，避免产生入口必然派发失败、最终只能收敛为 failed 的运行。
    normalized_experiment = str(experiment_id or '').strip()
    if not normalized_experiment:
        raise ValidationError('触发运行必须选择实验')
    from ..repositories.experiment_reads import ExperimentReadRepository
    if ExperimentReadRepository(data()).get_for_project(
        pipeline.project_id, normalized_experiment,
    ) is None:
        raise ValidationError('实验不存在或不属于流水线所属项目')
    if not pipeline.is_valid:
        raise ValidationError('流水线未通过 DAG 校验，无法执行')
    steps = repository.steps(pipeline.id)
    edges = repository.edges(pipeline.id)
    if not steps:
        raise ValidationError('流水线没有步骤')
    edge_values = [
        {'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id}
        for edge in edges
    ]
    entry_ids = set(facade._get_entry_steps([step.id for step in steps], edge_values))
    started_at = system_now()
    run_key = f'pipeline-run:{uuid.uuid4()}'
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            pipeline = tx.pipeline(pipeline_id)
            if pipeline is None:
                raise NotFound('流水线不存在')
            pipeline = tx.update('Pipeline', pipeline, {'version': pipeline.version})
            definition = tx.capture_definition(pipeline)
            if not pipeline.is_valid or not definition.steps:
                raise ValidationError('流水线没有可执行步骤')
            steps = definition.steps
            edge_values = [{'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id}
                for edge in definition.edges]
            entry_ids = set(facade._get_entry_steps([step.id for step in steps], edge_values))
            run = tx.create('PipelineRun', {
                'pipeline_id': pipeline.id, 'project_id': pipeline.project_id,
                'definition_snapshot': definition.to_payload(),
                'experiment_id': normalized_experiment,
                'triggered_by_user_id': actor_user_id,
                # 记录触发者是否为系统管理员：worker 侧下游补派没有 HTTP
                # actor，只能凭运行记录代触发者提交任务，此标志决定其能否
                # 走提交层的超级管理员旁路（非成员管理员触发的运行依赖它）。
                'triggered_by_is_superuser': bool(actor_is_superuser),
                'state': 'running',
                'started_at': started_at,
            }, write_key=run_key)
            for step in steps:
                tx.create('PipelineStepRun', {
                    'pipeline_run_id': run.id, 'pipeline_step_id': step.id,
                    'state': 'pending' if step.id in entry_ids else 'waiting_deps',
                }, write_key=key('pipeline-step-run', run.id, step.id))
            facade._emit_pipeline_event_tx(
                tx, 'training.pipeline.run_started', run.id, pipeline.project_id,
                {'pipeline_id': pipeline.id, 'entry_steps': list(entry_ids)},
            )
    except PluginConflictError as exc:
        raise Conflict('流水线运行创建冲突') from exc
    facade._emit_pipeline_audit(
        'training.pipeline.run_started', actor_user_id, f'流水线运行启动: {pipeline.name}',
    )
    # 事务提交后派发入口步骤（真实触发者身份）；派发失败即标记步骤失败，
    # 驱动运行进入终态，避免入口步骤永久停在 pending 的断链运行。
    dispatched_jobs: list[str] = []
    for step_id in sorted(entry_ids):
        result = dispatch_step_job(
            actor_user_id,
            pipeline_run_id=run.id,
            pipeline_step_id=step_id,
            experiment_id=normalized_experiment,
            actor_is_superuser=actor_is_superuser,
        )
        if 'error' in result:
            mark_step_failed(run_id=run.id, step_id=step_id, error_message=result['error'])
        else:
            dispatched_jobs.append(str(result.get('job_id') or ''))
    return {
        'run_id': run.id, 'pipeline_id': pipeline.id, 'state': 'running',
        'entry_steps': sorted(entry_ids), 'total_steps': len(steps),
        'dispatched_jobs': dispatched_jobs,
    }


def _duration_seconds(started_at, finished_at) -> int | None:
    """计算运行时长秒数（未结束按当前时间）；时间戳非法时返回 None。"""
    if started_at is None:
        return None
    end = finished_at or system_now()
    try:
        return max(0, int((end - started_at).total_seconds()))
    except (AttributeError, TypeError, ValueError):
        return None


def _pipeline_input_summary(project_id: str, steps) -> dict[str, object]:
    """构造运行详情页的项目级、展示安全的输入摘要。

    流水线步骤持久化的是类 JobSpec 对象而非 TrainingJob DTO。只解析
    属于本项目的引用并暴露标签，绝不暴露原始 UUID、宿主 Secret 引用
    或 Secret 值。
    """
    from ..repositories.datasets import DatasetRepository
    from ..repositories.env_presets import EnvPresetRepository
    from ..repositories.project_secrets import ProjectSecretRepository

    client = data()
    env_repository = EnvPresetRepository(client)
    dataset_repository = DatasetRepository(client)
    secret_repository = ProjectSecretRepository(client)
    environments: list[dict[str, str]] = []
    datasets: list[dict[str, str]] = []
    secrets: list[dict[str, str]] = []
    entrypoints: list[str] = []
    gpu_requests: list[dict[str, object]] = []

    def append_unique(items: list[dict[str, object]], item: dict[str, object], key_name: str = 'label') -> None:
        """按 key_name 去重后追加条目到列表。"""
        if not any(existing.get(key_name) == item.get(key_name) for existing in items):
            items.append(item)

    for step in steps:
        spec = step.job_spec_json if isinstance(step.job_spec_json, ABCMapping) else {}
        env_id = str(spec.get('env_preset_version_id') or '').strip()
        if env_id:
            try:
                version = env_repository.get_version(env_id)
                preset = env_repository.get_preset(version.preset_id) if version else None
                if version and preset and version.project_id == project_id and preset.project_id == project_id:
                    append_unique(environments, {
                        'label': f'{preset.name} v{version.version}', 'step_name': step.name,
                    })
            except (TypeError, ValueError, KeyError, NotFound):
                pass

        dataset_ids = spec.get('dataset_version_ids') or []
        if isinstance(dataset_ids, (list, tuple)):
            for dataset_id in dataset_ids:
                try:
                    version = dataset_repository.get('DatasetVersion', str(dataset_id))
                    dataset = dataset_repository.get('Dataset', version.dataset_id) if version else None
                    if version and dataset and version.project_id == project_id and dataset.project_id == project_id:
                        append_unique(datasets, {
                            'label': f'{dataset.name} {version.version_name}'.strip(),
                            'step_name': step.name,
                        })
                except (TypeError, ValueError, KeyError, NotFound):
                    pass

        secret_refs = spec.get('secret_refs') or []
        if isinstance(secret_refs, (list, tuple)):
            for secret_ref in secret_refs:
                try:
                    secret = secret_repository.get_by_name(project_id, str(secret_ref))
                    if secret and secret.project_id == project_id and secret.revoked_at is None:
                        append_unique(secrets, {'label': secret.name, 'step_name': step.name})
                except (TypeError, ValueError, KeyError, NotFound):
                    pass

        entrypoint = str(spec.get('entrypoint') or '').strip()
        if entrypoint and entrypoint not in entrypoints:
            entrypoints.append(entrypoint)

        gpu = spec.get('gpu_request')
        if isinstance(gpu, ABCMapping):
            count = gpu.get('count')
            vendor = str(gpu.get('vendor') or '').strip()
            min_memory = gpu.get('min_memory_gb')
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                request = {
                    'count': count,
                    'vendor': vendor,
                    'min_memory_gb': min_memory if isinstance(min_memory, (int, float)) else 0,
                    'step_name': step.name,
                }
                if not any(
                    existing.get('count') == request['count']
                    and existing.get('vendor') == request['vendor']
                    and existing.get('min_memory_gb') == request['min_memory_gb']
                    for existing in gpu_requests
                ):
                    gpu_requests.append(request)

    return {
        'environments': environments,
        'datasets': datasets,
        'secrets': secrets,
        'entrypoints': entrypoints,
        'gpu_requests': gpu_requests,
    }


def _serialize_run(repository: PipelineRepository, run) -> dict:
    """序列化运行详情：按定义顺序排列步骤运行，附输入摘要与耗时。"""
    definition = _run_definition(repository, run)
    pipeline_steps = definition.steps if definition else ()
    step_order = {step.id: index for index, step in enumerate(pipeline_steps)}
    recorded_steps = repository.step_runs(run.id)
    step_runs = sorted(
        recorded_steps,
        key=lambda step_run: (
            step_order.get(step_run.pipeline_step_id, len(step_order)),
            step_run.id,
        ),
    ) if definition else recorded_steps
    steps = {step.id: step for step in pipeline_steps}
    from ..repositories.job_queries import JobQueryRepository
    jobs = JobQueryRepository(data()).get_many(tuple(str(step.job_id) for step in step_runs if step.job_id)) if not definition else {}
    input_summary = _pipeline_input_summary(run.project_id, pipeline_steps)
    return {
        'run_id': run.id, 'pipeline_id': run.pipeline_id, 'project_id': run.project_id,
        'pipeline_name': definition.name if definition else run.id,
        'pipeline_version': definition.version if definition else None,
        'experiment_id': run.experiment_id, 'state': run.state,
        'started_at': run.started_at.isoformat() if run.started_at else None,
        'finished_at': run.finished_at.isoformat() if run.finished_at else None,
        'created_at': run.created_at.isoformat() if run.created_at else None,
        'updated_at': run.updated_at.isoformat() if run.updated_at else None,
        'triggered_by': _common_user_display_name(run.triggered_by_user_id),
        'trigger_mode': 'manual',
        'error_message': run.error_message,
        'duration_seconds': _duration_seconds(run.started_at, run.finished_at),
        'inputs': input_summary,
        'steps': [{
            'step_run_id': sr.id, 'step_id': sr.pipeline_step_id,
            'step_key': steps[sr.pipeline_step_id].step_key if sr.pipeline_step_id in steps else sr.pipeline_step_id,
            'step_name': steps[sr.pipeline_step_id].name if sr.pipeline_step_id in steps else (
                jobs[str(sr.job_id)].entrypoint if sr.job_id and str(sr.job_id) in jobs
                and jobs[str(sr.job_id)].project_id == run.project_id else sr.pipeline_step_id),
            'job_id': sr.job_id, 'state': sr.state, 'retry_attempt': sr.retry_attempt,
            'retry_limit': steps[sr.pipeline_step_id].retry_limit if sr.pipeline_step_id in steps else None,
            'started_at': sr.started_at.isoformat() if sr.started_at else None,
            'finished_at': sr.finished_at.isoformat() if sr.finished_at else None,
            'error_message': sr.error_message,
            'duration_seconds': _duration_seconds(sr.started_at, sr.finished_at),
        } for sr in step_runs],
    }


def _common_user_display_name(user_id: int) -> str:
    """尽力取用户展示名；查询失败时返回空串。"""
    try:
        from ._common import user_display_name
        return user_display_name(user_id)
    except (TypeError, ValueError, KeyError, RuntimeError):
        return ''


def get_pipeline_run(run_id: str) -> dict:
    """取流水线运行详情；不存在时抛 NotFound。"""
    repository = repo()
    run = repository.run(run_id)
    if run is None:
        raise NotFound('流水线运行不存在')
    return _serialize_run(repository, run)


def _skip_unstarted_branches(tx, step_map, roots, edge_values, now) -> list[str]:
    """把根步骤及其全部未开始的传递下游置为 skipped；返回被跳过 ID。"""
    blocked = set(roots)
    for root in roots:
        blocked.update(facade._get_transitive_downstream_steps(root, edge_values))
    skipped = []
    for step_id in sorted(blocked):
        step = step_map.get(step_id)
        if step is None or step.state not in ('pending', 'waiting_deps'):
            continue
        step_map[step_id] = tx.update('PipelineStepRun', step, {
            'state': 'skipped', 'finished_at': now,
        })
        skipped.append(step_id)
    return skipped


def _fail_unfrozen_steps(tx, step_map, now) -> list[str]:
    """把定义无法恢复时仍未开始的步骤全部置为 failed；返回失败 ID。"""
    failed = []
    for step_id, step in tuple(step_map.items()):
        if step.state not in ('pending', 'waiting_deps'):
            continue
        step_map[step_id] = tx.update('PipelineStepRun', step, {
            'state': 'failed', 'finished_at': now,
            'error_message': '运行定义无法恢复，请重新运行流水线',
        })
        failed.append(step_id)
    return failed


def advance_pipeline_run(
    *, run_id: str, completed_step_id: str, completed_job_id: str | None = None,
    step_context: dict | None = None,
) -> dict:
    """推进运行：标记步骤完成、解锁下游、评估条件跳过并收敛运行终态。

    延迟到达的事件（运行已终态）被忽略而不是抛错。定义无法恢复时
    未开始的步骤全部置为失败。

    Raises:
        NotFound: 运行或步骤不存在。
        ValidationError: 步骤已终态。
        Conflict: 并发推进冲突。
    """
    repository = repo()
    run = repository.run(run_id)
    if run is None:
        raise NotFound('流水线运行不存在')
    if run.state in facade.TERMINAL_RUN_STATES:
        # 延迟到达的完成事件：运行已终态（如已取消），忽略推进，避免事件路径抛错。
        return {
            'run_id': run.id, 'unblocked_steps': [], 'pipeline_state': run.state,
            'action': 'ignored', 'reason': 'run_terminal',
        }
    now = system_now()
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            run = tx.run(run_id)
            if run.state in facade.TERMINAL_RUN_STATES:
                return {
                    'run_id': run.id, 'unblocked_steps': [], 'pipeline_state': run.state,
                    'action': 'ignored', 'reason': 'run_terminal',
                }
            step_runs = tx.step_runs(run_id)
            step_map = {row.pipeline_step_id: row for row in step_runs}
            completed = step_map.get(completed_step_id)
            if completed is None:
                raise NotFound('步骤运行不存在')
            if completed_job_id is not None and (completed.job_id != completed_job_id or completed.state != 'running'):
                return {'run_id': run.id, 'unblocked_steps': [], 'pipeline_state': run.state,
                    'action': 'ignored', 'reason': 'job_execution_mismatch'}
            if completed.state in facade.TERMINAL_STEP_STATES:
                raise ValidationError(f'步骤已终态: {completed.state}')
            completed = tx.update('PipelineStepRun', completed, {
                'state': 'completed', 'job_id': completed_job_id or completed.job_id,
                'finished_at': now,
            })
            step_map[completed_step_id] = completed
            definition = _run_definition(tx, run)
            if definition is None:
                _fail_unfrozen_steps(tx, step_map, now)
            edge_values = [{
                'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id,
            } for edge in definition.edges] if definition else []
            unblocked = []
            for downstream_id in facade._get_downstream_steps(completed_step_id, edge_values):
                downstream = step_map.get(downstream_id)
                if downstream is None or downstream.state not in ('waiting_deps', 'pending'):
                    continue
                upstream_ids = facade._get_upstream_steps(downstream_id, edge_values)
                if all(
                    step_map.get(upstream_id)
                    and step_map[upstream_id].state == 'completed'
                    for upstream_id in upstream_ids
                ):
                    downstream = tx.update(
                        'PipelineStepRun', downstream, {'state': 'pending'},
                    )
                    step_map[downstream_id] = downstream
                    unblocked.append(downstream_id)
            skipped = []
            if definition is not None:
                context = step_context if step_context is not None else {'status': 'completed', 'job_id': completed.job_id}
                for conditional in (row for row in definition.conditionals if row.from_step_id == completed_step_id) if definition else ():
                    if facade.evaluate_condition(
                        conditional.condition_type, conditional.condition_expr, context,
                    ):
                        continue
                    target = step_map.get(conditional.to_step_id)
                    if target is not None and target.state in ('pending', 'waiting_deps'):
                        skipped.append(conditional.to_step_id)
                skipped = _skip_unstarted_branches(tx, step_map, skipped, edge_values, now)
                unblocked = [step_id for step_id in unblocked if step_id not in set(skipped)]
            refreshed = tx.step_runs(run_id)
            all_terminal = all(row.state in facade.TERMINAL_STEP_STATES for row in refreshed)
            any_failed = any(row.state == 'failed' for row in refreshed)
            new_state = 'failed' if all_terminal and any_failed else (
                'completed' if all_terminal else 'running'
            )
            if all_terminal:
                run = tx.update('PipelineRun', run, {
                    'state': new_state, 'finished_at': now,
                })
                facade._emit_pipeline_event_tx(
                    tx, f'training.pipeline.run_{new_state}', run.id, run.project_id,
                    {'pipeline_id': run.pipeline_id, 'completed_step_id': completed_step_id},
                )
            facade._emit_pipeline_event_tx(
                tx, 'training.pipeline.run_step_completed', run.id, run.project_id,
                {'completed_step_id': completed_step_id, 'unblocked_steps': unblocked},
            )
    except PluginConflictError as exc:
        raise Conflict('流水线推进发生并发冲突，请重试') from exc
    return {
        'run_id': run.id, 'unblocked_steps': unblocked, 'pipeline_state': new_state,
        **({'skipped_steps': skipped} if step_context is not None else {}),
    }


def mark_step_failed(*, run_id: str, step_id: str, error_message: str = '', expected_job_id: str | None = None) -> dict:
    """标记步骤失败：retry 预算内回到 pending 重派，否则置 failed 并传递跳过下游。

    运行或步骤已终态、或任务执行不匹配时忽略（幂等吸收延迟事件）。

    Raises:
        NotFound: 运行或步骤不存在。
        Conflict: 并发冲突。
    """
    repository = repo()
    run = repository.run(run_id)
    if run is None:
        raise NotFound('流水线运行不存在')
    if run.state in facade.TERMINAL_RUN_STATES:
        # 延迟到达的失败事件：运行已终态（如已取消），直接忽略，避免覆盖终态并发出多余事件。
        return {'run_id': run.id, 'step_id': step_id, 'action': 'ignored', 'reason': 'run_terminal'}
    now = system_now()
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            run = tx.run(run_id)
            if run.state in facade.TERMINAL_RUN_STATES:
                return {'run_id': run.id, 'step_id': step_id, 'action': 'ignored', 'reason': 'run_terminal'}
            step_run = tx.step_run(run_id, step_id)
            if step_run is None:
                raise NotFound('步骤运行不存在')
            if expected_job_id is not None and (step_run.job_id != expected_job_id or step_run.state != 'running'):
                return {'run_id': run.id, 'step_id': step_id, 'action': 'ignored', 'reason': 'job_execution_mismatch'}
            if step_run.state in facade.TERMINAL_STEP_STATES:
                return {'run_id': run.id, 'step_id': step_id, 'action': 'ignored', 'reason': 'step_terminal'}
            definition = _run_definition(tx, run)
            step = next((row for row in definition.steps if row.id == step_id), None) if definition else None
            if definition is not None and step is None:
                raise NotFound('步骤定义不存在')
            if step is not None and step.retry_limit > 0 and step_run.retry_attempt < step.retry_limit:
                step_run = tx.update('PipelineStepRun', step_run, {
                    'retry_attempt': step_run.retry_attempt + 1, 'state': 'pending',
                    'error_message': error_message,
                })
                return {
                    'run_id': run.id, 'step_id': step_id, 'action': 'retry',
                    'retry_attempt': step_run.retry_attempt,
                }
            tx.update('PipelineStepRun', step_run, {
                'state': 'failed', 'error_message': error_message, 'finished_at': now,
            })
            if definition is None:
                _fail_unfrozen_steps(tx, {row.pipeline_step_id: row for row in tx.step_runs(run.id)}, now)
            edge_values = [{
                'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id,
            } for edge in definition.edges] if definition else []
            # 传递跳过：失败步骤的全部后代都不可再执行（隔层后代若只跳
            # 直接下游会永远停在 waiting_deps，运行无法收敛）。
            skipped = []
            for downstream_id in facade._get_transitive_downstream_steps(step_id, edge_values):
                downstream = tx.step_run(run_id, downstream_id)
                if downstream is not None and downstream.state not in facade.TERMINAL_STEP_STATES:
                    tx.update('PipelineStepRun', downstream, {
                        'state': 'skipped', 'finished_at': now,
                    })
                    skipped.append(downstream_id)
            refreshed = tx.step_runs(run_id)
            if all(row.state in facade.TERMINAL_STEP_STATES for row in refreshed):
                run = tx.update('PipelineRun', run, {
                    'state': 'failed', 'finished_at': now,
                })
            facade._emit_pipeline_event_tx(
                tx, 'training.pipeline.run_failed', run.id, run.project_id,
                {'failed_step_id': step_id, 'error_message': error_message},
            )
    except PluginConflictError as exc:
        raise Conflict('步骤失败处理发生并发冲突，请重试') from exc
    facade._emit_pipeline_audit(
        'training.pipeline.run_failed', run.triggered_by_user_id,
        f'流水线步骤失败: {error_message}',
    )
    return {
        'run_id': run.id, 'step_id': step_id, 'action': 'failed',
        'skipped_downstream': skipped,
    }


def cancel_pipeline_run(
    *, run_id: str, actor_user_id: int | None = None,
    actor_is_superuser: bool = False,
) -> dict:
    """取消流水线运行：事务内收敛运行与全部步骤，提交后回收已派发任务。

    Raises:
        NotFound: 运行不存在。
        ValidationError: 运行已终态。
        Conflict: 并发冲突。
    """
    repository = repo()
    run = repository.run(run_id)
    if run is None:
        raise NotFound('流水线运行不存在')
    if run.state in facade.TERMINAL_RUN_STATES:
        raise ValidationError(f'流水线运行已终态: {run.state}')
    now = system_now()
    # 事务内收敛运行与步骤状态；已派发 job 的回收放在事务提交之后
    # （任务取消是外部副作用，不得在数据库事务内执行）。
    job_ids: list[str] = []
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            run = tx.run(run_id)
            for step_run in tx.step_runs(run_id):
                if step_run.state not in facade.TERMINAL_STEP_STATES:
                    if step_run.job_id:
                        job_ids.append(str(step_run.job_id))
                    tx.update('PipelineStepRun', step_run, {
                        'state': 'cancelled', 'finished_at': now,
                    })
            run = tx.update('PipelineRun', run, {
                'state': 'cancelled', 'finished_at': now,
            })
            # 事件与状态原子提交；被回收任务清单在响应中返回，
            # 任务级取消事件链各自记录，事件 payload 不重复携带。
            facade._emit_pipeline_event_tx(
                tx, 'training.pipeline.run_cancelled', run.id, run.project_id,
                {'pipeline_id': run.pipeline_id},
            )
    except PluginConflictError as exc:
        raise Conflict('流水线取消发生并发冲突，请重试') from exc
    cancelled_jobs = _cancel_dispatched_jobs(
        job_ids,
        actor_user_id=int(actor_user_id or run.triggered_by_user_id or 0),
        actor_is_superuser=actor_is_superuser,
    )
    facade._emit_pipeline_audit(
        'training.pipeline.run_cancelled', run.triggered_by_user_id, '流水线运行已取消',
    )
    return {'run_id': run.id, 'state': 'cancelled', 'cancelled_jobs': cancelled_jobs}


def _cancel_dispatched_jobs(
    job_ids: Sequence[str], *, actor_user_id: int, actor_is_superuser: bool = False,
) -> list[str]:
    """best-effort 回收流水线运行派发的任务。

    以运行触发者身份调用任务取消服务（提交者权限成立，幂等：
    已终态任务返回 replay 不算失败）。单个任务取消失败不影响运行
    收敛——步骤运行已置为 cancelled，延迟到达的任务终态事件会被
    ``mark_step_failed`` / ``advance_pipeline_run`` 的终态守卫吸收。
    """
    if not job_ids:
        return []
    from ..dtos import ActorContext
    from .submission import cancel_job

    actor = ActorContext(
        user_id=actor_user_id, username='system', is_superuser=actor_is_superuser,
    )
    cancelled: list[str] = []
    for job_id in job_ids:
        try:
            cancel_job(actor, job_id)
            cancelled.append(job_id)
        except Exception:
            continue
    return cancelled


def list_pipeline_runs(
    actor_user_id: int, *, pipeline_id: str | None = None,
    project_id: str | None = None, state: str | None = None, limit: int = 100,
    actor_is_superuser: bool = False,
) -> list[dict]:
    """列出流水线运行（可按流水线/状态过滤）；须为项目成员。"""
    if state and state not in facade.PIPELINE_RUN_STATES:
        raise ValidationError(f'非法状态: {state}')
    repository = repo()
    if pipeline_id and not project_id:
        pipeline = repository.pipeline(pipeline_id)
        if pipeline is None:
            raise NotFound('流水线不存在')
        project_id = pipeline.project_id
    if not project_id:
        raise ValidationError('project_id 必填')
    require_project(
        project_id,
        actor_user_id,
        actor_is_superuser=actor_is_superuser,
    )
    filters = [DataFilter('project_id', 'eq', project_id)]
    if pipeline_id:
        filters.append(DataFilter('pipeline_id', 'eq', pipeline_id))
    if state:
        filters.append(DataFilter('state', 'eq', state))
    rows = repository.list(
        'PipelineRun', tuple(filters),
        ordering=(DataSort('created_at', 'desc'), DataSort('id')),
        maximum=max(1, min(int(limit or 100), 500)),
    )
    return [{
        'run_id': row.id, 'pipeline_id': row.pipeline_id, 'project_id': row.project_id,
        'experiment_id': row.experiment_id, 'state': row.state,
        'started_at': row.started_at.isoformat() if row.started_at else None,
        'finished_at': row.finished_at.isoformat() if row.finished_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
    } for row in rows]


def delete_pipeline(
    actor_user_id: int,
    *,
    pipeline_id: str,
    actor_is_superuser: bool = False,
) -> dict:
    """删除流水线：先拒绝存在活动运行，再事务内级联删除全部关联记录。

    Raises:
        NotFound: 流水线不存在。
        ValidationError: 存在 pending/running 的运行。
        Conflict: 并发冲突。
    """
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    require_project(
        pipeline.project_id,
        actor_user_id,
        actor_is_superuser=actor_is_superuser,
    )
    active = repository.exists('PipelineRun', (
        DataFilter('pipeline_id', 'eq', pipeline.id),
        DataFilter('state', 'in', ('pending', 'running')),
    ))
    if active:
        raise ValidationError('流水线有正在运行的执行记录，无法删除')
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            pipeline = tx.pipeline(pipeline_id)
            runs = tx.list(
                'PipelineRun', (DataFilter('pipeline_id', 'eq', pipeline.id),),
            )
            for run in runs:
                for step_run in tx.step_runs(run.id):
                    tx.delete('PipelineStepRun', step_run)
                tx.delete('PipelineRun', run)
            for model, rows in (
                ('PipelineConditional', tx.conditionals(pipeline_id=pipeline.id)),
                ('PipelineStepContract', tx.list(
                    'PipelineStepContract', (DataFilter('pipeline_id', 'eq', pipeline.id),),
                )),
                ('PipelineCacheEntry', tx.list(
                    'PipelineCacheEntry', (DataFilter('pipeline_id', 'eq', pipeline.id),),
                )),
                ('PipelineEdge', tx.edges(pipeline.id)),
                ('PipelineStep', tx.steps(pipeline.id)),
            ):
                for row in rows:
                    tx.delete(model, row)
            tx.delete('Pipeline', pipeline)
    except PluginConflictError as exc:
        raise Conflict('流水线删除发生并发冲突，请重试') from exc
    facade._emit_pipeline_audit(
        'training.pipeline.deleted', actor_user_id, f'流水线已删除: {pipeline.name}',
    )
    return {'deleted': True, 'pipeline_id': pipeline.id}


def dispatch_step_job(
    actor_user_id: int, *, pipeline_run_id: str, pipeline_step_id: str,
    experiment_id: str | None = None, actor_is_superuser: bool = False,
) -> dict:
    """派发单个步骤任务：构建 JobSpec（含产物输入解析）并经提交服务入队。

    幂等键按 (run, step, retry 次数) 确定性生成；重复补派命中幂等回放。
    前置校验失败或提交异常时返回 ``{'error': ...}`` 而不抛出。

    Returns:
        成功时含 step_run_id/job_id/state；失败时含 error。
    """
    repository = repo()
    run = repository.run(pipeline_run_id)
    if run is None:
        return {'error': '流水线运行不存在'}
    definition = _run_definition(repository, run)
    if definition is None:
        return {'error': '运行定义无法恢复，请重新运行流水线'}
    step = next((row for row in definition.steps if row.id == pipeline_step_id), None)
    if step is None:
        return {'error': '步骤定义不存在'}
    step_run = repository.step_run(run.id, step.id)
    if step_run is None:
        return {'error': '步骤运行不存在'}
    if step_run.state != 'pending':
        return {'error': f'步骤状态不是 pending: {step_run.state}'}
    try:
        require_project(run.project_id, actor_user_id, actor_is_superuser=actor_is_superuser)
    except IDORError:
        return {'error': '用户不是项目成员，无法提交步骤任务'}
    from ..dtos import ActorContext
    from .submission import JobSpec, SubmissionService
    values = step.job_spec_json or {}
    try:
        inputs = _resolve_artifact_inputs(repository, run, definition, values)
        spec = JobSpec(
            project_id=run.project_id,
            experiment_id=experiment_id or str(run.experiment_id or ''),
            env_preset_version_id=values.get('env_preset_version_id', ''),
            dataset_version_ids=tuple(values.get('dataset_version_ids', [])),
            entrypoint=values.get('entrypoint', ''), args=tuple(values.get('args', [])),
            env_vars=dict(values.get('env_vars', {})),
            secret_refs=tuple(values.get('secret_refs', [])),
            working_dir=values.get('working_dir', ''),
            gpu_request=values.get('gpu_request', {'count': 1}),
            node_constraint=values.get('node_constraint', {}),
            priority=int(values.get('priority', 0)),
            timeout_seconds=int(values.get('timeout_seconds', 3600)),
            max_runtime_seconds=int(values.get('max_runtime_seconds', 3600)),
            repro_bundle_input=dict(values.get('repro_bundle_input', {})),
            # 流水线步骤任务由触发者（人）代提交；submitted_via 契约仅允许
            # human/agent，流水线血缘由 PipelineStepRun.job_id 记录。
            # 幂等键按 (run, step, retry 次数) 确定性生成：同一 pending 步骤
            # 被重复补派（reconcile/事件重放）时命中幂等回放，不产生重复任务。
            idempotency_key=f'pipeline-step:{run.id}:{step.id}:{int(step_run.retry_attempt or 0)}',
            submitted_via=SubmittedVia.HUMAN, agent_session_id=None,
            parent_job_id=None, derived_from_job_id=None, clone_source_job_id=None,
            retry_attempt=0, lineage_kind='original', auto_retry_enabled=False,
            auto_retry_max_attempts=0, auto_retry_backoff_seconds=300,
            auto_retry_failure_types=('infrastructure',), resume_checkpoint_id=None,
            code_snapshot_id=values.get('code_snapshot_id'),
            outputs=parse_artifact_outputs(values.get('outputs', [])),
            inputs=inputs,
        )
    except Exception as exc:
        Log.warning(
            f"[training-core] 流水线步骤 JobSpec 构建失败 run={run.id} step={step.id} "
            f"error={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        )
        return {'error': human_step_error('步骤任务配置构建失败，请检查流水线步骤配置', exc)}
    try:
        # 必须透传超级管理员标志：非成员系统管理员触发时，提交层靠该标志
        # 绕过项目成员校验；丢失会把成功触发变成入口步骤全部 IDOR 失败。
        result = SubmissionService.submit(
            ActorContext(user_id=actor_user_id, username='system',
                         is_superuser=actor_is_superuser), spec,
        )
    except Exception as exc:
        # 提交链错误必须留堆栈：该异常会被收敛进步骤 error_message，
        # 无堆栈日志时无法定位根因（历史故障：badly formed UUID 排障数小时）。
        Log.warning(
            f"[training-core] 流水线步骤任务提交失败 run={run.id} step={step.id} "
            f"error={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        )
        return {'error': human_step_error('任务提交失败，请检查任务配置后重试', exc)}
    try:
        step_run = repository.update('PipelineStepRun', step_run, {
            'job_id': result.job_id, 'state': 'running', 'started_at': system_now(),
        })
    except PluginConflictError:
        return {'error': '步骤已被其他调度请求修改'}
    return {'step_run_id': step_run.id, 'job_id': str(result.job_id), 'state': 'running'}


def compute_cache_key(
    step_key: str, job_spec_json: Mapping[str, Any],
    input_artifact_uris: Sequence[str] = (),
) -> str:
    """由 step_key、JobSpec 与排序后的输入产物 URI 计算规范化缓存键（MD5）。"""
    canonical = json.dumps({
        'step_key': step_key, 'job_spec': job_spec_json or {},
        'inputs': sorted(input_artifact_uris or []),
    }, sort_keys=True, separators=(',', ':'))
    return hashlib.md5(canonical.encode(), usedforsecurity=False).hexdigest()


def lookup_cache(pipeline_id: str, step_key: str, cache_key: str) -> dict | None:
    """查未过期的步骤缓存条目；不存在或已过期返回 None。"""
    rows = repo().list('PipelineCacheEntry', (
        DataFilter('pipeline_id', 'eq', pipeline_id),
        DataFilter('step_key', 'eq', step_key), DataFilter('cache_key', 'eq', cache_key),
    ), maximum=2)
    if not rows:
        return None
    entry = rows[0]
    if entry.expires_at and entry.expires_at < system_now():
        return None
    return {
        'cache_entry_id': entry.id, 'job_id': entry.job_id,
        'artifact_uri': entry.artifact_uri, 'cache_value': entry.cache_value_json,
        'created_at': entry.created_at.isoformat() if entry.created_at else None,
    }


def save_cache_entry(
    *, pipeline_id: str, project_id: str, step_key: str, cache_key: str,
    job_id: str, artifact_uri: str = '', cache_value: dict | None = None,
    expires_in_seconds: int | None = None,
) -> dict:
    """写入步骤缓存条目：同事务登记任务与缓存引用的删除围栏。"""
    expires_at = (
        system_now() + timedelta(seconds=expires_in_seconds)
        if expires_in_seconds else None
    )
    repository = repo()
    from .job_deletion import touch_job, touch_cache_references
    from ..repositories.pipelines import PipelineRepository
    with repository.data.transaction() as transaction:
        touch_job(transaction, str(job_id), str(project_id))
        touch_cache_references(transaction, str(project_id), artifact_uri, cache_value or {})
        entry = PipelineRepository(transaction).create('PipelineCacheEntry', {
            'pipeline_id': pipeline_id, 'project_id': project_id, 'step_key': step_key,
            'cache_key': cache_key, 'job_id': job_id, 'artifact_uri': artifact_uri,
            'cache_value_json': cache_value or {}, 'expires_at': expires_at,
        }, write_key=key('pipeline-cache', pipeline_id, step_key, cache_key))
    return {
        'cache_entry_id': entry.id, 'cache_key': cache_key,
        'expires_at': expires_at.isoformat() if expires_at else None,
    }


def invalidate_cache(*, pipeline_id: str, step_key: str | None = None) -> dict:
    """删除流水线（或指定步骤）的全部缓存条目；返回删除数量。"""
    filters = [DataFilter('pipeline_id', 'eq', pipeline_id)]
    if step_key:
        filters.append(DataFilter('step_key', 'eq', step_key))
    rows = repo().list('PipelineCacheEntry', tuple(filters))
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            for row in rows:
                tx.delete('PipelineCacheEntry', row)
    except PluginConflictError as exc:
        raise Conflict('流水线缓存已被其他请求修改，请重试') from exc
    return {'invalidated_count': len(rows)}


def set_step_contract(
    *, pipeline_step_id: str, pipeline_id: str, project_id: str,
    contract_type: str, name: str, schema_json: dict | None = None,
    artifact_uri_pattern: str = '', required: bool = True,
) -> dict:
    """设置步骤输入/输出契约：校验归属后 upsert，并递增流水线版本。

    Raises:
        ValidationError: 类型/名称/schema/URI 模式/required 非法。
        NotFound: 流水线或步骤不存在。
        IDORError: 步骤不属于该流水线或项目。
        Conflict: 写键冲突。
    """
    if contract_type not in ('input', 'output'):
        raise ValidationError('contract_type 只能是 input 或 output')
    if not name or not name.strip():
        raise ValidationError('name 不能为空')
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    step = repository.get('PipelineStep', pipeline_step_id)
    if step is None:
        raise NotFound('步骤不存在')
    if step.pipeline_id != pipeline.id or project_id != pipeline.project_id:
        raise IDORError('步骤不属于该流水线')
    if schema_json is not None and not isinstance(schema_json, dict):
        raise ValidationError('schema_json 必须是 JSON 对象')
    if not isinstance(artifact_uri_pattern, str) or len(artifact_uri_pattern) > 500:
        raise ValidationError('artifact_uri_pattern 格式无效')
    if not isinstance(required, bool):
        raise ValidationError('required 必须是布尔值')
    rows = repository.list('PipelineStepContract', (
        DataFilter('pipeline_step_id', 'eq', pipeline_step_id),
        DataFilter('contract_type', 'eq', contract_type),
        DataFilter('name', 'eq', name.strip()),
    ), maximum=2)
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            tx.update('Pipeline', pipeline, {'version': pipeline.version + 1})
            if rows:
                contract = tx.update('PipelineStepContract', rows[0], {
                    'schema_json': schema_json or {},
                    'artifact_uri_pattern': artifact_uri_pattern, 'required': required,
                })
            else:
                contract = tx.create('PipelineStepContract', {
                    'pipeline_step_id': pipeline_step_id, 'pipeline_id': pipeline_id,
                    'project_id': project_id, 'contract_type': contract_type,
                    'name': name.strip(), 'schema_json': schema_json or {},
                    'artifact_uri_pattern': artifact_uri_pattern, 'required': required,
                }, write_key=key('pipeline-contract', pipeline_step_id, contract_type, name.strip()))
    except PluginConflictError as exc:
        raise Conflict('步骤契约写入冲突') from exc
    return {
        'contract_id': contract.id, 'contract_type': contract.contract_type,
        'name': contract.name, 'required': contract.required,
    }


def get_step_contracts(
    pipeline_step_id: str, *, pipeline_id: str | None = None,
    contract_type: str | None = None,
) -> list[dict]:
    """列出步骤契约（可按类型过滤）；按类型/名称/ID 排序。"""
    step = repo().get('PipelineStep', pipeline_step_id)
    if step is None:
        raise NotFound('步骤不存在')
    if pipeline_id is not None and step.pipeline_id != pipeline_id:
        raise IDORError('步骤不属于该流水线')
    filters = [DataFilter('pipeline_step_id', 'eq', pipeline_step_id)]
    if contract_type:
        filters.append(DataFilter('contract_type', 'eq', contract_type))
    rows = repo().list('PipelineStepContract', tuple(filters),
                       ordering=(DataSort('contract_type'), DataSort('name'), DataSort('id')))
    return [{
        'contract_id': row.id, 'contract_type': row.contract_type, 'name': row.name,
        'schema_json': row.schema_json, 'artifact_uri_pattern': row.artifact_uri_pattern,
        'required': row.required,
    } for row in rows]


def validate_contract_output(
    step_run_id: str, output_artifacts: Sequence[Mapping[str, Any]],
) -> dict:
    """校验步骤运行的产物是否满足全部必须的输出契约。

    Returns:
        ``{'valid': bool, 'errors': [...], 'checked_count': int}``；
        运行定义无法恢复时视为无效。
    """
    repository = repo()
    step_run = repository.get('PipelineStepRun', step_run_id)
    if step_run is None:
        raise NotFound('步骤运行不存在')
    run = repository.run(step_run.pipeline_run_id)
    definition = _run_definition(repository, run) if run else None
    if definition is None:
        return {'valid': False, 'errors': ['运行定义无法恢复，请重新运行流水线'], 'checked_count': 0}
    contracts = tuple(row for row in definition.contracts
        if row.pipeline_step_id == step_run.pipeline_step_id and row.contract_type == 'output')
    names = {str(value.get('name', '')) for value in output_artifacts}
    errors = [f'缺少必须的输出: {row.name}' for row in contracts if row.required and row.name not in names]
    return {'valid': not errors, 'errors': errors, 'checked_count': len(contracts)}


def set_conditional_edge(
    *, pipeline_id: str, from_step_id: str, to_step_id: str,
    condition_expr: str = '', condition_type: str = 'expr', priority: int = 0,
) -> dict:
    """设置条件分支边：校验两端步骤与既有依赖边后 upsert 条件定义。

    Raises:
        ValidationError: 条件类型/表达式/优先级非法、自环或缺少依赖边。
        NotFound: 流水线或步骤不存在。
        IDORError: 步骤不属于该流水线。
        Conflict: 写键冲突。
    """
    if condition_type not in ('expr', 'always', 'on_success', 'on_failure'):
        raise ValidationError('condition_type 只能是 expr/always/on_success/on_failure')
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    from_step = repository.get('PipelineStep', from_step_id)
    to_step = repository.get('PipelineStep', to_step_id)
    if from_step is None or to_step is None:
        raise NotFound('条件分支步骤不存在')
    if from_step.pipeline_id != pipeline.id or to_step.pipeline_id != pipeline.id:
        raise IDORError('条件分支步骤不属于该流水线')
    if from_step.id == to_step.id:
        raise ValidationError('条件分支不能连接同一个步骤')
    if not any(
        edge.from_step_id == from_step.id and edge.to_step_id == to_step.id
        for edge in repository.edges(pipeline.id)
    ):
        raise ValidationError('条件分支必须先存在对应的依赖边')
    if not isinstance(condition_expr, str) or len(condition_expr) > 500:
        raise ValidationError('condition_expr 格式无效')
    if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0 or priority > 1_000_000:
        raise ValidationError('priority 格式无效')
    rows = repository.list('PipelineConditional', (
        DataFilter('pipeline_id', 'eq', pipeline_id),
        DataFilter('from_step_id', 'eq', from_step_id),
        DataFilter('to_step_id', 'eq', to_step_id),
    ), maximum=2)
    try:
        with data().transaction() as transaction:
            tx = repo(transaction)
            tx.update('Pipeline', pipeline, {'version': pipeline.version + 1})
            if rows:
                value = tx.update('PipelineConditional', rows[0], {
                    'condition_expr': condition_expr, 'condition_type': condition_type,
                    'priority': priority,
                })
            else:
                value = tx.create('PipelineConditional', {
                    'pipeline_id': pipeline_id, 'from_step_id': from_step_id,
                    'to_step_id': to_step_id, 'condition_expr': condition_expr,
                    'condition_type': condition_type, 'priority': priority,
                }, write_key=key('pipeline-conditional', pipeline_id, from_step_id, to_step_id))
    except PluginConflictError as exc:
        raise Conflict('条件分支写入冲突') from exc
    return {
        'conditional_id': value.id, 'condition_type': value.condition_type,
        'condition_expr': value.condition_expr, 'priority': value.priority,
    }


def get_conditionals(pipeline_id: str) -> list[dict]:
    """列出流水线的全部条件分支定义。"""
    return [{
        'conditional_id': row.id, 'from_step_id': row.from_step_id,
        'to_step_id': row.to_step_id, 'condition_expr': row.condition_expr,
        'condition_type': row.condition_type, 'priority': row.priority,
    } for row in repo().conditionals(pipeline_id=pipeline_id)]


def advance_with_conditionals(
    *, run_id: str, completed_step_id: str, completed_job_id: str | None = None,
    step_context: dict | None = None,
) -> dict:
    """带条件评估的运行推进入口：结果总是附带 skipped_steps 字段。"""
    result = advance_pipeline_run(
        run_id=run_id, completed_step_id=completed_step_id,
        completed_job_id=completed_job_id, step_context=step_context or {},
    )
    return {'skipped_steps': [], **result}


def get_pipeline_lineage(pipeline_id: str, *, run_id: str | None = None) -> dict:
    """构造流水线血缘图：节点/边/条件、运行状态与各步骤产物清单。

    提供 run_id 时使用该运行的冻结定义快照（定义损坏时退化为空图）。
    """
    repository = repo()
    pipeline = repository.pipeline(pipeline_id)
    if pipeline is None:
        raise NotFound('流水线不存在')
    steps = repository.steps(pipeline.id)
    edges = repository.edges(pipeline.id)
    conditionals = repository.conditionals(pipeline_id=pipeline.id)
    run_states = {}
    if run_id:
        run = repository.run(run_id)
        if run is None or run.pipeline_id != pipeline.id:
            raise NotFound('流水线运行不存在')
        definition = _run_definition(repository, run)
        if definition:
            steps, edges, conditionals = definition.steps, definition.edges, definition.conditionals
            pipeline_name = definition.name
        else:
            steps, edges, conditionals = (), (), ()
            pipeline_name = run.id
    else:
        pipeline_name = pipeline.name
    step_runs = repository.step_runs(run_id) if run_id else ()
    for step_run in step_runs:
        run_states[step_run.pipeline_step_id] = {
            'state': step_run.state, 'job_id': step_run.job_id,
            'retry_attempt': step_run.retry_attempt,
        }
    artifacts = []
    if run_id:
        from ..repositories.artifacts import ArtifactRepository
        artifact_repository = ArtifactRepository(data())
        for step_run in step_runs:
            if not step_run.job_id:
                continue
            for artifact in artifact_repository.artifacts_for_job(step_run.job_id):
                artifacts.append({
                    'step_id': step_run.pipeline_step_id, 'artifact_id': artifact.id,
                    'artifact_type': artifact.artifact_type,
                    'name': artifact.name or artifact.object_key.rsplit('/', 1)[-1] or artifact.artifact_type,
                    'size_bytes': artifact.size_bytes,
                    'object_key': artifact.object_key,
                })
    return {
        'pipeline_id': pipeline.id, 'project_id': pipeline.project_id,
        'pipeline_name': pipeline_name,
        'nodes': [{
            'id': step.id, 'type': 'step', 'step_key': step.step_key, 'name': step.name,
            'order_index': step.order_index, 'retry_limit': step.retry_limit,
        } for step in steps],
        'edges': [
            {'from': edge.from_step_id, 'to': edge.to_step_id, 'type': 'dependency'}
            for edge in edges
        ] + [{
            'from': value.from_step_id, 'to': value.to_step_id, 'type': 'conditional',
            'condition_type': value.condition_type, 'condition_expr': value.condition_expr,
            'priority': value.priority,
        } for value in conditionals],
        'run_states': run_states, 'artifacts': artifacts,
    }


def _recover_unfrozen_run(run_id: str) -> int:
    """定义无法恢复的活动运行：把仍在跑的任务对应步骤回置 running，其余未开始步骤置失败。

    Returns:
        被置为失败的步骤数；运行已终态或定义可恢复时返回 0。
    """
    from ..repositories.job_queries import JobQueryRepository

    with data().transaction() as transaction:
        tx = repo(transaction)
        run = tx.run(run_id)
        if run is None or run.state in facade.TERMINAL_RUN_STATES:
            return 0
        definition = _run_definition(tx, run)
        if definition is not None:
            return 0
        step_map = {step.pipeline_step_id: step for step in tx.step_runs(run.id)}
        now = system_now()
        jobs = JobQueryRepository(transaction).get_many(tuple(
            str(step.job_id) for step in step_map.values() if step.job_id))
        for step_id, step in tuple(step_map.items()):
            job = jobs.get(str(step.job_id)) if step.job_id else None
            if (job is not None and job.project_id == run.project_id and job.state not in JobState.TERMINAL
                    and step.state in ('completed', 'failed')):
                step_map[step_id] = tx.update('PipelineStepRun', step, {
                    'state': 'running', 'finished_at': None,
                })
        failed_steps = _fail_unfrozen_steps(tx, step_map, now)
        if not failed_steps:
            return 0
        changes = {'error_message': '运行定义无法恢复，请重新运行流水线'}
        if all(step.state in facade.TERMINAL_STEP_STATES for step in step_map.values()):
            changes.update(state='failed', finished_at=now)
            facade._emit_pipeline_event_tx(tx, 'training.pipeline.run_failed', run.id, run.project_id,
                {'pipeline_id': run.pipeline_id, 'reconciled': True})
        tx.update('PipelineRun', run, changes)
    return len(failed_steps)


def reconcile_stale_runs() -> dict:
    """收敛滞留的流水线运行，并补派卡住的步骤。

    1. 全部步骤已终态但运行仍非终态的运行：收敛为 failed/completed。
    2. 上游步骤全部 completed 但仍停在 pending 的步骤运行：以运行触发者
       身份补派任务。覆盖入口派发失败后的 retry 重派与进程崩溃恢复；
       补派失败标记步骤失败（retry 预算内回到 pending 由下轮重派，
       超出预算则驱动运行进入 failed 终态）。
    """
    repository = repo()
    active = repository.list(
        'PipelineRun', (DataFilter('state', 'in', ('pending', 'running')),),
        ordering=(DataSort('updated_at'), DataSort('id')), maximum=500,
    )
    reconciled = []
    recovered_runs = 0
    dispatched_steps = 0
    failed_steps = 0
    for run in active:
        try:
            failed_steps += _recover_unfrozen_run(run.id)
        except PluginConflictError:
            continue
        run = repository.run(run.id)
        if run is None:
            continue
        if run.state in facade.TERMINAL_RUN_STATES:
            recovered_runs += 1
            continue
        step_runs = repository.step_runs(run.id)
        if not step_runs:
            continue
        from ..repositories.job_queries import JobQueryRepository
        jobs = JobQueryRepository(data()).get_many(tuple(
            str(step.job_id) for step in step_runs if step.state == 'running' and step.job_id
        ))
        recovered = False
        for step in step_runs:
            job = jobs.get(str(step.job_id)) if step.job_id else None
            if step.state != 'running' or job is None or job.project_id != run.project_id or job.state not in JobState.TERMINAL:
                continue
            try:
                advance_linked_pipeline_for_job(job.id, {
                    'state': job.state, 'reason': job.failure_reason or '任务失败', 'exit_code': job.exit_code,
                })
            except (Conflict, NotFound, ValidationError, ValueError) as exc:
                Log.warning(f'[training-core] 流水线终态对账失败 error={type(exc).__name__}')
                continue
            recovered = True
        if recovered:
            run = repository.run(run.id)
            if run is None:
                continue
            if run.state in facade.TERMINAL_RUN_STATES:
                recovered_runs += 1
                continue
            step_runs = repository.step_runs(run.id)
        if all(value.state in facade.TERMINAL_STEP_STATES for value in step_runs):
            new_state = 'failed' if any(value.state == 'failed' for value in step_runs) else 'completed'
            try:
                run = repository.update('PipelineRun', run, {
                    'state': new_state, 'finished_at': system_now(),
                })
            except PluginConflictError:
                continue
            reconciled.append((run, new_state))
            continue
        definition = _run_definition(repository, run)
        edge_values = [
            {'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id}
            for edge in definition.edges
        ] if definition else []
        step_map = {row.pipeline_step_id: row for row in step_runs}
        for step_run in step_runs:
            if step_run.state != 'pending':
                continue
            upstream_ids = facade._get_upstream_steps(step_run.pipeline_step_id, edge_values)
            if upstream_ids and not all(
                step_map.get(upstream_id) is not None
                and step_map[upstream_id].state == 'completed'
                for upstream_id in upstream_ids
            ):
                continue
            dispatch_result = dispatch_step_job(
                int(run.triggered_by_user_id or 0),
                pipeline_run_id=run.id,
                pipeline_step_id=step_run.pipeline_step_id,
                actor_is_superuser=bool(run.triggered_by_is_superuser),
            )
            if 'error' in dispatch_result:
                try:
                    mark_step_failed(
                        run_id=run.id, step_id=step_run.pipeline_step_id,
                        error_message=dispatch_result['error'],
                    )
                except (NotFound, ValidationError, Conflict):
                    pass
                failed_steps += 1
            else:
                dispatched_steps += 1
    for run, state in reconciled:
        facade._emit_pipeline_event(
            f'training.pipeline.run_{state}', run.id, run.project_id,
            {'pipeline_id': run.pipeline_id, 'reconciled': True},
        )
    return {
        'reconciled_count': len(reconciled) + recovered_runs,
        'dispatched_steps': dispatched_steps,
        'failed_steps': failed_steps,
    }


def pipeline_reconcile_handler(payload: Mapping[str, object]) -> dict:
    """worker 入口：执行滞留运行对账；payload 含未知字段时拒绝。"""
    if payload and set(payload):
        raise ValidationError(f'worker payload 包含未知字段: {", ".join(sorted(payload))}')
    return reconcile_stale_runs()


def _resolve_artifact_inputs(repository, run, definition, values) -> tuple[ResolvedArtifactInput, ...]:
    """把步骤的产物输入绑定解析为 (artifact_id, path) 列表。

    来源步骤必须已完成且任务产物就绪，否则抛 ValidationError。
    """
    from ..repositories.job_queries import JobQueryRepository
    from .artifact_delivery import output_results

    bindings = parse_artifact_inputs(values.get('inputs', []))
    if not bindings:
        return ()
    step_ids = {step.step_key: step.id for step in definition.steps}
    jobs = JobQueryRepository(data())
    resolved = []
    for binding in bindings:
        source = repository.step_run(run.id, step_ids[binding.from_step_key])
        job = jobs.get(source.job_id) if source is not None and source.state == 'completed' and source.job_id else None
        if job is None or str(job.project_id) != str(run.project_id):
            raise ValidationError(f'上游步骤 {binding.from_step_key} 没有可用的任务')
        artifact_id = next((result.get('artifact_id') for result in output_results(job)
                            if result['name'] == binding.output_name and result['status'] == 'ready'), None)
        if not artifact_id:
            raise ValidationError(f'上游产物 {binding.output_name} 不可用')
        resolved.append(ResolvedArtifactInput(artifact_id, binding.path))
    return tuple(resolved)


def advance_linked_pipeline_for_job(job_id: str, payload: Mapping[str, object]) -> None:
    """任务终态事件入口：推进所属流水线运行并补派被解锁的下游步骤。

    失败/取消/抢占终态走 mark_step_failed；完成时先确认必需产物就绪，
    再按有无条件分支选择推进路径。任务不属于任何流水线时静默返回。
    """
    repository = repo()
    step_run = repository.step_run_for_job(job_id)
    if step_run is None:
        return
    run = repository.run(step_run.pipeline_run_id)
    # 下游派发以运行触发者身份提交任务（submitter 权限自然成立）；
    # 触发者身份缺失时 fail-closed，派发错误会落为清晰的步骤失败而不是静默卡死。
    dispatch_actor_user_id = int(run.triggered_by_user_id or 0) if run is not None else 0
    state = str(payload.get('state', '')).lower()
    if state in (JobState.FAILED, JobState.CANCELLED, JobState.PREEMPTED):
        mark_step_failed(
            run_id=step_run.pipeline_run_id, step_id=step_run.pipeline_step_id,
            error_message=str(payload.get('error_message', payload.get('reason', '任务失败'))),
            expected_job_id=job_id,
        )
        return
    if state != JobState.COMPLETED:
        return
    from ..repositories.job_queries import JobQueryRepository
    from .artifact_delivery import output_results

    job = JobQueryRepository(data()).get(job_id)
    if job is not None:
        results = output_results(job)
        if any(item['status'] in {'pending', 'uploading'} for item in results):
            return
        unavailable = [item['name'] for item in results if item['required'] and item['status'] != 'ready']
        if unavailable:
            mark_step_failed(
                run_id=step_run.pipeline_run_id, step_id=step_run.pipeline_step_id,
                error_message=f"必需产物未就绪：{', '.join(unavailable)}", expected_job_id=job_id,
            )
            return
    context: dict[str, object] = {'status': 'completed', 'job_id': job_id}
    for name in ('metrics', 'params', 'exit_code', 'duration_seconds'):
        if payload.get(name) is not None:
            context[name] = payload[name]
    definition = _run_definition(repository, run) if run else None
    if definition and any(row.from_step_id == step_run.pipeline_step_id for row in definition.conditionals):
        result = advance_with_conditionals(
            run_id=step_run.pipeline_run_id,
            completed_step_id=step_run.pipeline_step_id,
            completed_job_id=job_id, step_context=context,
        )
    else:
        result = advance_pipeline_run(
            run_id=step_run.pipeline_run_id,
            completed_step_id=step_run.pipeline_step_id, completed_job_id=job_id,
        )
    # 触发者超管标志随运行记录持久化（triggered_by_is_superuser）：worker
    # 上下文没有 HTTP actor，非成员管理员触发的运行在此依赖该标志补派下游。
    dispatch_actor_is_superuser = bool(run.triggered_by_is_superuser) if run is not None else False
    for unblocked in result.get('unblocked_steps', []):
        dispatch_result = dispatch_step_job(
            dispatch_actor_user_id,
            pipeline_run_id=step_run.pipeline_run_id, pipeline_step_id=unblocked,
            actor_is_superuser=dispatch_actor_is_superuser,
        )
        if 'error' in dispatch_result:
            mark_step_failed(
                run_id=step_run.pipeline_run_id, step_id=unblocked,
                error_message=f'下游步骤派发失败: {dispatch_result["error"]}',
            )


__all__ = (
    'advance_linked_pipeline_for_job', 'advance_pipeline_run', 'advance_with_conditionals',
    'cancel_pipeline_run', 'compute_cache_key', 'create_pipeline', 'delete_pipeline',
    'dispatch_step_job', 'get_conditionals', 'get_pipeline', 'get_pipeline_lineage',
    'get_pipeline_run', 'get_step_contracts', 'invalidate_cache', 'list_pipeline_runs',
    'list_pipelines', 'lookup_cache', 'mark_step_failed', 'pipeline_reconcile_handler',
    'reconcile_stale_runs', 'save_cache_entry', 'set_conditional_edge', 'set_step_contract',
    'trigger_pipeline_run', 'update_pipeline', 'validate_contract_output',
)
