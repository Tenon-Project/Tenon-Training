from __future__ import annotations

from collections.abc import Callable, Mapping

from src.plugin_sdk.runtime import get_plugin

from .runtime_identity import (
    to_host_runtime_identity,
    to_workspace_runtime_identity,
)


RUNTIME_READ_PERMISSION = "runtime.read"
RUNTIME_LEASE_READ_PERMISSION = "runtime.lease.read"
RUNTIME_CONTROL_PERMISSION = "runtime.control"
RUNTIME_RELEASE_VERIFY_PERMISSION = "runtime.release.verify"
RUNTIME_IMAGE_ADMIT_PERMISSION = "runtime.image.admit"
RUNTIME_VOLUME_MIGRATE_PERMISSION = "runtime.volume.migrate"
RUNTIME_VOLUME_DELETE_PERMISSION = "runtime.volume.delete"
RUNTIME_TICKET_ISSUE_PERMISSION = "runtime.ticket.issue"
RUNTIME_EVENT_CONSUME_PERMISSION = "runtime.event.consume"

RUNTIME_POOLS_LIST_OPERATION = "runtime.pools.list"
RUNTIME_LEASE_RESOLVE_OPERATION = "runtime.lease.resolve"
RUNTIME_LEASE_ABSENCE_OPERATION = 'runtime.lease.absence'
RUNTIME_USAGE_LEASE_RESOLVE_OPERATION = "runtime.lease.resolve_usage"
RUNTIME_CONTROL_PREPARE_OPERATION = "runtime.control.prepare"
RUNTIME_CONTROL_CANCEL_START_OPERATION = 'runtime.control.cancel_start'
RUNTIME_CONTROL_START_OPERATION = "runtime.control.start"
RUNTIME_CONTROL_RENEW_OPERATION = "runtime.control.renew"
RUNTIME_CONTROL_STOP_OPERATION = "runtime.control.stop"
RUNTIME_CONTROL_STOP_NOTICE_OPERATION = "runtime.control.stop_notice"
RUNTIME_RELEASE_VERIFY_OPERATION = "runtime.release.verify"
RUNTIME_IMAGE_ADMIT_OPERATION = "runtime.image.admit"
RUNTIME_IMAGE_CHECK_OPERATION = "runtime.image.check"
RUNTIME_IMAGE_VERIFY_OPERATION = "runtime.image.verify"
RUNTIME_IMAGE_REVOKE_OPERATION = "runtime.image.revoke"
RUNTIME_PLACEMENT_RESOLVE_OPERATION = "runtime.placement.resolve"
RUNTIME_PLACEMENT_CHOOSE_OPERATION = "runtime.placement.choose"
RUNTIME_VOLUME_CREATE_RECOVERY_OPERATION = "runtime.volume.recovery.create"
RUNTIME_VOLUME_MIGRATE_OPERATION = "runtime.volume.migrate"
RUNTIME_VOLUME_RESTORE_OPERATION = "runtime.volume.recovery.restore"
RUNTIME_VOLUME_DELETE_RECOVERY_OPERATION = "runtime.volume.recovery.delete"
RUNTIME_VOLUME_DELETE_OPERATION = "runtime.volume.delete"
RUNTIME_TICKET_ISSUE_OPERATION = "runtime.ticket.issue"
RUNTIME_EVENTS_REGISTER_OPERATION = "runtime.events.register"
RUNTIME_EVENTS_UNREGISTER_OPERATION = "runtime.events.unregister"


def _runtime_request(value: Mapping[str, object]) -> dict[str, object]:
    """Translate the plugin's Workspace identity fields to Host DTO fields."""
    translated = to_host_runtime_identity(value)
    if not isinstance(translated, Mapping):
        raise ValueError("runtime request must be an object")
    return dict(translated)


def _workspace_result(value: object) -> object:
    # host 返回的是 host 侧身份（resource_id / resource-volume:// /
    # resource-recovery://），统一还原为插件侧身份，与请求方向对称。
    return to_workspace_runtime_identity(value)


class WorkspaceRuntimeHostCapabilities:
    def __init__(self, plugin) -> None:
        self._plugin = plugin

    def _call(self, operation: str, *args: object) -> object:
        return self._plugin.ctx.call_capability(operation, *args)

    def list_pools(self, actor_context: dict[str, object]):
        self._plugin._require_permission(RUNTIME_READ_PERMISSION)
        return self._call(RUNTIME_POOLS_LIST_OPERATION, actor_context)

    def choose_runtime_target(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return self._call(RUNTIME_PLACEMENT_CHOOSE_OPERATION, {**request, "diagnose": True})

    def resolve_runtime_placement(self, workspace_id: str):
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(self._call(RUNTIME_PLACEMENT_RESOLVE_OPERATION, workspace_id))

    def resolve_runtime_lease(self, workspace_id: str):
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_LEASE_RESOLVE_OPERATION, workspace_id)
        )

    def resolve_runtime_absence(self, workspace_id: str):
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(self._call(RUNTIME_LEASE_ABSENCE_OPERATION, workspace_id))

    def resolve_runtime_usage_lease(self, workspace_id: str, lease_id: str):
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_USAGE_LEASE_RESOLVE_OPERATION,
                workspace_id,
                lease_id,
            )
        )

    def cancel_runtime_start(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(self._call(RUNTIME_CONTROL_CANCEL_START_OPERATION, _runtime_request(request)))

    def prepare_runtime(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_PREPARE_OPERATION, _runtime_request(request))
        )

    def start_runtime(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_START_OPERATION, _runtime_request(request))
        )

    def renew_runtime(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_RENEW_OPERATION, _runtime_request(request))
        )

    def stop_runtime(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_STOP_OPERATION, _runtime_request(request))
        )

    def notify_stop_imminent(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_STOP_NOTICE_OPERATION, _runtime_request(request))
        )

    def admit_runtime_image(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_ADMIT_OPERATION, request)

    def check_runtime_image(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_CHECK_OPERATION, request)

    def verify_runtime_image(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_VERIFY_OPERATION, request)

    def revoke_runtime_image(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_REVOKE_OPERATION, request)

    def verify_release(self, envelope: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_RELEASE_VERIFY_PERMISSION)
        return self._call(RUNTIME_RELEASE_VERIFY_OPERATION, envelope)

    def create_recovery_point(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_VOLUME_CREATE_RECOVERY_OPERATION,
                _runtime_request(request),
            )
        )

    def migrate_volume(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_MIGRATE_OPERATION, _runtime_request(request))
        )

    def restore_recovery_point(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_RESTORE_OPERATION, _runtime_request(request))
        )

    def delete_recovery_point(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_VOLUME_DELETE_RECOVERY_OPERATION,
                _runtime_request(request),
            )
        )

    def delete_volume(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_VOLUME_DELETE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_DELETE_OPERATION, _runtime_request(request))
        )

    def issue_ticket(self, request: dict[str, object]):
        self._plugin._require_exact_permission(RUNTIME_TICKET_ISSUE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_TICKET_ISSUE_OPERATION, _runtime_request(request))
        )

    def register_event_handler(self, handler: Callable[[dict[str, object]], object]):
        self._plugin._require_exact_permission(RUNTIME_EVENT_CONSUME_PERMISSION)

        def handle_event(payload: dict[str, object]):
            return handler(_workspace_result(payload))

        result = self._call(RUNTIME_EVENTS_REGISTER_OPERATION, handle_event)
        self._plugin.register_cleanup(self.unregister_event_handler)
        return result

    def unregister_event_handler(self):
        self._plugin._require_exact_permission(RUNTIME_EVENT_CONSUME_PERMISSION)
        return self._call(RUNTIME_EVENTS_UNREGISTER_OPERATION)


def workspace_runtime_host(plugin=None) -> WorkspaceRuntimeHostCapabilities:
    if plugin is None:
        plugin = get_plugin("training-workspace")
    return WorkspaceRuntimeHostCapabilities(plugin)


__all__ = [
    "WorkspaceRuntimeHostCapabilities",
    "workspace_runtime_host",
]
