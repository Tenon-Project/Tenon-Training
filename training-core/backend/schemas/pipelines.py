from collections.abc import Mapping
from dataclasses import dataclass

from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_pipeline_edge, parse_pipeline_step, parse_str


@dataclass(frozen=True)
class PipelineValidationInput:
    name: str | None
    description: str | None
    steps: tuple[dict[str, object], ...] | None
    edges: tuple[dict[str, str], ...] | None


def parse_pipeline_validation(body: Mapping[str, object]) -> PipelineValidationInput:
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
