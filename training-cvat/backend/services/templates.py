"""training-cvat 导入模板与数据集目录校验。

声明 CVAT 导入模板规格（YOLO/COCO/Raw CVAT），提供模板解析、
导入文件树的路径安全校验与按模板的目录结构校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable

from ..dtos import CvatExportFormat
from ..exceptions import CvatValidationError


_IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.bmp', '.tif', '.tiff', '.webp'})


@dataclass(frozen=True)
class TemplateSpec:
    """导入模板规格：ID、显示名、格式前缀、入口与训练参数。"""

    id: str
    display_name: str
    format_prefix: str
    include_images: bool
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str


@dataclass(frozen=True)
class ResolvedTemplate:
    """解析后的模板：绑定 CVAT 当前可用格式名后的运行期模板。"""

    id: str
    display_name: str
    runtime_format_name: str
    include_images: bool
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str


@dataclass(frozen=True)
class ImportedTreeEntry:
    """导入文件树条目：相对路径与字节大小，构造时执行路径安全校验。"""

    path: str
    size_bytes: int

    def __post_init__(self) -> None:
        """校验路径为安全的规范相对路径，大小为非负整数。"""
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
    """模板校验结果：是否通过、错误列表、数据入口与统计摘要。"""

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
    """按 ID 解析模板并绑定 CVAT 当前可用的导出格式。

    Args:
        template_id: 模板 ID。
        formats: CVAT 可用格式列表。

    Returns:
        绑定运行期格式名的解析模板。

    Raises:
        CvatValidationError: 模板未知或 CVAT 未提供对应格式时。
    """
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
    """推导图片对应的标签文件路径（images 目录段替换为 labels、后缀换 .txt）。"""
    path = PurePosixPath(image_path)
    parts = list(path.parts)
    if 'images' in parts:
        parts[parts.index('images')] = 'labels'
    return str(PurePosixPath(*parts).with_suffix('.txt'))


def _validate_yolo(paths: set[str], *, allow_background: bool) -> TemplateValidation:
    """校验 YOLO 目录结构：data.yaml、图片与匹配标签。

    Args:
        paths: 导入文件树的全部相对路径。
        allow_background: 是否允许缺少标签的背景图（仅 detect 模板）。

    Returns:
        校验结果，摘要含图片/标签/背景计数。
    """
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
    """校验 COCO 目录结构：annotations/*.json 与图片数据文件。"""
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
    """按模板校验导入文件树结构（重复路径直接拒绝）。

    Args:
        template: 解析后的模板。
        entries: 导入文件树条目集合。

    Returns:
        校验结果；raw-cvat 模板要求存在 annotations.xml。

    Raises:
        CvatValidationError: 路径重复或模板校验器未注册时。
    """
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
