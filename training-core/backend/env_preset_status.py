"""环境预设列表的运行时状态解析。"""

from __future__ import annotations

from typing import Mapping


ENV_PRESET_STATUS_AVAILABLE = 'available'
ENV_PRESET_STATUS_BUILDING = 'building'
ENV_PRESET_STATUS_FAILED = 'failed'
ENV_PRESET_STATUS_NOT_BUILT = 'not_built'
ENV_PRESET_STATUS_ARCHIVED = 'archived'
ENV_PRESET_STATUSES = frozenset({
    ENV_PRESET_STATUS_AVAILABLE,
    ENV_PRESET_STATUS_BUILDING,
    ENV_PRESET_STATUS_FAILED,
    ENV_PRESET_STATUS_NOT_BUILT,
    ENV_PRESET_STATUS_ARCHIVED,
})
ENV_PRESET_RUNTIME_STATUSES = frozenset({
    ENV_PRESET_STATUS_AVAILABLE,
    ENV_PRESET_STATUS_BUILDING,
    ENV_PRESET_STATUS_FAILED,
    ENV_PRESET_STATUS_NOT_BUILT,
})
_LEGACY_VENV_ARCHIVE_KEYS = (
    'venv_archive_url', 'venv_package_url', 'venv_url',
    'venv_archive_presigned_url', 'venv_archive_object_key',
)
_ACTIVE_WHEELHOUSE_STATUSES = frozenset({'pending', 'building'})


def resolve_env_preset_status(
    *,
    archived: bool,
    kind: str | None,
    spec_json: Mapping[str, object] | None,
    wheelhouse_status: str | None,
) -> str:
    """按归档标记与最新版本的构建状态计算预设状态。

    以最新一条 wheel 缓存构建记录为准：只有 ready 才视为可用，pending /
    building 视为构建中，failed 视为构建失败，避免把尚未完成或已失败的
    venv 环境误标为可用。

    Args:
        archived: 预设是否已归档。
        kind: 最新版本的环境类型（docker / venv）；无版本时为 None。
        spec_json: 最新版本的规格快照。
        wheelhouse_status: 最新版本的 wheel 缓存构建状态；无构建记录时为 None。

    Returns:
        状态值，取值范围为 ENV_PRESET_STATUSES。
    """
    if archived:
        return ENV_PRESET_STATUS_ARCHIVED
    if kind is None or kind == 'docker':
        return ENV_PRESET_STATUS_AVAILABLE
    if kind != 'venv':
        return ENV_PRESET_STATUS_NOT_BUILT
    spec = spec_json if isinstance(spec_json, Mapping) else {}
    if any(str(spec.get(key) or '').strip() for key in _LEGACY_VENV_ARCHIVE_KEYS):
        return ENV_PRESET_STATUS_AVAILABLE
    has_requirements = bool(
        str(spec.get('requirements_text') or '').strip()
        or str(spec.get('requirements_object_key') or '').strip()
    )
    if not has_requirements:
        return ENV_PRESET_STATUS_NOT_BUILT
    status = str(wheelhouse_status or '').strip()
    if status == 'ready':
        return ENV_PRESET_STATUS_AVAILABLE
    if status in _ACTIVE_WHEELHOUSE_STATUSES:
        return ENV_PRESET_STATUS_BUILDING
    if status == 'failed':
        return ENV_PRESET_STATUS_FAILED
    return ENV_PRESET_STATUS_NOT_BUILT


__all__ = (
    'ENV_PRESET_RUNTIME_STATUSES',
    'ENV_PRESET_STATUSES',
    'ENV_PRESET_STATUS_ARCHIVED',
    'ENV_PRESET_STATUS_AVAILABLE',
    'ENV_PRESET_STATUS_BUILDING',
    'ENV_PRESET_STATUS_FAILED',
    'ENV_PRESET_STATUS_NOT_BUILT',
    'resolve_env_preset_status',
)
