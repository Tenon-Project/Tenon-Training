"""工作区插件访问宿主运行时控制面的能力适配器。

统一负责权限校验、插件侧与工作区侧身份字段的互转，
以及把宿主操作映射为 call_capability 调用，供服务层直接注入使用。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping

from src.plugin_sdk.runtime import get_plugin

from .runtime_identity import (
    to_host_runtime_identity,
    to_workspace_runtime_identity,
)


# 访问宿主运行时所需的权限码与操作名常量，逐一显式声明以便审计。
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
    """把插件侧的工作区身份字段翻译为宿主 DTO 字段。"""
    translated = to_host_runtime_identity(value)
    if not isinstance(translated, Mapping):
        raise ValueError("runtime request must be an object")
    return dict(translated)


def _workspace_result(value: object) -> object:
    """把宿主返回结果还原为插件侧身份，与请求方向保持对称。"""
    # host 返回的是 host 侧身份（resource_id / resource-volume:// /
    # resource-recovery://），统一还原为插件侧身份，与请求方向对称。
    return to_workspace_runtime_identity(value)


class WorkspaceRuntimeHostCapabilities:
    """宿主运行时能力的调用封装：每次调用前先校验对应权限。"""

    def __init__(self, plugin) -> None:
        """绑定目标插件句柄，后续调用均经其上下文发起。"""
        self._plugin = plugin

    def _call(self, operation: str, *args: object) -> object:
        """按操作名调用宿主运行时能力。"""
        return self._plugin.ctx.call_capability(operation, *args)

    def list_pools(self, actor_context: dict[str, object]):
        """列出操作者可见的运行时池。"""
        self._plugin._require_permission(RUNTIME_READ_PERMISSION)
        return self._call(RUNTIME_POOLS_LIST_OPERATION, actor_context)

    def choose_runtime_target(self, request: dict[str, object]):
        """为工作区挑选运行时承载目标，并附带诊断信息。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return self._call(RUNTIME_PLACEMENT_CHOOSE_OPERATION, {**request, "diagnose": True})

    def resolve_runtime_placement(self, workspace_id: str):
        """解析工作区当前的运行时放置结果。"""
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(self._call(RUNTIME_PLACEMENT_RESOLVE_OPERATION, workspace_id))

    def resolve_runtime_lease(self, workspace_id: str):
        """解析工作区当前的运行时租约。"""
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_LEASE_RESOLVE_OPERATION, workspace_id)
        )

    def resolve_runtime_absence(self, workspace_id: str):
        """解析工作区的运行时缺席事实，用于判断是否确实无承载。"""
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(self._call(RUNTIME_LEASE_ABSENCE_OPERATION, workspace_id))

    def resolve_runtime_usage_lease(self, workspace_id: str, lease_id: str):
        """解析指定租约的运行时用量信息。"""
        self._plugin._require_exact_permission(RUNTIME_LEASE_READ_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_USAGE_LEASE_RESOLVE_OPERATION,
                workspace_id,
                lease_id,
            )
        )

    def cancel_runtime_start(self, request: dict[str, object]):
        """取消处于启动中的运行时。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(self._call(RUNTIME_CONTROL_CANCEL_START_OPERATION, _runtime_request(request)))

    def prepare_runtime(self, request: dict[str, object]):
        """预处理运行时，分配承载资源但尚未启动。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_PREPARE_OPERATION, _runtime_request(request))
        )

    def start_runtime(self, request: dict[str, object]):
        """启动运行时。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_START_OPERATION, _runtime_request(request))
        )

    def renew_runtime(self, request: dict[str, object]):
        """续期运行时租约，延长存活时间。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_RENEW_OPERATION, _runtime_request(request))
        )

    def stop_runtime(self, request: dict[str, object]):
        """停止运行时并释放承载资源。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_STOP_OPERATION, _runtime_request(request))
        )

    def notify_stop_imminent(self, request: dict[str, object]):
        """向工作区下发即将停止的预告，供用户保存工作。"""
        self._plugin._require_exact_permission(RUNTIME_CONTROL_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_CONTROL_STOP_NOTICE_OPERATION, _runtime_request(request))
        )

    def admit_runtime_image(self, request: dict[str, object]):
        """登记运行时镜像，纳入可信镜像准入范围。"""
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_ADMIT_OPERATION, request)

    def check_runtime_image(self, request: dict[str, object]):
        """检查运行时镜像的可用性，不做正式签发。"""
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_CHECK_OPERATION, request)

    def verify_runtime_image(self, request: dict[str, object]):
        """校验运行时镜像的完整性与来源证明。"""
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_VERIFY_OPERATION, request)

    def revoke_runtime_image(self, request: dict[str, object]):
        """撤销运行时镜像的准入资格。"""
        self._plugin._require_exact_permission(RUNTIME_IMAGE_ADMIT_PERMISSION)
        return self._call(RUNTIME_IMAGE_REVOKE_OPERATION, request)

    def verify_release(self, envelope: dict[str, object]):
        """校验运行时发布信封的签名与证明。"""
        self._plugin._require_exact_permission(RUNTIME_RELEASE_VERIFY_PERMISSION)
        return self._call(RUNTIME_RELEASE_VERIFY_OPERATION, envelope)

    def create_recovery_point(self, request: dict[str, object]):
        """为工作区卷创建恢复点。"""
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_VOLUME_CREATE_RECOVERY_OPERATION,
                _runtime_request(request),
            )
        )

    def migrate_volume(self, request: dict[str, object]):
        """迁移工作区卷到新的承载位置。"""
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_MIGRATE_OPERATION, _runtime_request(request))
        )

    def restore_recovery_point(self, request: dict[str, object]):
        """从恢复点还原工作区卷。"""
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_RESTORE_OPERATION, _runtime_request(request))
        )

    def delete_recovery_point(self, request: dict[str, object]):
        """删除指定的工作区卷恢复点。"""
        self._plugin._require_exact_permission(RUNTIME_VOLUME_MIGRATE_PERMISSION)
        return _workspace_result(
            self._call(
                RUNTIME_VOLUME_DELETE_RECOVERY_OPERATION,
                _runtime_request(request),
            )
        )

    def delete_volume(self, request: dict[str, object]):
        """删除工作区卷。"""
        self._plugin._require_exact_permission(RUNTIME_VOLUME_DELETE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_VOLUME_DELETE_OPERATION, _runtime_request(request))
        )

    def issue_ticket(self, request: dict[str, object]):
        """签发访问工作区的短期入口票据。"""
        self._plugin._require_exact_permission(RUNTIME_TICKET_ISSUE_PERMISSION)
        return _workspace_result(
            self._call(RUNTIME_TICKET_ISSUE_OPERATION, _runtime_request(request))
        )

    def register_event_handler(self, handler: Callable[[dict[str, object]], object]):
        """注册运行时事件处理器，并挂载卸载清理钩子。

        Args:
            handler: 事件处理回调，入参载荷会先还原为插件侧身份。

        Returns:
            宿主注册操作的结果。
        """
        self._plugin._require_exact_permission(RUNTIME_EVENT_CONSUME_PERMISSION)

        def handle_event(payload: dict[str, object]):
            """把宿主载荷还原为插件侧身份后交给注册的处理器。"""
            return handler(_workspace_result(payload))

        result = self._call(RUNTIME_EVENTS_REGISTER_OPERATION, handle_event)
        self._plugin.register_cleanup(self.unregister_event_handler)
        return result

    def unregister_event_handler(self):
        """注销当前插件的运行时事件处理器。"""
        self._plugin._require_exact_permission(RUNTIME_EVENT_CONSUME_PERMISSION)
        return self._call(RUNTIME_EVENTS_UNREGISTER_OPERATION)


def workspace_runtime_host(plugin=None) -> WorkspaceRuntimeHostCapabilities:
    """构造运行时能力适配器；未传入插件时默认取 training-workspace。"""
    if plugin is None:
        plugin = get_plugin("training-workspace")
    return WorkspaceRuntimeHostCapabilities(plugin)


__all__ = [
    "WorkspaceRuntimeHostCapabilities",
    "workspace_runtime_host",
]
