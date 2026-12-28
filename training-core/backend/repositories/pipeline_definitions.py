"""流水线运行定义的载荷校验与冻结解析（步骤、依赖、条件与约束）。"""

from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from uuid import UUID

from ..exceptions import ValidationError
from ..serializers import parse_pipeline_step
from .pipeline_records import ConditionalRecord, ContractRecord, EdgeRecord, StepRecord


def _object(value, fields):
    """校验字段集与给定集合完全一致的 dict，否则抛 ValidationError。"""
    if type(value) is not dict or set(value) != set(fields):
        raise ValidationError('流水线运行定义无效')
    return value


def _text(value, maximum=500):
    """校验有长度上限的文本字段。"""
    if type(value) is not str or len(value) > maximum:
        raise ValidationError('流水线运行定义文本无效')
    return value


def _integer(value, minimum=0):
    """校验 32 位有符号整数且不小于最小值。"""
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise ValidationError('流水线运行定义数值无效')
    return value


def _identity(value):
    """校验规范化 UUID 文本形式的标识符。"""
    value = _text(value, 128)
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except ValueError as exc:
        raise ValidationError('流水线运行定义标识无效') from exc
    return value


def _rows(value):
    """校验至多 500 项的列表。"""
    if type(value) is not list or len(value) > 500:
        raise ValidationError('流水线运行定义列表无效')
    return value


@dataclass(frozen=True, slots=True)
class PipelineDefinition:
    """流水线运行定义：步骤、依赖边、条件分支与输入输出约束。"""

    pipeline_id: str
    project_id: str
    name: str
    version: int
    steps: tuple[StepRecord, ...]
    edges: tuple[EdgeRecord, ...]
    conditionals: tuple[ConditionalRecord, ...]
    contracts: tuple[ContractRecord, ...]

    def to_payload(self) -> dict:
        """序列化为 format_version=1 的载荷 dict。"""
        return {
            'format_version': 1, 'pipeline_id': self.pipeline_id, 'project_id': self.project_id,
            'name': self.name, 'version': self.version,
            'steps': [{'id': step.id, 'name': step.name, 'step_key': step.step_key,
                'description': step.description, 'job_spec_json': deepcopy(step.job_spec_json),
                'retry_limit': step.retry_limit, 'order_index': step.order_index} for step in self.steps],
            'edges': [{'id': edge.id, 'from_step_id': edge.from_step_id, 'to_step_id': edge.to_step_id}
                for edge in self.edges],
            'conditionals': [{'id': row.id, 'from_step_id': row.from_step_id, 'to_step_id': row.to_step_id,
                'condition_expr': row.condition_expr, 'condition_type': row.condition_type,
                'priority': row.priority} for row in self.conditionals],
            'contracts': [{'id': row.id, 'pipeline_step_id': row.pipeline_step_id,
                'contract_type': row.contract_type, 'name': row.name, 'schema_json': deepcopy(row.schema_json),
                'artifact_uri_pattern': row.artifact_uri_pattern, 'required': row.required}
                for row in self.contracts],
        }

    @classmethod
    def from_payload(cls, value: object, *, pipeline_id: str, project_id: str) -> PipelineDefinition:
        """从载荷解析并全面校验流水线定义。

        校验步骤唯一性与 job_spec、依赖无环无自引用、条件引用有效、
        约束类型与 schema 合法。

        Args:
            value: 待解析的载荷 dict。
            pipeline_id: 期望的流水线 ID。
            project_id: 期望的项目 ID。

        Returns:
            解析成功的冻结定义。

        Raises:
            ValidationError: 任一字段或结构校验失败。
        """
        value = _object(value, ('format_version', 'pipeline_id', 'project_id', 'name', 'version',
            'steps', 'edges', 'conditionals', 'contracts'))
        if (type(value['format_version']) is not int or value['format_version'] != 1
                or value['pipeline_id'] != pipeline_id or value['project_id'] != project_id):
            raise ValidationError('流水线运行定义归属或版本无效')
        steps, edges, conditions, contracts = [], [], [], []
        for item in _rows(value['steps']):
            row = _object(item, ('id', 'name', 'step_key', 'description', 'job_spec_json', 'retry_limit', 'order_index'))
            if type(row['job_spec_json']) is not dict:
                raise ValidationError('流水线运行步骤配置无效')
            parse_pipeline_step({key: item for key, item in row.items() if key != 'id'})
            steps.append(StepRecord(_identity(row['id']), pipeline_id, _text(row['name']),
                _text(row['step_key']), _text(row['description'], 10000), deepcopy(row['job_spec_json']),
                _integer(row['retry_limit']), _integer(row['order_index']), None, 0))
        step_ids = {step.id for step in steps}
        if not steps or len(step_ids) != len(steps) or len({step.step_key for step in steps}) != len(steps):
            raise ValidationError('流水线运行步骤定义重复或为空')
        for item in _rows(value['edges']):
            row = _object(item, ('id', 'from_step_id', 'to_step_id'))
            _identity(row['from_step_id'])
            _identity(row['to_step_id'])
            if row['from_step_id'] not in step_ids or row['to_step_id'] not in step_ids:
                raise ValidationError('流水线运行依赖引用无效')
            edges.append(EdgeRecord(_identity(row['id']), pipeline_id,
                row['from_step_id'], row['to_step_id'], None, 0))
        pairs = {(edge.from_step_id, edge.to_step_id) for edge in edges}
        if len(pairs) != len(edges) or any(source == target for source, target in pairs):
            raise ValidationError('流水线运行依赖重复或自引用')
        incoming = {step_id: 0 for step_id in step_ids}
        downstream = {step_id: [] for step_id in step_ids}
        for source, target in pairs:
            incoming[target] += 1
            downstream[source].append(target)
        ready = [step_id for step_id in step_ids if not incoming[step_id]]
        visited = 0
        while ready:
            visited += 1
            for target in downstream[ready.pop()]:
                incoming[target] -= 1
                if not incoming[target]:
                    ready.append(target)
        if visited != len(step_ids):
            raise ValidationError('流水线运行依赖存在循环')
        for item in _rows(value['conditionals']):
            row = _object(item, ('id', 'from_step_id', 'to_step_id', 'condition_expr', 'condition_type', 'priority'))
            _identity(row['from_step_id'])
            _identity(row['to_step_id'])
            if ((row['from_step_id'], row['to_step_id']) not in pairs
                    or row['condition_type'] not in ('always', 'on_success', 'on_failure', 'expr')):
                raise ValidationError('流水线运行条件引用无效')
            conditions.append(ConditionalRecord(_identity(row['id']), pipeline_id,
                row['from_step_id'], row['to_step_id'], _text(row['condition_expr']),
                row['condition_type'], _integer(row['priority']), None, 0))
        if len({(row.from_step_id, row.to_step_id) for row in conditions}) != len(conditions):
            raise ValidationError('流水线运行条件重复')
        for item in _rows(value['contracts']):
            row = _object(item, ('id', 'pipeline_step_id', 'contract_type', 'name',
                'schema_json', 'artifact_uri_pattern', 'required'))
            _identity(row['pipeline_step_id'])
            if (row['pipeline_step_id'] not in step_ids or row['contract_type'] not in ('input', 'output')
                    or type(row['schema_json']) is not dict or type(row['required']) is not bool):
                raise ValidationError('流水线运行约束无效')
            contracts.append(ContractRecord(_identity(row['id']), row['pipeline_step_id'], pipeline_id,
                project_id, row['contract_type'], _text(row['name']), deepcopy(row['schema_json']),
                _text(row['artifact_uri_pattern']), row['required'], None, 0))
        return cls(pipeline_id, project_id, _text(value['name']), _integer(value['version'], 1),
            tuple(steps), tuple(edges), tuple(conditions), tuple(contracts))
