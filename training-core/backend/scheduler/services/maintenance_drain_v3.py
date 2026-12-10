"""SDK V3 maintenance-drain use cases for training-scheduler."""
from __future__ import annotations

from uuid import UUID

from ..repositories import SchedulerDataRepository


_MAINTENANCE_FIELDS = frozenset({
    "window_id", "node_uuid", "reason", "task_strategy", "phase",
})
_SYSTEM_OPERATION_FIELDS = frozenset({"node_uuid", "operation"})
_RESERVATION_FIELDS = frozenset({"operation_id", "node_uuid", "operation"})


def _identity(window_id: object, node_uuid: object) -> tuple[str, str]:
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
    if type(payload) is not dict or set(payload) != _MAINTENANCE_FIELDS:
        return None
    if payload["phase"] != phase:
        return None
    try:
        return _identity(payload["window_id"], payload["node_uuid"])
    except ValueError:
        return None


def _reservation_payload(payload: object) -> tuple[str, str] | None:
    if type(payload) is not dict or set(payload) != _RESERVATION_FIELDS:
        return None
    if payload["operation"] not in {"reboot", "shutdown"}:
        return None
    try:
        return _identity(payload["operation_id"], payload["node_uuid"])
    except ValueError:
        return None


class MaintenanceDrainV3:
    __slots__ = ("_repository",)

    def __init__(self, repository: SchedulerDataRepository) -> None:
        if not isinstance(repository, SchedulerDataRepository):
            raise TypeError("repository 必须是 SchedulerDataRepository")
        self._repository = repository

    def precheck(self, *, node_uuid: str) -> dict[str, object]:
        active = self._repository.maintenance_precheck(node_uuid=node_uuid)
        return {
            "ok": True,
            "related_workloads": active,
            "drained": active == 0,
            "supports_drain": True,
        }

    def request(self, *, window_id: str, node_uuid: str) -> dict[str, object]:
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
        try:
            result = self._repository.restore_maintenance_drain(
                window_id=window_id,
                node_uuid=node_uuid,
            )
        except LookupError:
            return {"ok": False, "error": "maintenance_drain_lease_not_found"}
        return {"ok": True, "restored": result.restored, "skipped": result.skipped}

    def handle_precheck(self, payload: object) -> dict[str, object]:
        parsed = _maintenance_payload(payload, phase="precheck")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        _, node_uuid = parsed
        return self.precheck(node_uuid=node_uuid)

    def handle_request(self, payload: object) -> dict[str, object]:
        parsed = _maintenance_payload(payload, phase="request")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.request(window_id=parsed[0], node_uuid=parsed[1])

    def handle_status(self, payload: object) -> dict[str, object]:
        parsed = _maintenance_payload(payload, phase="status")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.status(window_id=parsed[0], node_uuid=parsed[1])

    def handle_exited(self, payload: object) -> dict[str, object]:
        parsed = _maintenance_payload(payload, phase="exited")
        if parsed is None:
            return {"ok": False, "error": "invalid_maintenance_payload"}
        return self.restore(window_id=parsed[0], node_uuid=parsed[1])

    def handle_system_operation_precheck(self, payload: object) -> dict[str, object]:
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
        parsed = _reservation_payload(payload)
        if parsed is None:
            return {"ok": False, "error": "invalid_system_operation_reservation"}
        result = self.request(window_id=parsed[0], node_uuid=parsed[1])
        return {"ok": True, "active_workloads": int(result["active_workloads"])}

    def handle_system_operation_release(self, payload: object) -> dict[str, object]:
        parsed = _reservation_payload(payload)
        if parsed is None:
            return {"ok": False, "error": "invalid_system_operation_reservation"}
        result = self.restore(window_id=parsed[0], node_uuid=parsed[1])
        return {"ok": bool(result["ok"]), "idempotent": True}


def _service() -> MaintenanceDrainV3:
    return MaintenanceDrainV3(SchedulerDataRepository())


def handle_precheck(payload: object) -> dict[str, object]:
    return _service().handle_precheck(payload)


def handle_system_operation_precheck(payload: object) -> dict[str, object]:
    return _service().handle_system_operation_precheck(payload)


def handle_system_operation_reserve(payload: object) -> dict[str, object]:
    return _service().handle_system_operation_reserve(payload)


def handle_system_operation_release(payload: object) -> dict[str, object]:
    return _service().handle_system_operation_release(payload)


def handle_drain_request(payload: object) -> dict[str, object]:
    return _service().handle_request(payload)


def handle_drain_status(payload: object) -> dict[str, object]:
    return _service().handle_status(payload)


def handle_exited(payload: object) -> dict[str, object]:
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
