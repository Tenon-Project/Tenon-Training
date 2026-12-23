from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable

from ..dtos import CvatExportFormat
from ..exceptions import CvatValidationError


_IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.bmp', '.tif', '.tiff', '.webp'})


@dataclass(frozen=True)
class TemplateSpec:
    id: str
    display_name: str
    format_prefix: str
    include_images: bool
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str


@dataclass(frozen=True)
class ResolvedTemplate:
    id: str
    display_name: str
    runtime_format_name: str
    include_images: bool
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str


@dataclass(frozen=True)
class ImportedTreeEntry:
    path: str
    size_bytes: int

    def __post_init__(self) -> None:
        path = str(self.path or '').replace('\\', '/')
        parsed = PurePosixPath(path)
        if (
            not path
            or path.startswith('/')
            or parsed.is_absolute()
            or '..' in parsed.parts
            or '.' in parsed.parts
            or '\x00' in path
            or str(parsed) != path
        ):
            raise CvatValidationError('导入文件路径非法')
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int) or self.size_bytes < 0:
            raise CvatValidationError('导入文件大小非法')


@dataclass(frozen=True)
class TemplateValidation:
    valid: bool
    errors: tuple[str, ...]
    data_entry_path: str
    summary: dict[str, object]


TEMPLATES = (
    TemplateSpec('ultralytics-yolo-detect', 'Ultralytics YOLO Detection', 'Ultralytics YOLO Detection', True, 'yolo', ('detect', 'train'), 'ultralytics'),
    TemplateSpec('ultralytics-yolo-segment', 'Ultralytics YOLO Segmentation', 'Ultralytics YOLO Segmentation', True, 'yolo', ('segment', 'train'), 'ultralytics'),
    TemplateSpec('ultralytics-yolo-pose', 'Ultralytics YOLO Pose', 'Ultralytics YOLO Pose', True, 'yolo', ('pose', 'train'), 'ultralytics'),
    TemplateSpec('ultralytics-yolo-obb', 'Ultralytics YOLO OBB', 'Ultralytics YOLO OBB', True, 'yolo', ('obb', 'train'), 'ultralytics'),
    TemplateSpec('coco-detection', 'COCO Detection', 'COCO', True, 'python', (), 'coco'),
    TemplateSpec('raw-cvat', 'Raw CVAT', 'CVAT for images', False, '', (), ''),
)


def resolve_template(template_id: str, formats: Iterable[CvatExportFormat]) -> ResolvedTemplate:
    spec = next((item for item in TEMPLATES if item.id == str(template_id or '').strip()), None)
    if spec is None:
        raise CvatValidationError('未知 CVAT 模板', code='training_cvat.template_not_found')
    available = next((
        item for item in formats
        if item.enabled and item.exportable and item.name.casefold().startswith(spec.format_prefix.casefold())
    ), None)
    if available is None:
        raise CvatValidationError(
            f'CVAT 当前未提供格式: {spec.format_prefix}',
            code='training_cvat.format_unavailable',
        )
    return ResolvedTemplate(
        id=spec.id,
        display_name=spec.display_name,
        runtime_format_name=available.name,
        include_images=spec.include_images,
        entrypoint=spec.entrypoint,
        args=spec.args,
        environment_requirement=spec.environment_requirement,
    )


def _expected_label_path(image_path: str) -> str:
    path = PurePosixPath(image_path)
    parts = list(path.parts)
    if 'images' in parts:
        parts[parts.index('images')] = 'labels'
    return str(PurePosixPath(*parts).with_suffix('.txt'))


def _validate_yolo(paths: set[str], *, allow_background: bool) -> TemplateValidation:
    errors: list[str] = []
    if 'data.yaml' not in paths:
        errors.append('缺少 data.yaml')
    images = sorted(path for path in paths if PurePosixPath(path).suffix.lower() in _IMAGE_EXTENSIONS)
    if not images:
        errors.append('缺少 images 数据文件')
    expected = {_expected_label_path(image) for image in images}
    missing = expected - paths
    if not allow_background:
        errors.extend(f'图片缺少匹配标签: {path}' for path in sorted(missing))
    summary = {'image_count': len(images), 'label_count': len(expected & paths)}
    if allow_background:
        summary['background_count'] = sum(_expected_label_path(image) in missing for image in images)
    return TemplateValidation(
        valid=not errors,
        errors=tuple(errors),
        data_entry_path='data.yaml' if 'data.yaml' in paths else '',
        summary=summary,
    )


def _validate_coco(paths: set[str]) -> TemplateValidation:
    annotations = sorted(
        path for path in paths
        if path.startswith('annotations/') and path.endswith('.json')
    )
    images = [path for path in paths if PurePosixPath(path).suffix.lower() in _IMAGE_EXTENSIONS]
    errors = []
    if not annotations:
        errors.append('缺少 annotations/*.json')
    if not images:
        errors.append('缺少 images 数据文件')
    return TemplateValidation(
        valid=not errors,
        errors=tuple(errors),
        data_entry_path=annotations[0] if annotations else '',
        summary={'image_count': len(images), 'annotation_files': len(annotations)},
    )


def validate_imported_tree(
    template: ResolvedTemplate,
    entries: Iterable[ImportedTreeEntry],
) -> TemplateValidation:
    normalized = tuple(entries)
    paths = {entry.path for entry in normalized}
    if len(paths) != len(normalized):
        raise CvatValidationError('导入文件树包含重复路径')
    if template.id.startswith('ultralytics-yolo-'):
        return _validate_yolo(paths, allow_background=template.id == 'ultralytics-yolo-detect')
    if template.id == 'coco-detection':
        return _validate_coco(paths)
    if template.id == 'raw-cvat':
        candidates = sorted(path for path in paths if path.endswith('.xml'))
        errors = () if candidates else ('缺少 CVAT annotations.xml',)
        return TemplateValidation(
            valid=not errors,
            errors=errors,
            data_entry_path=candidates[0] if candidates else '',
            summary={'file_count': len(paths)},
        )
    raise CvatValidationError('模板校验器未注册')


__all__ = (
    'ImportedTreeEntry',
    'ResolvedTemplate',
    'TEMPLATES',
    'TemplateSpec',
    'TemplateValidation',
    'resolve_template',
    'validate_imported_tree',
)
