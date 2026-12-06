import json
from collections.abc import Mapping
from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_bool, parse_str


def parse_schema_fields(value: object, *, max_fields: int = 500) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValidationError('fields_json 必须是数组')
    if len(value) > max_fields:
        raise ValidationError(f'字段数量不能超过 {max_fields}')
    fields: list[dict[str, object]] = []
    names: set[str] = set()
    for index, raw in enumerate(value):
        label = f'fields_json[{index}]'
        if not isinstance(raw, Mapping):
            raise ValidationError(f'{label} 必须是对象')
        unknown = set(raw) - {'name', 'type', 'nullable', 'constraints'}
        if unknown:
            raise UnknownFieldError({f'{label}.{key}' for key in unknown})
        name = parse_str(raw.get('name'), f'{label}.name', max_length=255).strip()
        if name in names:
            raise ValidationError('字段名不能重复')
        names.add(name)
        field: dict[str, object] = {
            'name': name,
            'type': parse_str(raw.get('type'), f'{label}.type', max_length=100).strip(),
            'nullable': parse_bool(raw.get('nullable', True), f'{label}.nullable'),
        }
        if 'constraints' in raw:
            constraints = raw['constraints']
            if not isinstance(constraints, dict):
                raise ValidationError(f'{label}.constraints 必须是对象')
            try:
                json.dumps(constraints, allow_nan=False)
            except (ValueError, TypeError) as exc:
                raise ValidationError(f'{label}.constraints 必须是合法JSON对象') from exc
            field['constraints'] = dict(constraints)
        fields.append(field)
    return fields
