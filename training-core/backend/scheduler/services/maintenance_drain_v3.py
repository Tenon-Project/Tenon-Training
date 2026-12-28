"""SDK V3 训练调度器的维护排水（maintenance drain）用例。"""
from __future__ import annotations

from uuid import UUID

from ..repositories import SchedulerDataRepository


_MAINTENANCE_FIELDS = frozenset({
    "window_id", "node_uuid", "reason", "task_strategy", "phase",
})
_SYSTEM_OPERATION_FIELDS = frozenset({"node_uuid", "operation"})
_RESERVATION_FIELDS = frozenset({"operation_id", "node_uuid", "operation"})


def _identity(window_id: object, node_uuid: object) -> tuple[str, str]:
    """校验并规范化维护窗口 ID 与节点 UUID。

    Args:
        window_id: 维护窗口 ID，须为可解析的 UUID 字符串。
        node_uuid: 节点 UUID，须为非空、无空白且不超过 64 字符。

    Returns:
        (小写规范化的窗口 UUID, 原始节点 UUID) 二元组。

    Raises:
        ValueError: 任一标识格式非法。
    """
    if type(window_id) is not str:
        raise ValueError("window_id must be a UUID")
    normalized_window = str(UUID(window_id)).lower()
    if (
        type(node_uuid) is not str
        or node_uuid != node_uuid.strip()
        or not node_uuid
        or len(node_uuid) > 64
        or any(character.isspace() or ord(character) < 32 for character in node_uuid)
    ):
        raise ValueError("node_uuid is required and must be at most 64 characters")
    return normalized_window, node_uuid


def _maintenance_payload(payload: object, *, phase: str) -> tuple[str, str] | None:
    """解析维护排水事件载荷，字段集合或相位不匹配时返回 None。"""
    if type(payload) is not dict or set(payload) != _MAINTENANCE_FIELDS:
        return None
    if payload["phase"] != phase:
        return None
    try:
        return _identity(payload["window_id"], payload["node_uuid"])
    except ValueError:
        return None


def _reservation_payload(payload: object) -> tuple[str, str] | None:
    """解析系统操作预留载荷（重启/关机），字段或操作类型不符时返回 None。"""
    if type(payload) is not dict or set(payload) != _RESERVATION_FIELDS:
        return None
    if payload["operation"] not in {"reboot", "shutdown"}:
        return None
    try:
        return _identity(payload["operation_id"], payload["node_uuid"])
    except ValueError:
        return None


class MaintenanceDrainV3:
    """节点维护排水用例集合：预检、申请、查询、恢复与系统操作预留。"""

    __slots__ = ("_repository",)

    def __init__(self, repository: SchedulerDataRepository) -> None:
        """绑定调度器声明式数据仓储。

        Args:
            repository: 调度器声明式数据仓储实例。

        Raises:
            TypeError: repository 不是 SchedulerDataRepository。
        """
        if not isinstance(repository, SchedulerDataRepository):
            raise TypeError("repository 必须是 SchedulerDataRepository")
        self._repository = repository

    def precheck(self, *, node_uuid: str) -> dict[str, object]:
        """预检节点上的活跃工作负载数量，判断是否已排空。

        Args:
            node_uuid: 目标节点 UUID。

        Returns:
            含 ok、related_workloads、drained、supports_drain 的结果字典。
        """
        active = self._repository.maintenance_precheck(node_uuid=node_uuid)
        return {
            "ok": True,
            "related_workloads": active,
            "drained": active == 0,
            "supports_drain": True,
        }

    def request(self, *, window_id: str, node_uuid: str) -> dict[str, object]:
        """申请维护排水租约，把节点标记为不可调度并迁移活跃工作负载。

        Args:
            window_id: 维护窗口 ID。
            node_uuid: 目标节点 UUID。

        Returns:
            含 drained、active_workloads、changed_devices 的结果字典。
        """
        result = self._repository.request_maintenance_drain(
            window_id=window_id,
            node_uuid=node_uuid,
        )
        return {
            "ok": True,
            "drained": result.drained,
            "active_workloads": result.active_workloads,
            "changed_devices": result.changed_devices,
        }

    def status(self, *, window_id: str, node_uuid: str) -> dict[str, object]:
        """查询维护排水租约的当前进度。

        Args:
            window_id: 维护窗口 ID。
            node_uuid: 目标节点 UUID。

        Returns:
            租约存在时返回进度字典；租约不存在时返回 ok=False 与错误码。
        """
        result = self._repository.maintenance_drain_status(
            window_id=window_id,
            node_uuid=node_uuid,
        )
        if result is None:
            return {"ok": False, "error": "maintenance_drain_lease_not_found"}
        return {
            "ok": True,
            "drained": result.drained,
            "active_workloads": result.active_workloads,
            "changed_devices": result.changed_devices,
        }

    def restore(self, *, window_id: str, node_uuid: str) -> dict[str, object]:
        """结束维护窗口并恢复节点可调度，返回实际恢复与跳过的设备数。

        Args:
            window_id: 维护窗口 ID。
            node_uuid: 目标节点 UUID。

        Returns:
            含 restored、skipped 的结果字典；租约不存在时返回 ok=False 与错误码。
        """
        try:
            result = self._repository.restore_maintenance_drain(
                window_id=window_id,
                node_uuid=node_uuid,
            )
        except LookupError:
            return {"ok": False, "error": "maintenance_drain_lease_not_found"}
        return {"ok": True, "restored": result.restored, "skipped": result.skipped}

    def handle_precheck(self, payload: object) -> dict[str, object]:
        """处理 precheck 相位的维护事件载荷，委派给 precheck。"""
        parsed = _maintenance_payload(payload, phase="precheck")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        _, node_uuid = parsed
        return self.precheck(node_uuid=node_uuid)

    def handle_request(self, payload: object) -> dict[str, object]:
        """处理 request 相位的维护事件载荷，委派给 request。"""
        parsed = _maintenance_payload(payload, phase="request")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.request(window_id=parsed[0], node_uuid=parsed[1])

    def handle_status(self, payload: object) -> dict[str, object]:
        """处理 status 相位的维护事件载荷，委派给 status。"""
        parsed = _maintenance_payload(payload, phase="status")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.status(window_id=parsed[0], node_uuid=parsed[1])

    def handle_exited(self, payload: object) -> dict[str, object]:
        """处理 exited 相位的维护事件载荷，委派给 restore 释放租约。"""
        parsed = _maintenance_payload(payload, phase="exited")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.restore(window_id=parsed[0], node_uuid=parsed[1])

    def handle_system_operation_precheck(self, payload: object) -> dict[str, object]:
        """处理节点重启/关机前的系统操作预检，返回活跃工作负载数。

        Args:
            payload: 系统操作载荷，须恰好含 node_uuid 与 operation 两个键。

        Returns:
            预检通过时含 ok 与 active_workloads；载荷或操作类型非法时含错误码。
        """
        if type(payload) is not dict or set(payload) != _SYSTEM_OPERATION_FIELDS:
            return {"ok": False, "error": "invalid_system_operation_payload"}
        if payload["operation"] not in {"reboot", "shutdown"}:
            return {"ok": False, "error": "invalid_system_operation"}
        try:
            _, node_uuid = _identity("00000000-0000-0000-0000-000000000001", payload["node_uuid"])
        except ValueError:
            return {"ok": False, "error": "invalid_system_operation_payload"}
        return {
            "ok": True,
            "active_workloads": self._repository.maintenance_precheck(node_uuid=node_uuid),
        }

    def handle_system_operation_reserve(self, payload: object) -> dict[str, object]:
        """为重启/关机预留排水租约，等价于按操作 ID 申请维护窗口。"""
        parsed = _reservation_payload(payload)
        if parsed is None:
            return {"ok": False, "error": "invalid_system_operation_reservation"}
        result = self.request(window_id=parsed[0], node_uuid=parsed[1])
        return {"ok": True, "active_workloads": int(result["active_workloads"])}

    def handle_system_operation_release(self, payload: object) -> dict[str, object]:
        """释放重启/关机的排水租约，操作幂等可重复调用。"""
        parsed = _reservation_payload(payload)
        if parsed is None:
            return {"ok": False, "error": "invalid_system_operation_reservation"}
        result = self.restore(window_id=parsed[0], node_uuid=parsed[1])
        return {"ok": bool(result["ok"]), "idempotent": True}


def _service() -> MaintenanceDrainV3:
    """构造绑定新仓储实例的维护排水服务。"""
    return MaintenanceDrainV3(SchedulerDataRepository())


def handle_precheck(payload: object) -> dict[str, object]:
    """模块级入口：处理维护预检事件载荷。"""
    return _service().handle_precheck(payload)


def handle_system_operation_precheck(payload: object) -> dict[str, object]:
    """模块级入口：处理系统操作预检载荷。"""
    return _service().handle_system_operation_precheck(payload)


def handle_system_operation_reserve(payload: object) -> dict[str, object]:
    """模块级入口：预留系统操作的排水租约。"""
    return _service().handle_system_operation_reserve(payload)


def handle_system_operation_release(payload: object) -> dict[str, object]:
    """模块级入口：释放系统操作的排水租约。"""
    return _service().handle_system_operation_release(payload)


def handle_drain_request(payload: object) -> dict[str, object]:
    """模块级入口：处理排水申请事件载荷。"""
    return _service().handle_request(payload)


def handle_drain_status(payload: object) -> dict[str, object]:
    """模块级入口：处理排水状态查询事件载荷。"""
    return _service().handle_status(payload)


def handle_exited(payload: object) -> dict[str, object]:
    """模块级入口：处理维护窗口退出事件载荷。"""
    return _service().handle_exited(payload)


__all__ = (
    "MaintenanceDrainV3",
    "handle_precheck",
    "handle_system_operation_precheck",
    "handle_system_operation_reserve",
    "handle_system_operation_release",
    "handle_drain_request",
    "handle_drain_status",
    "handle_exited",
)
