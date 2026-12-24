from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import AbstractSet, Iterator

from .exceptions import MissingFieldError, UnknownFieldError, ValidationError
from .artifact_filter import compile_path_filter


_MAX_ARTIFACTS = 64
_OUTPUT_NAME = re.compile(r'[\w][\w.-]{0,63}')
_OUTPUT_TYPES = frozenset({'model', 'checkpoint', 'metric', 'archive', 'other'})
_INVALID_PATH_CHAR = re.compile(r'[:\\*?\[\]\x00-\x1f\x7f\ud800-\udfff]')


@dataclass(frozen=True, slots=True)
class ArtifactOutput:
    name: str
    path: str
    type: str
    required: bool
    mode: str = "file"
    pattern: str = ""
    pattern_kind: str = "regex"

    def to_payload(self) -> dict[str, object]:
        result = {'name': self.name, 'path': self.path, 'type': self.type, 'required': self.required}
        if self.mode != "file":
            result.update(mode=self.mode, pattern=self.pattern, pattern_kind=self.pattern_kind)
        return result


@dataclass(frozen=True, slots=True)
class ArtifactInput:
    from_step_key: str
    output_name: str
    path: str

    def to_payload(self) -> dict[str, str]:
        return {'from_step_key': self.from_step_key, 'output_name': self.output_name, 'path': self.path}


@dataclass(frozen=True, slots=True)
class ResolvedArtifactInput:
    artifact_id: str
    path: str

    def to_payload(self) -> dict[str, str]:
        return {'artifact_id': self.artifact_id, 'path': self.path}


def parse_resolved_artifact_inputs(value: object) -> tuple[ResolvedArtifactInput, ...]:
    from uuid import UUID

    inputs = []
    for label, item in _entries(value, 'inputs', required={'artifact_id', 'path'}):
        artifact_id = item['artifact_id']
        try:
            if type(artifact_id) is not str or str(UUID(artifact_id)) != artifact_id:
                raise ValueError
        except ValueError as exc:
            raise ValidationError(f'{label}.artifact_id 非法') from exc
        inputs.append(ResolvedArtifactInput(artifact_id, _path(item['path'], f'{label}.path')))
    _require_distinct_paths([item.path for item in inputs], 'inputs')
    return tuple(inputs)


def _entries(
    value: object, field: str, *, required: AbstractSet[str], optional: AbstractSet[str] = frozenset(),
) -> Iterator[tuple[str, dict[str, object]]]:
    if type(value) is not list or len(value) > _MAX_ARTIFACTS:
        raise ValidationError(f'{field} 必须是数组，最多 {_MAX_ARTIFACTS} 项')
    for index, item in enumerate(value):
        label = f'{field}[{index}]'
        if type(item) is not dict:
            raise ValidationError(f'{label} 必须是 JSON 对象')
        unknown = item.keys() - required - optional
        if unknown:
            raise UnknownFieldError({f'{label}.{key}' for key in unknown})
        missing = required - item.keys()
        if missing:
            raise MissingFieldError({f'{label}.{key}' for key in missing})
        yield label, item


def _name(value: object, label: str) -> str:
    if type(value) is not str or not _OUTPUT_NAME.fullmatch(value):
        raise ValidationError(f'{label} 须为 1 至 64 个字母、数字、下划线、连字符或点，且以字母、数字或下划线开头')
    return value


def _path(value: object, label: str) -> str:
    if type(value) is not str or not 1 <= len(value) <= 500 or _INVALID_PATH_CHAR.search(value):
        raise ValidationError(f'{label} 必须是目录内的相对文件路径')
    parts = value.split('/')
    if len(value.encode('utf-8')) > 500 or any(
        part in {'', '.', '..'} or part != part.strip() or len(part.encode('utf-8')) > 255
        for part in parts
    ):
        raise ValidationError(f'{label} 必须是目录内的相对文件路径')
    return value


def _output_path(value: object, label: str) -> str:
    if type(value) is str and "*" in value:
        if value.count("*") != 1 or "*" in value.split("/")[-1]:
            raise ValidationError(f'{label} 只允许在单层输出目录中使用一个通配符')
        _path(value.replace("*", "x"), label)
        return value
    return _path(value, label)


def _require_distinct_paths(paths: list[str], field: str) -> None:
    all_paths = set(paths)
    if len(all_paths) != len(paths) or any(
        str(parent) in all_paths
        for path in paths
        for parent in PurePosixPath(path).parents
    ):
        raise ValidationError(f'{field} 的文件路径重复或相互包含')


def parse_artifact_outputs(value: object) -> tuple[ArtifactOutput, ...]:
    outputs = []
    names: set[str] = set()
    for label, item in _entries(value, 'outputs', required={'name', 'path', 'type'},
                                optional={'required', 'mode', 'pattern', 'pattern_kind'}):
        name = _name(item['name'], f'{label}.name')
        if name in names:
            raise ValidationError(f'{label}.name 重复')
        names.add(name)
        kind = item['type']
        if type(kind) is not str or kind not in _OUTPUT_TYPES:
            raise ValidationError(f'{label}.type 必须是 {", ".join(sorted(_OUTPUT_TYPES))} 之一')
        required = item.get('required', True)
        if type(required) is not bool:
            raise ValidationError(f'{label}.required 必须是布尔值')
        mode, pattern = item.get("mode", "file"), item.get("pattern", "")
        if type(mode) is not str or mode not in {"file", "directory", "files"}:
            raise ValidationError(f"{label}.mode 必须是 file、files 或 directory")
        pattern_kind = item.get("pattern_kind", "glob" if mode == "files" else "regex")
        if mode != "file":
            if mode == "directory" and kind != "archive":
                raise ValidationError(f"{label}.type 目录产物必须为 archive")
            path = "." if item["path"] == "." else _path(item["path"], f"{label}.path")
            try:
                if type(pattern) is not str or (mode == "files" and not pattern):
                    raise ValueError("multiple file matches require a filter")
                if pattern_kind not in ("glob", "regex") or (mode == "directory" and pattern_kind != "regex"):
                    raise ValueError("invalid pattern kind")
                if pattern:
                    compile_path_filter(pattern_kind, pattern)
            except ValueError as exc:
                raise ValidationError(f"{label}.pattern 匹配规则无效或超出安全限制") from exc
        else:
            if type(pattern) is not str or pattern or "pattern_kind" in item:
                raise ValidationError(f"{label}.pattern 只适用于目录或多文件产物")
            path = _output_path(item["path"], f"{label}.path")
        outputs.append(ArtifactOutput(name, path, kind, required, mode, pattern, pattern_kind))
    _require_distinct_paths([output.path for output in outputs if output.mode == "file"], "outputs")
    expanded_rules = [(o.mode, o.path, o.pattern, o.pattern_kind) for o in outputs if o.mode != "file"]
    if len(set(expanded_rules)) != len(expanded_rules):
        raise ValidationError("outputs 的匹配规则重复")
    return tuple(outputs)


def parse_artifact_inputs(value: object) -> tuple[ArtifactInput, ...]:
    inputs = []
    for label, item in _entries(value, 'inputs', required={'from_step_key', 'output_name', 'path'}):
        source = item['from_step_key']
        if type(source) is not str or not source or source != source.strip() or len(source) > 100:
            raise ValidationError(f'{label}.from_step_key 必须是有效的步骤标识')
        inputs.append(ArtifactInput(
            source, _name(item['output_name'], f'{label}.output_name'), _path(item['path'], f'{label}.path'),
        ))
    _require_distinct_paths([binding.path for binding in inputs], 'inputs')
    return tuple(inputs)
