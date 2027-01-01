"""Core 项目到 Scheduler 资源池契约的类型化桥接。"""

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
    """项目可绑定的 Scheduler 资源池最小摘要。"""

    slug: str
    name: str
    enabled: bool
    accelerator_backend: str
    vendor: str
    cpu_architecture: str = ""
    has_gpu_members: bool = False


def _actor_payload(actor: ActorContext) -> dict[str, object]:
    """构造注入项目分配权限的 Scheduler 调用载荷。"""
    return {
        'user_id': int(actor.user_id),
        'username': str(actor.username or ''),
        'is_superuser': bool(actor.is_superuser),
        # This permission is injected only by this trusted Core bridge after
        # the project service has checked project.admin. It is not user input.
        'permissions': (_ASSIGNMENT_PERMISSION,),
    }


def _option_mapping(value: object) -> Mapping[str, object]:
    """把候选项归一为字段集合精确匹配的映射。"""
    if is_dataclass(value) and not isinstance(value, type):
        data = asdict(value)
    elif isinstance(value, Mapping):
        data = dict(value)
    else:
        raise ValidationError('Scheduler 资源池候选返回类型无效')
    if set(data) - {'cpu_architecture', 'has_gpu_members'} != _OPTION_FIELDS:
        raise ValidationError('Scheduler 资源池候选字段无效')
    return data


def _parse_options(value: object) -> tuple[ResourcePoolAssignmentOption, ...]:
    """校验候选列表并返回按名称排序的类型化选项元组。"""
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
            type(data.get('cpu_architecture', '')) is not str or type(data.get('has_gpu_members', False)) is not bool
            or type(slug) is not str or not slug or len(slug) > 64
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
            cpu_architecture=data.get('cpu_architecture', ''),
            has_gpu_members=data.get('has_gpu_members', bool(backend or vendor)),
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


_GPU_READ_PERMISSION = 'training.scheduler.capacity.read'
_DEVICE_FIELDS = frozenset({'vendor', 'model', 'memory_gb'})


@dataclass(frozen=True, slots=True)
class GpuDeviceSpecOption:
    """调用者可见 GPU 设备的（厂商, 型号, 单卡显存）最小摘要。

    用于 HPO 模板缺省 vendor 时按设备摘要补全，不暴露节点、设备 UUID 或容量明细。
    """

    vendor: str
    model: str
    memory_gb: float


def list_gpu_device_specs(
    actor: ActorContext,
    *,
    project_pool_slug: str = '',
    project_pool_slugs: tuple[str, ...] | None = None,
) -> tuple[GpuDeviceSpecOption, ...]:
    """读取 GPU 设备的去重 (vendor, model) 规格摘要。

    仅 HPO trial 派发路径进入。数据源与派发载荷对齐（job_query 注入
    ``default_resource_pool_slug`` 的同一口径）：项目默认资源池 slug 非空时
    收窄到池内节点，为空时取全部在线设备。数据源走调度器服务身份容量读
    （不查询最终用户可见性端口），worker tick 等无最终用户身份的上下文
    可调用；权限边界为 ``training.scheduler.capacity.read``。
    """
    payload = {
        'user_id': int(actor.user_id),
        'username': str(actor.username or ''),
        'is_superuser': bool(actor.is_superuser),
        'permissions': (_GPU_READ_PERMISSION,),
    }
    try:
        from ..scheduler.services.plugin_apis_v3 import api_project_pool_gpu_specs
        raw = api_project_pool_gpu_specs(payload, pool_slug=project_pool_slug or '', **({'pool_slugs': project_pool_slugs} if project_pool_slugs is not None else {}))
    except (PermissionError, RuntimeError, ValueError) as exc:
        raise UpstreamUnavailable('GPU 设备清单暂不可用') from exc
    options: dict[tuple[str, str], GpuDeviceSpecOption] = {}
    if not isinstance(raw, (tuple, list)):
        raise ValidationError('Scheduler GPU 库存返回类型无效')
    for device in raw:
        data = asdict(device) if is_dataclass(device) else (dict(device) if isinstance(device, Mapping) else None)
        if data is None or not set(data) >= _DEVICE_FIELDS:
            raise ValidationError('Scheduler GPU 库存设备字段无效')
        vendor = str(data['vendor']).strip()
        model = str(data['model']).strip()
        memory = data['memory_gb']
        if not vendor or type(memory) not in {int, float} or memory < 0:
            continue
        key = (vendor.casefold(), model.casefold())
        if key not in options or memory > options[key].memory_gb:
            options[key] = GpuDeviceSpecOption(vendor=vendor, model=model, memory_gb=float(memory))
    return tuple(options[key] for key in sorted(options))


__all__ = (
    'ResourcePoolAssignmentOption',
    'GpuDeviceSpecOption',
    'list_resource_pool_assignment_options',
    'list_gpu_device_specs',
)
