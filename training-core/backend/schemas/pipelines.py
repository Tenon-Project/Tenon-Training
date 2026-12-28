"""流水线定义校验请求的入参解析契约。"""
from collections.abc import Mapping
from dataclasses import dataclass

from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_pipeline_edge, parse_pipeline_step, parse_str


@dataclass(frozen=True)
class PipelineValidationInput:
    """流水线校验请求的可选字段集合，None 表示请求未提供该字段。"""

    name: str | None
    description: str | None
    steps: tuple[dict[str, object], ...] | None
    edges: tuple[dict[str, str], ...] | None


def parse_pipeline_validation(body: Mapping[str, object]) -> PipelineValidationInput:
    """解析流水线校验请求体，逐项校验步骤与连线。

    Args:
        body: 流水线校验接口的 JSON 请求体，四个字段均可选。

    Returns:
        校验后的 PipelineValidationInput；未提供的 steps/edges 保持 None。

    Raises:
        UnknownFieldError: 出现 name/description/steps/edges 之外的未知字段。
        ValidationError: steps 或 edges 不是数组，或其中元素不合法。
    """
    unknown = set(body) - {'name', 'description', 'steps', 'edges'}
    if unknown:
        raise UnknownFieldError(unknown)
    name = parse_str(body['name'], 'name', max_length=200) if 'name' in body else None
    description = parse_str(body['description'], 'description', max_length=5000, allow_blank=True) if 'description' in body else None
    steps = None
    edges = None
    if 'steps' in body:
        raw_steps = body['steps']
        if not isinstance(raw_steps, list):
            raise ValidationError('steps 必须是数组')
        steps = tuple(parse_pipeline_step(value, index=index) for index, value in enumerate(raw_steps))
    if 'edges' in body:
        raw_edges = body['edges']
        if not isinstance(raw_edges, list):
            raise ValidationError('edges 必须是数组')
        edges = tuple(parse_pipeline_edge(value, index=index) for index, value in enumerate(raw_edges))
    return PipelineValidationInput(name=name, description=description, steps=steps, edges=edges)
