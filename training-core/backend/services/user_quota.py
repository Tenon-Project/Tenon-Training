"""管理员用户额度总览的真实数据聚合。

额度页只展示最终用户在一个训练项目范围内可见的资源事实：

* GPU 库存来自 training-scheduler 的只读 capacity 快照；
* GPU/训练并发使用量来自 training-core 的未归档非终态任务；
* Runtime、Workspace 并发和持久化卷用量来自 training-workspace 的受控
  ``workspace.quota.snapshot`` Plugin API；
* 额度策略保存在 training-core 的 UserResourcePool 中，策略 JSON 在这里
  严格解析，未知字段和重复维度一律拒绝。

这个模块不读其他插件的 ORM，也不把内部 UUID、Secret 或调度参数返回给
前端。上游不可用时返回 source state=unavailable，使用量保持 null，避免把
服务故障伪装成“已用 0”。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from typing import Final
from uuid import UUID

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..models import JobState
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_management import UserPoolRecord
from . import identity
from ._common import effective_gpu_count


_BYTES_PER_GIB: Final = 1024 ** 3
_MAX_GPU_POLICY_ITEMS: Final = 100
_MAX_RUNTIME_POLICY_ITEMS: Final = 100
_MAX_STORAGE_POLICY_ITEMS: Final = 20
_MAX_JOBS_TO_SCAN: Final = 5_000
_MAX_CATALOG_ITEMS: Final = 2_000


def _require_admin(actor: ActorContext) -> None:
    """校验操作者为已认证的超级管理员。

    Raises:
        IDORError: 匿名或非超管时抛出。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError("未授权访问")
    if not actor.is_superuser:
        raise IDORError("需要超级管理员权限")


def _positive_user_id(value: object, field: str = "user_id") -> int:
    """校验正整数用户 id。"""
    if type(value) is not int or value <= 0:
        raise ValidationError(f"{field} 必须是正整数")
    return value


def _canonical_uuid(value: object, field: str) -> str:
    """校验标准形式（带连字符小写）的 UUID 文本。"""
    if type(value) is not str:
        raise ValidationError(f"{field} 必须是 UUID")
    try:
        normalized = str(UUID(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValidationError(f"{field} 必须是 UUID") from exc
    if normalized != value:
        raise ValidationError(f"{field} 必须是标准 UUID")
    return value


def _nonnegative_int(value: object, field: str, *, allow_none: bool = False) -> int | None:
    """校验非负整数（可选允许 None）。"""
    if value is None and allow_none:
        return None
    if type(value) is not int or value < 0:
        raise ValidationError(f"{field} 必须是非负整数或 null")
    return value


def _bounded_text(value: object, field: str, *, maximum: int, allow_blank: bool = False) -> str:
    """校验有界长度字符串（可选允许空白）。"""
    if type(value) is not str:
        raise ValidationError(f"{field} 必须是字符串")
    normalized = value.strip()
    if not allow_blank and not normalized:
        raise ValidationError(f"{field} 不能为空")
    if len(normalized) > maximum:
        raise ValidationError(f"{field} 长度不能超过 {maximum}")
    return normalized


def normalize_gpu_quotas(value: object, field: str = "gpu_quotas") -> list[dict[str, object]]:
    """严格解析 GPU 额度策略：固定字段集合、维度去重（vendor+model+显存）。

    Raises:
        ValidationError: 类型、字段或重复维度非法时抛出。
    """
    if not isinstance(value, list):
        raise ValidationError(f"{field} 必须是数组")
    if len(value) > _MAX_GPU_POLICY_ITEMS:
        raise ValidationError(f"{field} 条目过多")
    result: list[dict[str, object]] = []
    seen: set[tuple[str, str, int]] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping) or set(item) != {"vendor", "model", "memory_gb", "limit"}:
            raise ValidationError(f"{field}[{index}] 字段无效")
        vendor = _bounded_text(item["vendor"], f"{field}[{index}].vendor", maximum=32)
        model = _bounded_text(item["model"], f"{field}[{index}].model", maximum=128)
        memory_gb = _nonnegative_int(item["memory_gb"], f"{field}[{index}].memory_gb")
        limit = _nonnegative_int(item["limit"], f"{field}[{index}].limit")
        assert memory_gb is not None and limit is not None
        key = (vendor.casefold(), model.casefold(), memory_gb)
        if key in seen:
            raise ValidationError(f"{field} 不得重复 GPU 维度")
        seen.add(key)
        result.append({"vendor": vendor, "model": model, "memory_gb": memory_gb, "limit": limit})
    return result


def normalize_runtime_instance_quotas(
    value: object, field: str = "runtime_instance_quotas"
) -> list[dict[str, object]]:
    """严格解析 Runtime 实例额度策略：按实例类型去重。"""
    if not isinstance(value, list):
        raise ValidationError(f"{field} 必须是数组")
    if len(value) > _MAX_RUNTIME_POLICY_ITEMS:
        raise ValidationError(f"{field} 条目过多")
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping) or set(item) != {"type", "limit"}:
            raise ValidationError(f"{field}[{index}] 字段无效")
        kind = _bounded_text(item["type"], f"{field}[{index}].type", maximum=120)
        limit = _nonnegative_int(item["limit"], f"{field}[{index}].limit")
        assert limit is not None
        key = kind.casefold()
        if key in seen:
            raise ValidationError(f"{field} 不得重复实例类型")
        seen.add(key)
        result.append({"type": kind, "limit": limit})
    return result


def normalize_storage_quotas(value: object, field: str = "storage_quotas") -> list[dict[str, object]]:
    """严格解析存储额度策略：按存储类型去重。"""
    if not isinstance(value, list):
        raise ValidationError(f"{field} 必须是数组")
    if len(value) > _MAX_STORAGE_POLICY_ITEMS:
        raise ValidationError(f"{field} 条目过多")
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, Mapping) or set(item) != {"type", "quota_bytes"}:
            raise ValidationError(f"{field}[{index}] 字段无效")
        kind = _bounded_text(item["type"], f"{field}[{index}].type", maximum=120)
        quota_bytes = _nonnegative_int(item["quota_bytes"], f"{field}[{index}].quota_bytes")
        assert quota_bytes is not None
        key = kind.casefold()
        if key in seen:
            raise ValidationError(f"{field} 不得重复存储类型")
        seen.add(key)
        result.append({"type": kind, "quota_bytes": quota_bytes})
    return result


def quota_policy_from_pool(pool: UserPoolRecord | None) -> dict[str, object]:
    """把用户资源池记录解析为额度策略字典；无记录时返回全空策略。"""
    if pool is None:
        return {
            "gpu_cards_limit": None,
            "runtime_instances_limit": None,
            "training_concurrency_limit": None,
            "workspace_concurrency_limit": None,
            "gpu_quotas": [],
            "runtime_instance_quotas": [],
            "storage_quotas": [],
        }
    return {
        "gpu_cards_limit": _nonnegative_int(pool.gpu_cards_limit, "gpu_cards_limit", allow_none=True),
        "runtime_instances_limit": _nonnegative_int(
            pool.runtime_instances_limit, "runtime_instances_limit", allow_none=True,
        ),
        "training_concurrency_limit": _nonnegative_int(
            pool.training_concurrency_limit, "training_concurrency_limit", allow_none=True,
        ),
        "workspace_concurrency_limit": _nonnegative_int(
            pool.workspace_concurrency_limit, "workspace_concurrency_limit", allow_none=True,
        ),
        "gpu_quotas": normalize_gpu_quotas(pool.gpu_quotas_json, "gpu_quotas_json"),
        "runtime_instance_quotas": normalize_runtime_instance_quotas(
            pool.runtime_instance_quotas_json, "runtime_instance_quotas_json",
        ),
        "storage_quotas": normalize_storage_quotas(pool.storage_quotas_json, "storage_quotas_json"),
    }


def quota_policy_for_update(
    *,
    gpu_cards_limit: object,
    runtime_instances_limit: object,
    training_concurrency_limit: object,
    workspace_concurrency_limit: object,
    gpu_quotas: object,
    runtime_instance_quotas: object,
    storage_quotas: object,
) -> dict[str, object]:
    """将 HTTP typed policy fields 转成 UserResourcePool 的存储字段。"""
    return {
        "gpu_cards_limit": _nonnegative_int(gpu_cards_limit, "gpu_cards_limit", allow_none=True),
        "runtime_instances_limit": _nonnegative_int(
            runtime_instances_limit, "runtime_instances_limit", allow_none=True,
        ),
        "training_concurrency_limit": _nonnegative_int(
            training_concurrency_limit, "training_concurrency_limit", allow_none=True,
        ),
        "workspace_concurrency_limit": _nonnegative_int(
            workspace_concurrency_limit, "workspace_concurrency_limit", allow_none=True,
        ),
        "gpu_quotas_json": normalize_gpu_quotas(gpu_quotas),
        "runtime_instance_quotas_json": normalize_runtime_instance_quotas(runtime_instance_quotas),
        "storage_quotas_json": normalize_storage_quotas(storage_quotas),
    }


def _mapping_value(value: object, key: str, default: object = None) -> object:
    """从 Mapping 或 dataclass 实例读取键值；其余类型返回默认值。"""
    if isinstance(value, Mapping):
        return value.get(key, default)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value).get(key, default)
    return default


def _source(state: str) -> dict[str, str]:
    """构造数据源状态字典（fresh/partial/unavailable）。"""
    return {"state": state}


def _project_operations():
    """延迟加载项目 facade，避免 project ↔ project_operations 的导入环。"""
    # ``project_operations`` 反向依赖 project facade 的权限与序列化辅助函数。
    # 先完成 facade 模块初始化，避免独立调用 quota service 时从
    # ``project_operations`` 入口触发半初始化模块。
    from . import project as _project_facade  # noqa: F401
    from . import project_operations

    return project_operations


def _workspace_snapshot(plugin, *, user_id: int, project_id: str) -> dict[str, object] | None:
    """调用 Workspace 提供方并拒绝畸形的跨插件数据；不可用时返回 None。"""
    try:
        raw = plugin.call_plugin_api(
            "training-workspace",
            "workspace.quota.snapshot",
            {"user_id": user_id, "project_id": project_id},
        )
    except Exception:
        return None
    if not isinstance(raw, Mapping):
        raise ValidationError("Workspace 额度快照响应无效")
    expected = {
        "runtime_instances_used", "workspace_concurrency_used", "workspace_concurrency_limit",
        "storage_used_bytes", "runtime_instance_types", "storage_types", "source_state",
    }
    if set(raw) != expected or raw.get("source_state") != "fresh":
        raise ValidationError("Workspace 额度快照响应字段无效")
    for field in (
        "runtime_instances_used", "workspace_concurrency_used", "workspace_concurrency_limit",
        "storage_used_bytes",
    ):
        _nonnegative_int(raw[field], f"workspace.{field}")
    runtime_types = raw["runtime_instance_types"]
    if not isinstance(runtime_types, list) or len(runtime_types) > _MAX_RUNTIME_POLICY_ITEMS:
        raise ValidationError("Workspace Runtime 类型快照无效")
    normalized_runtime: list[dict[str, object]] = []
    for index, item in enumerate(runtime_types):
        if not isinstance(item, Mapping) or set(item) != {"type", "used"}:
            raise ValidationError(f"workspace.runtime_instance_types[{index}] 无效")
        normalized_runtime.append({
            "type": _bounded_text(item["type"], f"workspace.runtime_instance_types[{index}].type", maximum=120),
            "used": _nonnegative_int(item["used"], f"workspace.runtime_instance_types[{index}].used"),
        })
    storage_types = raw["storage_types"]
    if not isinstance(storage_types, list) or len(storage_types) > _MAX_STORAGE_POLICY_ITEMS:
        raise ValidationError("Workspace 存储类型快照无效")
    normalized_storage: list[dict[str, object]] = []
    for index, item in enumerate(storage_types):
        if not isinstance(item, Mapping) or set(item) != {"type", "used_bytes"}:
            raise ValidationError(f"workspace.storage_types[{index}] 无效")
        normalized_storage.append({
            "type": _bounded_text(item["type"], f"workspace.storage_types[{index}].type", maximum=120),
            "used_bytes": _nonnegative_int(item["used_bytes"], f"workspace.storage_types[{index}].used_bytes"),
        })
    return {
        "runtime_instances_used": int(raw["runtime_instances_used"]),
        "workspace_concurrency_used": int(raw["workspace_concurrency_used"]),
        "workspace_concurrency_limit": int(raw["workspace_concurrency_limit"]),
        "storage_used_bytes": int(raw["storage_used_bytes"]),
        "runtime_instance_types": normalized_runtime,
        "storage_types": normalized_storage,
        "source_state": "fresh",
    }


def _scheduler_inventory(plugin, actor: ActorContext) -> tuple[list[dict[str, object]], str]:
    """从调度器只读容量快照聚合 GPU 库存（按 vendor/model/显存分组）。

    Returns:
        (分组库存行, 数据源状态) 二元组；调度器不可用时返回空列表与 unavailable。
    """
    try:
        from ..api.scheduler_facade import _call_scheduler

        raw = _call_scheduler(
            "scheduler.cluster.capacity",
            {
                "user_id": actor.user_id,
                "username": actor.username,
                "is_superuser": actor.is_superuser,
                "permissions": ("plugin.training-core.training.scheduler.capacity.read",),
            },
        )
    except Exception:
        return [], "unavailable"
    nodes = _mapping_value(raw, "by_node", ())
    if not isinstance(nodes, (list, tuple)):
        raise ValidationError("调度器容量响应无效")
    grouped: dict[tuple[str, str, float], dict[str, object]] = {}
    for node_index, node in enumerate(nodes):
        devices = _mapping_value(node, "devices", ())
        if not isinstance(devices, (list, tuple)):
            raise ValidationError(f"调度器节点 {node_index} GPU 响应无效")
        for device_index, device in enumerate(devices):
            vendor = _bounded_text(
                _mapping_value(device, "vendor", ""),
                f"scheduler.by_node[{node_index}].devices[{device_index}].vendor",
                maximum=32,
                allow_blank=True,
            )
            model = _bounded_text(
                _mapping_value(device, "model", ""),
                f"scheduler.by_node[{node_index}].devices[{device_index}].model",
                maximum=128,
                allow_blank=True,
            )
            memory_raw = _mapping_value(device, "memory_gb", 0)
            if isinstance(memory_raw, bool) or not isinstance(memory_raw, (int, float)):
                raise ValidationError("调度器 GPU 显存响应无效")
            memory_gb = round(float(memory_raw), 3)
            if memory_gb < 0:
                raise ValidationError("调度器 GPU 显存响应无效")
            busy = _mapping_value(device, "busy", False)
            if type(busy) is not bool:
                raise ValidationError("调度器 GPU 忙闲状态响应无效")
            key = (vendor.casefold(), model.casefold(), memory_gb)
            row = grouped.setdefault(
                key,
                {"vendor": vendor, "model": model, "memory_gb": memory_gb, "total": 0, "free": 0},
            )
            row["total"] = int(row["total"]) + 1
            if not busy:
                row["free"] = int(row["free"]) + 1
    rows = sorted(
        grouped.values(),
        key=lambda row: (str(row["vendor"]).casefold(), str(row["model"]).casefold(), float(row["memory_gb"])),
    )
    return rows, "fresh"


def _active_job_usage(data, *, user_id: int, project_id: str) -> tuple[int, int | None, dict[tuple[str, int], int]]:
    """统计用户在项目内未归档非终态任务的并发数与 GPU 使用量。

    Returns:
        (任务数, GPU 使用量, 按 vendor+显存分组的用量) 三元组；
        任务数超过扫描上限时 GPU 使用量与分组为 None/空。
    """
    page = JobQueryRepository(data).list(
        project_id=project_id,
        submitted_by_user_id=user_id,
        active_terminal_states=tuple(JobState.TERMINAL),
        page=1,
        page_size=500,
        scan_cap=_MAX_JOBS_TO_SCAN,
    )
    job_count = int(page.total)
    if job_count > _MAX_JOBS_TO_SCAN:
        return job_count, None, {}
    gpu_used = 0
    grouped: dict[tuple[str, int], int] = {}
    for job in page.records:
        request = job.gpu_request_json
        try:
            count = effective_gpu_count(request, job.node_constraint_json)
        except (TypeError, ValueError, KeyError):
            raise ValidationError("训练任务 GPU 请求数据无效")
        gpu_used += count
        vendor = request.get("vendor")
        memory_gb = request.get("min_memory_gb")
        if type(vendor) is str and vendor.strip() and type(memory_gb) is int and memory_gb >= 0:
            key = (vendor.strip().casefold(), memory_gb)
            grouped[key] = grouped.get(key, 0) + count
    return job_count, gpu_used, grouped


def _remaining(limit: int | None, used: int | None) -> int | None:
    """计算剩余额度；限额或使用量任一未知时返回 None。"""
    if limit is None or used is None:
        return None
    return limit - used


def _storage_limit_bytes(policy: dict[str, object], pool: UserPoolRecord | None) -> int | None:
    """解析存储限额字节数：优先分类型配额求和，回退旧的 storage_gb_limit。"""
    configured = policy["storage_quotas"]
    if isinstance(configured, list) and configured:
        return sum(int(item["quota_bytes"]) for item in configured)
    if pool is None or pool.storage_gb_limit is None:
        return None
    if pool.storage_gb_limit < 0:
        raise ValidationError("storage_gb_limit 不能为负")
    return int(pool.storage_gb_limit * _BYTES_PER_GIB)


def _merge_gpu_rows(
    inventory: list[dict[str, object]],
    policy_rows: list[dict[str, object]],
    job_groups: dict[tuple[str, int], int],
    *,
    job_usage_known: bool,
) -> list[dict[str, object]]:
    """合并调度器库存、GPU 配额与任务用量为按 vendor/model/显存分组的行。

    Args:
        inventory: 调度器只读容量快照分组行。
        policy_rows: 规范化后的 GPU 配额行。
        job_groups: 按 vendor+显存分组的在用任务 GPU 数。
        job_usage_known: 任务用量是否已知（扫描未超限才为真）。

    Returns:
        合并后的 GPU 配额行，按 vendor/model/显存排序；
        无库存覆盖的型号 free/total 为 None。
    """
    rows: dict[tuple[str, str, int], dict[str, object]] = {}
    for item in inventory:
        memory = int(round(float(item["memory_gb"])))
        key = (str(item["vendor"]).casefold(), str(item["model"]).casefold(), memory)
        rows[key] = {
            "vendor": item["vendor"], "model": item["model"], "memory_gb": item["memory_gb"],
            "free": int(item["free"]), "total": int(item["total"]),
        }
    for item in policy_rows:
        key = (str(item["vendor"]).casefold(), str(item["model"]).casefold(), int(item["memory_gb"]))
        rows.setdefault(key, {
            "vendor": item["vendor"], "model": item["model"], "memory_gb": item["memory_gb"],
            "free": None, "total": None,
        })
    output: list[dict[str, object]] = []
    for key, row in rows.items():
        vendor_key, _model_key, memory_gb = key
        matched_policy = next(
            (
                item for item in policy_rows
                if str(item["vendor"]).casefold() == vendor_key
                and int(item["memory_gb"]) == memory_gb
                and str(item["model"]).casefold() == str(row["model"]).casefold()
            ),
            None,
        )
        used = job_groups.get((vendor_key, memory_gb)) if job_usage_known else None
        limit = int(matched_policy["limit"]) if matched_policy is not None else None
        output.append({
            **row,
            "quota": limit,
            "used": used,
            "remaining": _remaining(limit, used),
        })
    return sorted(output, key=lambda item: (str(item["vendor"]).casefold(), str(item["model"]).casefold(), float(item["memory_gb"])))


def _merge_runtime_rows(
    workspace: dict[str, object] | None, policy_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    """合并 Workspace 运行时实例用量与配额策略为按类型排序的行。

    Args:
        workspace: Workspace 快照；None 表示用量不可用。
        policy_rows: 规范化后的运行时实例配额行。

    Returns:
        合并后的运行时配额行；仅出现在用量中的类型也保留一行（配额为 None）。
    """
    usage: dict[str, int] = {}
    if workspace is not None:
        for item in workspace["runtime_instance_types"]:
            usage[str(item["type"]).casefold()] = int(item["used"])
    names = {str(item["type"]).casefold(): str(item["type"]) for item in policy_rows}
    names.update({key: key for key in usage if key not in names})
    result: list[dict[str, object]] = []
    for key, name in names.items():
        limit_item = next((item for item in policy_rows if str(item["type"]).casefold() == key), None)
        limit = int(limit_item["limit"]) if limit_item is not None else None
        used = usage.get(key) if workspace is not None else None
        result.append({"type": limit_item["type"] if limit_item is not None else name, "quota": limit, "used": used, "remaining": _remaining(limit, used)})
    return sorted(result, key=lambda item: str(item["type"]).casefold())


def _merge_storage_rows(
    workspace: dict[str, object] | None, policy_rows: list[dict[str, object]],
) -> list[dict[str, object]]:
    """合并 Workspace 存储用量与配额策略为按类型排序的行。

    Args:
        workspace: Workspace 快照；None 表示用量不可用。
        policy_rows: 规范化后的存储配额行。

    Returns:
        合并后的存储配额行；仅出现在用量中的类型也保留一行（配额为 None）。
    """
    usage: dict[str, int] = {}
    if workspace is not None:
        for item in workspace["storage_types"]:
            usage[str(item["type"]).casefold()] = int(item["used_bytes"])
    names = {str(item["type"]).casefold(): str(item["type"]) for item in policy_rows}
    names.update({key: key for key in usage if key not in names})
    result: list[dict[str, object]] = []
    for key, name in names.items():
        limit_item = next((item for item in policy_rows if str(item["type"]).casefold() == key), None)
        quota = int(limit_item["quota_bytes"]) if limit_item is not None else None
        used = usage.get(key) if workspace is not None else None
        result.append({"type": limit_item["type"] if limit_item is not None else name, "quota_bytes": quota, "used_bytes": used, "remaining_bytes": _remaining(quota, used)})
    return sorted(result, key=lambda item: str(item["type"]).casefold())


def quota_catalog(actor: ActorContext) -> dict[str, object]:
    """枚举管理员可选择的「用户 × 未归档项目」组合，供额度页下拉框使用。

    Returns:
        ``{"items": [...], "truncated": bool}``；组合数达到上限时截断并标记。
    """
    _require_admin(actor)
    users = identity.active_user_summaries()
    projects = _project_operations().list_projects_for_user(actor)
    user_rows = {
        int(item["id"]): item
        for item in users
        if type(item.get("id")) is int and int(item["id"]) > 0
    }
    project_rows = [item for item in projects if not item.archived]
    items: list[dict[str, object]] = []
    for project in project_rows:
        try:
            project_id = _canonical_uuid(str(project.id), "project_id")
        except ValidationError:
            continue
        for user_id, user in user_rows.items():
            user_label = str(user.get("display_name") or user.get("username") or "").strip()
            if not user_label:
                continue
            project_label = str(project.name or project.slug or "").strip()
            if not project_label:
                continue
            items.append({
                "key": f"{user_id}:{project_id}",
                "user_id": user_id,
                "user_label": user_label,
                "project_id": project_id,
                "project_name": project_label,
                "project_slug": str(project.slug or ""),
            })
            if len(items) >= _MAX_CATALOG_ITEMS:
                return {"items": items, "truncated": True}
    return {"items": items, "truncated": False}


def quota_overview(actor: ActorContext, *, user_id: int, project_id: str) -> dict[str, object]:
    """聚合指定用户在指定项目内的额度总览（管理员视角）。

    汇总任务并发、GPU、运行时实例、Workspace 并发与持久存储五类额度的
    限额 / 已用 / 剩余，并逐类标注数据来源状态（fresh/partial/unavailable）。

    Args:
        actor: 操作者上下文；必须为系统管理员。
        user_id: 目标用户 ID。
        project_id: 目标项目 UUID。

    Returns:
        含 selected/summary/三类配额明细/sources/notes 的总览字典。

    Raises:
        ValidationError: 非管理员、参数非法或插件上下文不可用。
        NotFound: 用户不存在或已停用、项目不存在或已归档。
    """
    _require_admin(actor)
    target_user_id = _positive_user_id(user_id)
    target_project_id = _canonical_uuid(project_id, "project_id")
    active_users = identity.active_user_summaries()
    user = next(
        (item for item in active_users if item.get("id") == target_user_id),
        None,
    )
    if user is None:
        raise NotFound("用户不存在或已停用")
    project = _project_operations().repo().project(target_project_id)
    if project is None or project.archived:
        raise NotFound("项目不存在或已归档")

    from .. import _get_plugin

    core_plugin = _get_plugin()
    if core_plugin is None:
        raise ValidationError("training-core 插件上下文不可用")
    data = core_plugin.ctx.data
    pool = _project_operations().repo().user_pool(target_user_id)
    policy = quota_policy_from_pool(pool)
    job_count, gpu_used, job_groups = _active_job_usage(
        data, user_id=target_user_id, project_id=target_project_id,
    )
    inventory, scheduler_state = _scheduler_inventory(core_plugin, actor)
    workspace = _workspace_snapshot(
        core_plugin, user_id=target_user_id, project_id=target_project_id,
    )
    workspace_state = "fresh" if workspace is not None else "unavailable"
    workspace_used = None if workspace is None else int(workspace["workspace_concurrency_used"])
    runtime_used = None if workspace is None else int(workspace["runtime_instances_used"])
    storage_used = None if workspace is None else int(workspace["storage_used_bytes"])
    workspace_limit = (
        int(policy["workspace_concurrency_limit"])
        if policy["workspace_concurrency_limit"] is not None
        else (None if workspace is None else int(workspace["workspace_concurrency_limit"]))
    )
    storage_limit = _storage_limit_bytes(policy, pool)
    job_usage_known = gpu_used is not None
    gpu_rows = _merge_gpu_rows(
        inventory, policy["gpu_quotas"], job_groups,
        job_usage_known=job_usage_known,
    )
    runtime_rows = _merge_runtime_rows(workspace, policy["runtime_instance_quotas"])
    storage_rows = _merge_storage_rows(workspace, policy["storage_quotas"])
    if not storage_rows and (storage_limit is not None or storage_used is not None):
        storage_rows = [{
            "type": "workspace",
            "quota_bytes": storage_limit,
            "used_bytes": storage_used,
            "remaining_bytes": _remaining(storage_limit, storage_used),
        }]
    selected_user_label = str(user.get("display_name") or user.get("username") or "").strip()
    selected_project_name = str(project.name or project.slug or "").strip()
    return {
        "selected": {
            "user": {"id": target_user_id, "label": selected_user_label},
            "project": {"id": target_project_id, "name": selected_project_name, "slug": project.slug},
        },
        "summary": {
            "gpu_cards": {"quota": policy["gpu_cards_limit"], "used": gpu_used, "remaining": _remaining(policy["gpu_cards_limit"], gpu_used)},
            "runtime_instances": {"quota": policy["runtime_instances_limit"], "used": runtime_used, "remaining": _remaining(policy["runtime_instances_limit"], runtime_used)},
            "training_concurrency": {"quota": policy["training_concurrency_limit"], "used": job_count, "remaining": _remaining(policy["training_concurrency_limit"], job_count)},
            "workspace_concurrency": {"quota": workspace_limit, "used": workspace_used, "remaining": _remaining(workspace_limit, workspace_used)},
            "persistent_storage": {"quota_bytes": storage_limit, "used_bytes": storage_used, "remaining_bytes": _remaining(storage_limit, storage_used)},
        },
        "gpu_quotas": gpu_rows,
        "runtime_instance_quotas": runtime_rows,
        "storage_quotas": storage_rows,
        "sources": {
            "jobs": _source("fresh" if job_usage_known else "partial"),
            "scheduler": _source(scheduler_state),
            "workspace": _source(workspace_state),
        },
        "notes": {"gpu_model_is_inventory_only": True},
    }


__all__ = (
    "normalize_gpu_quotas",
    "normalize_runtime_instance_quotas",
    "normalize_storage_quotas",
    "quota_catalog",
    "quota_overview",
    "quota_policy_for_update",
)
