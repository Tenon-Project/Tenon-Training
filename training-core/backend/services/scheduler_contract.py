"""Typed bridge for the Core project-to-Scheduler resource-pool contract."""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import UpstreamUnavailable, ValidationError


_ASSIGNMENT_PERMISSION = 'training.scheduler.project_assignment'
_OPTION_FIELDS = frozenset({
    'slug', 'name', 'enabled', 'accelerator_backend', 'vendor',
})


@dataclass(frozen=True, slots=True)
class ResourcePoolAssignmentOption:
    slug: str
    name: str
    enabled: bool
    accelerator_backend: str
    vendor: str


def _actor_payload(actor: ActorContext) -> dict[str, object]:
    return {
        'user_id': int(actor.user_id),
        'username': str(actor.username or ''),
        'is_superuser': bool(actor.is_superuser),
        # This permission is injected only by this trusted Core bridge after
        # the project service has checked project.admin. It is not user input.
        'permissions': (_ASSIGNMENT_PERMISSION,),
    }


def _option_mapping(value: object) -> Mapping[str, object]:
    if is_dataclass(value) and not isinstance(value, type):
        data = asdict(value)
    elif isinstance(value, Mapping):
        data = dict(value)
    else:
        raise ValidationError('Scheduler 资源池候选返回类型无效')
    if set(data) != _OPTION_FIELDS:
        raise ValidationError('Scheduler 资源池候选字段无效')
    return data


def _parse_options(value: object) -> tuple[ResourcePoolAssignmentOption, ...]:
    if not isinstance(value, (tuple, list)):
        raise ValidationError('Scheduler 资源池候选列表无效')
    options: list[ResourcePoolAssignmentOption] = []
    seen: set[str] = set()
    for item in value:
        data = _option_mapping(item)
        slug = data['slug']
        name = data['name']
        enabled = data['enabled']
        backend = data['accelerator_backend']
        vendor = data['vendor']
        if (
            type(slug) is not str or not slug or len(slug) > 64
            or any(not (char.isalnum() or char in {'_', '-'}) for char in slug)
            or slug in seen
            or type(name) is not str or not name or len(name) > 128
            or type(enabled) is not bool
            or type(backend) is not str or len(backend) > 32
            or type(vendor) is not str or len(vendor) > 32
        ):
            raise ValidationError('Scheduler 资源池候选内容无效')
        seen.add(slug)
        options.append(ResourcePoolAssignmentOption(
            slug=slug,
            name=name,
            enabled=enabled,
            accelerator_backend=backend,
            vendor=vendor,
        ))
    return tuple(sorted(options, key=lambda item: (item.name.casefold(), item.slug)))


def list_resource_pool_assignment_options(
    actor: ActorContext,
) -> tuple[ResourcePoolAssignmentOption, ...]:
    """读取 Scheduler 的可绑定资源池最小摘要。

    该调用只能从项目服务进入；项目管理员和项目归属校验在调用方完成，
    Scheduler 不会因此向 Core 暴露节点、GPU UUID 或容量明细。
    调度器并入 core 后改为进程内直调，权限语义不变：注入的
    ``training.scheduler.project_assignment`` 仍只由本桥在 project.admin
    校验通过后附加，服务侧的载荷校验与权限判定照常执行。
    """
    try:
        # 调度器并入 core 后位于 backend/scheduler/（从 backend/services/ 出发是 ..scheduler）
        from ..scheduler.services.plugin_apis_v3 import api_resource_pool_assignment_options
        raw = api_resource_pool_assignment_options(
            _actor_payload(actor),
            include_disabled=False,
        )
    except (PermissionError, RuntimeError, ValueError) as exc:
        raise UpstreamUnavailable('训练调度资源池暂不可用') from exc
    return _parse_options(raw)


__all__ = (
    'ResourcePoolAssignmentOption',
    'list_resource_pool_assignment_options',
)
