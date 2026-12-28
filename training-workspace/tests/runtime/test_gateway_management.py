"""网关签名管理控制面的端到端测试。

覆盖 `/_internal/runtime/*` 下的宿主管理接口：HMAC-SHA256 请求体与时间戳绑定、
卷生命周期操作按精确宿主实例路由、缺失（absence）对账、宿主实例隔离、
启动 / 停止 / 停止预告 / 续租、路由发布失败后的真实回滚结果、可观测性身份字段拒绝，
以及受信宿主存储的落库与证书撤销。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import uuid
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

from .test_agent_runtime import start_payload, stop_payload
from .test_gateway_proxy import proxy_policy


NOW = 1_752_355_200
SECRET = b"g" * 32


@asynccontextmanager
async def running_app(app: web.Application):
    """在随机端口上拉起 aiohttp 应用，并 yield 其访问基址。

    Args:
        app: 待运行的 aiohttp 应用实例。

    Yields:
        形如 http://127.0.0.1:<port> 的基址字符串。
    """
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def signed_headers(method: str, path: str, body: bytes, *, nonce: str) -> dict[str, str]:
    """按管理面签名规范构造请求头。

    Args:
        method: HTTP 方法名。
        path: 参与规范化的请求路径。
        body: 原始请求体字节。
        nonce: 一次性随机串。

    Returns:
        含时间戳、nonce 与 HMAC-SHA256 签名的请求头字典。
    """
    timestamp = str(NOW)
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"v1\n{method}\n{path}\n{timestamp}\n{nonce}\n{digest}".encode()
    return {
        "Content-Type": "application/json",
        "X-SM-Control-Timestamp": timestamp,
        "X-SM-Control-Nonce": nonce,
        "X-SM-Control-Signature": hmac.new(SECRET, canonical, hashlib.sha256).hexdigest(),
    }


def route_publish(command) -> dict[str, object]:
    """为给定启动命令构造一条待发布的网关路由记录。

    Args:
        command: 已解析的运行时启动命令，提供工作区、租约与摘要信息。

    Returns:
        路由发布载荷字典。
    """
    return {
        "schema_version": 1,
        "route_id": str(uuid.uuid4()),
        "resource_id": command.spec.workspace_id,
        "host_id": command.lease.host_id,
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174099",
        "lease_id": command.lease.lease_id,
        "fencing_epoch": command.lease.fencing_epoch,
        "placement_id": command.lease.placement_id,
        "placement_version": command.lease.placement_version,
        "route_version": 1,
        "spec_sha256": command.spec_sha256,
        "endpoint_ref": f"runtime-endpoint://{command.lease.host_id}/{command.spec.workspace_id}",
        "transport": "reverse_tunnel",
        "idempotency_key": "gateway-route-start-0001",
    }


def startup_observability() -> dict[str, object]:
    """构造 Panel 侧上报的启动可观测性载荷（阶段耗时与总耗时）。

    Returns:
        含 startup_phases、cache 与 panel_elapsed_seconds 的字典。
    """
    return {
        "startup_phases": [
            {"phase": "placement", "duration_seconds": 0.01},
            {"phase": "lease", "duration_seconds": 0.01},
        ],
        "cache": [],
        "panel_elapsed_seconds": 0.03,
    }


class Resolver:
    """记录调用事件的假上游解析器，用于驱动并断言网关管理链路。"""

    def __init__(
        self,
        *,
        database=None,
        fail_start=False,
        fail_stop=False,
        forced_with_unsaved_risk=False,
        volume_result_override=None,
    ):
        """初始化事件记录与各失败开关。

        Args:
            database: 可选的 SQLite 路径，供停止流程核对路由是否仍活跃。
            fail_start: 置真时启动调用抛错。
            fail_stop: 置真时停止调用抛错。
            forced_with_unsaved_risk: 停止返回值，模拟带未保存风险的强制停止。
            volume_result_override: 卷操作的自定义结果回调，按命令返回字典。
        """
        self.events = []
        self.database = database
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.forced_with_unsaved_risk = forced_with_unsaved_risk
        self.volume_result_override = volume_result_override
        self.fail_renew = False
        self.fail_absence = False
        self.fail_stop_notice = False
        self.stop_notice_result = True

    async def resolve(self, route):
        """数据解析器入口；管理链路不应走到这里，命中即失败。

        Raises:
            AssertionError: 被意外调用时抛出，说明数据解析器未被使用。
        """
        raise AssertionError("data resolver not used")

    async def start_runtime(self, **kwargs):
        """记录启动调用；fail_start 置真时抛出失败。

        Args:
            **kwargs: 网关转发的启动参数。

        Returns:
            含 startup_mode 的启动结果字典。

        Raises:
            RuntimeError: fail_start 为真时抛出。
        """
        self.events.append(("start", kwargs))
        if self.fail_start:
            raise RuntimeError("start failed")
        return {"startup_mode": "new_cached"}

    async def stop_runtime(self, **kwargs):
        """记录停止调用，附带调用时刻路由是否仍活跃的判定结果。

        Args:
            **kwargs: 网关转发的停止参数，含 command。

        Returns:
            forced_with_unsaved_risk 的值，表示是否带未保存风险强制停止。

        Raises:
            RuntimeError: fail_stop 为真时抛出。
        """
        route_active = None
        if self.database is not None:
            from workspace_runtime_gateway.routes import GatewayRouteRegistry

            route_active = (
                GatewayRouteRegistry(self.database).current_route(
                    kwargs["command"].workspace_id
                ) is not None
            )
        self.events.append(("stop", {**kwargs, "route_active": route_active}))
        if self.fail_stop:
            raise RuntimeError("stop failed")
        return self.forced_with_unsaved_risk

    async def notify_stop_imminent(self, **kwargs):
        """记录停止预告调用，返回尽力而为的送达结果。

        Args:
            **kwargs: 网关转发的停止预告参数。

        Returns:
            stop_notice_result 的值，表示宿主是否已确认收到预告。

        Raises:
            RuntimeError: fail_stop_notice 为真时抛出。
        """
        self.events.append(("stop_notice", kwargs))
        if self.fail_stop_notice:
            raise RuntimeError("stop notice failed")
        return self.stop_notice_result

    async def ensure_runtime_absent(self, **kwargs):
        """记录缺失对账调用，返回已确认运行时缺席的结果。

        Args:
            **kwargs: 网关转发的对账参数，含 command。

        Returns:
            含工作区、最大隔离纪元与 absent=True 的结果字典。

        Raises:
            RuntimeError: fail_absence 为真时抛出。
        """
        self.events.append(("absence", kwargs))
        if self.fail_absence:
            raise RuntimeError("absence failed")
        command = kwargs["command"]
        return {
            "workspace_id": command.workspace_id,
            "maximum_fencing_epoch": command.maximum_fencing_epoch,
            "absent": True,
        }

    async def renew_runtime(self, **kwargs):
        """记录续租调用；fail_renew 置真时抛出失败。

        Args:
            **kwargs: 网关转发的续租参数。

        Raises:
            RuntimeError: fail_renew 为真时抛出。
        """
        self.events.append(("renew", kwargs))
        if self.fail_renew:
            raise RuntimeError("renew failed")

    async def volume_operation(self, **kwargs):
        """按操作类型返回卷生命周期的伪造结果。

        Args:
            **kwargs: 网关转发的卷操作参数，含 operation 与 command。

        Returns:
            对应操作的卷结果字典；配置了 volume_result_override 时返回其结果。
        """
        self.events.append(("volume", kwargs))
        command = kwargs["command"]
        if self.volume_result_override is not None:
            return self.volume_result_override(command)
        if kwargs["operation"] == "recovery.create":
            return {
                "workspace_id": command.workspace_id,
                "recovery_ref": (
                    f"resource-recovery://{command.workspace_id}/upgrade-v2"
                ),
                "volume_ref": command.volume_ref,
                "git_head": "a" * 40,
                "dirty_hash": "sha256:" + "b" * 64,
                "extensions": [],
            }
        if kwargs["operation"] == "migrate":
            return {
                "workspace_id": command.workspace_id,
                "recovery_ref": command.recovery_ref,
                "volume_ref": command.volume_ref,
                "target_config_schema_version": (
                    command.target_config_schema_version
                ),
                "target_volume_schema_version": command.target_volume_schema_version,
                "healthcheck_passed": True,
            }
        if kwargs["operation"] == "recovery.delete":
            return {
                "workspace_id": command.workspace_id,
                "recovery_ref": command.recovery_ref,
                "volume_ref": command.volume_ref,
                "deleted": True,
            }
        if kwargs["operation"] == "delete":
            return {
                "workspace_id": command.workspace_id,
                "volume_ref": command.volume_ref,
                "deleted": True,
            }
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "restored": True,
        }

    async def quarantine_host_instance(self, **kwargs):
        """记录宿主实例隔离调用。

        Args:
            **kwargs: 网关转发的隔离参数，含 host_id 与 host_instance_id。
        """
        self.events.append(("quarantine", kwargs))


def app(database, resolver, *, trusted_host_store=None):
    """构造接入真实票据校验与管理签名的网关应用。

    Args:
        database: SQLite 数据库路径。
        resolver: 上游解析器实例。
        trusted_host_store: 可选的受信宿主存储，注入后宿主信任接口可用。

    Returns:
        已配置好校验器、限额策略与时钟的网关应用实例。
    """
    from workspace_runtime_gateway.app import create_gateway_app
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    key = MLDSA87PrivateKey.generate()
    return create_gateway_app(
        database=database,
        ticket_verifier=GatewayTicketVerifier(public_keys={"k": key.public_key()}),
        upstream_resolver=resolver,
        limit_policy=proxy_policy(request_bytes=1024),
        public_origin="https://panel.example.com",
        session_ttl_seconds=3600,
        clock=lambda: NOW,
        management_secret=SECRET,
        trusted_host_store=trusted_host_store,
    )


def volume_command(operation: str) -> dict[str, object]:
    """按操作类型构造卷管理命令的完整载荷。

    Args:
        operation: 操作名，取值 recovery.create、migrate、recovery.restore、
            recovery.delete、delete 之一。

    Returns:
        满足对应操作必填字段的命令字典。
    """
    workspace_id = "123e4567-e89b-12d3-a456-426614174020"
    source_template_id = "123e4567-e89b-12d3-a456-426614174021"
    target_template_id = "123e4567-e89b-12d3-a456-426614174022"
    common = {
        "schema_version": 1,
        "request_id": "123e4567-e89b-12d3-a456-426614174023",
        "owner_plugin_id": "owner-plugin",
        "placement_id": "123e4567-e89b-12d3-a456-426614174024",
        "placement_version": 3,
        "resource_id": workspace_id,
        "volume_ref": f"resource-volume://{workspace_id}",
        "source_template_id": source_template_id,
        "target_template_id": target_template_id,
        "idempotency_key": "workspace-image-migration:test",
    }
    if operation == "recovery.create":
        return {
            **common,
            "source_image_digest": "sha256:" + "a" * 64,
            "source_extension_digest": "sha256:" + "b" * 64,
            "source_config_schema_version": 1,
            "source_volume_schema_version": 1,
            "target_config_schema_version": 2,
            "target_volume_schema_version": 3,
        }
    recovery_ref = f"resource-recovery://{workspace_id}/upgrade-v2"
    if operation == "migrate":
        return {
            **common,
            "recovery_ref": recovery_ref,
            "source_config_schema_version": 1,
            "source_volume_schema_version": 1,
            "target_config_schema_version": 2,
            "target_volume_schema_version": 3,
        }
    if operation == "recovery.delete":
        return {
            **common,
            "recovery_ref": recovery_ref,
        }
    if operation == "delete":
        return {
            key: value
            for key, value in common.items()
            if key not in {"source_template_id", "target_template_id"}
        }
    return {
        **common,
        "recovery_ref": recovery_ref,
        "reason": "migration_failed",
    }


@pytest.mark.asyncio
async def test_signed_volume_management_routes_to_exact_host_without_public_route(
    tmp_path,
):
    """签名卷管理请求按精确宿主实例派发，且响应字段集严格等于 Panel 契约。"""
    database = tmp_path / "gateway-volume.sqlite3"
    resolver = Resolver(database=database)
    host_id = "123e4567-e89b-12d3-a456-426614174030"
    host_instance_id = "123e4567-e89b-12d3-a456-426614174031"
    cases = (
        ("recovery.create", "/_internal/runtime/volume/recovery", "recovery_ready"),
        ("migrate", "/_internal/runtime/volume/migrate", "migration_ready"),
        ("recovery.restore", "/_internal/runtime/volume/restore", "restored"),
        ("recovery.delete", "/_internal/runtime/volume/delete", "recovery_deleted"),
        ("delete", "/_internal/runtime/volume/purge", "volume_deleted"),
    )

    # Panel 侧 gateway_client 对每个卷操作的精确响应字段契约
    # （resource_id 宿主域命名；字段集必须完全一致，多一个少一个都会被 Panel 拒绝）。
    panel_contract = {
        "recovery.create": {
            "status",
            "resource_id",
            "recovery_ref",
            "volume_ref",
            "git_head",
            "dirty_hash",
            "extensions",
        },
        "migrate": {
            "status",
            "resource_id",
            "recovery_ref",
            "volume_ref",
            "target_config_schema_version",
            "target_volume_schema_version",
            "healthcheck_passed",
        },
        "recovery.restore": {
            "status",
            "resource_id",
            "recovery_ref",
            "volume_ref",
            "restored",
        },
        "recovery.delete": {
            "status",
            "resource_id",
            "recovery_ref",
            "volume_ref",
            "deleted",
        },
        "delete": {"status", "resource_id", "volume_ref", "deleted"},
    }

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        for index, (operation, path, expected_status) in enumerate(cases):
            payload = {
                "host_id": host_id,
                "host_instance_id": host_instance_id,
                "placement_version": 3,
                "command": volume_command(operation),
            }
            body = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
            response = await client.post(
                url + path,
                data=body,
                headers=signed_headers(
                    "POST",
                    path,
                    body,
                    nonce=f"nonce-management-volume-{index:08d}",
                ),
            )
            assert response.status == 200
            response_payload = await response.json()
            assert response_payload["status"] == expected_status
            assert set(response_payload) == panel_contract[operation]
            assert "workspace_id" not in response_payload
            assert response_payload["resource_id"] == "123e4567-e89b-12d3-a456-426614174020"

    assert [item[1]["operation"] for item in resolver.events] == [
        "recovery.create",
        "migrate",
        "recovery.restore",
        "recovery.delete",
        "delete",
    ]
    assert all(item[1]["host_id"] == host_id for item in resolver.events)
    assert all(
        item[1]["host_instance_id"] == host_instance_id
        for item in resolver.events
    )


@pytest.mark.asyncio
async def test_volume_purge_rejects_agent_result_with_duplicate_identity(tmp_path):
    """Agent 结果同时带 workspace_id 与 resource_id 时必须在边界拒绝。

    双重身份无法确定宿主域命名，放行会让 Panel 的字段集校验
    （set(result) != expected_fields）以不可读的 200 失败，故要求 400。
    """
    database = tmp_path / "gateway-volume-dup.sqlite3"

    def duplicate_identity(command):
        return {
            "workspace_id": command.workspace_id,
            "resource_id": command.workspace_id,
            "volume_ref": command.volume_ref,
            "deleted": True,
        }

    resolver = Resolver(volume_result_override=duplicate_identity)
    host_id = "123e4567-e89b-12d3-a456-426614174030"
    host_instance_id = "123e4567-e89b-12d3-a456-426614174031"
    path = "/_internal/runtime/volume/purge"
    payload = {
        "host_id": host_id,
        "host_instance_id": host_instance_id,
        "placement_version": 3,
        "command": volume_command("delete"),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-volume-dup-00000001",
            ),
        )
        assert response.status == 400
        assert (await response.json()) == {"code": "invalid_volume_control_request"}


@pytest.mark.asyncio
async def test_signed_absence_reconcile_confirms_agent_then_revokes_route(tmp_path):
    """缺失对账在宿主确认缺席后撤销路由，并以租约过期为撤销理由留痕。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway-absence.sqlite3"
    resolver = Resolver(database=database)
    command = parse_runtime_start_command(start_payload())
    route = route_publish(command)
    route["host_instance_id"] = "123e4567-e89b-12d3-a456-426614174099"
    GatewayRouteRegistry(database).publish(route, now=NOW)
    path = "/_internal/runtime/reconcile/absence"
    payload = {
        "host_id": command.lease.host_id,
        "host_instance_id": route["host_instance_id"],
        "command": {
            "schema_version": 1,
            "request_id": "123e4567-e89b-12d3-a456-426614174071",
            "resource_id": command.spec.workspace_id,
            "lease_id": command.lease.lease_id,
            "maximum_fencing_epoch": command.lease.fencing_epoch,
            "placement_version": command.lease.placement_version,
            "reason": "lease_expired",
        },
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-absence-000001",
            ),
        )
        response_status = response.status
        response_payload = await response.json()

    assert response_status == 200
    assert response_payload == {
        "status": "absent",
        "resource_id": command.spec.workspace_id,
        "maximum_fencing_epoch": command.lease.fencing_epoch,
        "absent": True,
    }
    assert resolver.events[0][0] == "absence"
    assert resolver.events[0][1]["host_id"] == command.lease.host_id
    assert GatewayRouteRegistry(database).current_route(command.spec.workspace_id) is None
    assert GatewayRouteRegistry(database).route_history(command.spec.workspace_id)[-1].revoke_reason == "lease_expired"


@pytest.mark.asyncio
async def test_signed_host_quarantine_persists_block_revokes_routes_and_closes_tunnel(
    tmp_path,
):
    """宿主隔离持久化封禁标记、撤销其名下全部路由，并把隔离指令转发给宿主。"""
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway-quarantine.sqlite3"
    resolver = Resolver(database=database)
    command = parse_runtime_start_command(start_payload())
    route = route_publish(command)
    host_instance_id = "123e4567-e89b-12d3-a456-426614174099"
    route["host_instance_id"] = host_instance_id
    GatewayRouteRegistry(database).publish(route, now=NOW)
    path = "/_internal/runtime/hosts/quarantine"
    payload = {
        "schema_version": 1,
        "request_id": "123e4567-e89b-12d3-a456-426614174088",
        "host_id": route["host_id"],
        "host_instance_id": host_instance_id,
        "reason": "admin_forced",
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-host-quarantine-0001",
            ),
        )
        response_status = response.status
        response_payload = await response.json()

    assert response_status == 200
    assert response_payload == {
        "status": "quarantined",
        "host_id": route["host_id"],
        "host_instance_id": host_instance_id,
        "revoked_route_count": 1,
    }
    assert resolver.events == [
        (
            "quarantine",
            {
                "host_id": route["host_id"],
                "host_instance_id": host_instance_id,
            },
        )
    ]
    registry = GatewayRouteRegistry(database)
    assert registry.current_route(command.spec.workspace_id) is None
    assert registry.is_host_instance_quarantined(
        host_id=route["host_id"],
        host_instance_id=host_instance_id,
    ) is True


@pytest.mark.asyncio
async def test_signed_absence_reconcile_rejects_command_older_than_active_route(
    tmp_path,
):
    """隔离纪元落后于当前活跃路由的缺失对账被拒绝，不派发也不撤销路由。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway-absence-stale.sqlite3"
    resolver = Resolver(database=database)
    command = parse_runtime_start_command(start_payload())
    route = route_publish(command)
    route["host_instance_id"] = "123e4567-e89b-12d3-a456-426614174099"
    GatewayRouteRegistry(database).publish(route, now=NOW)
    path = "/_internal/runtime/reconcile/absence"
    payload = {
        "host_id": command.lease.host_id,
        "host_instance_id": route["host_instance_id"],
        "command": {
            "schema_version": 1,
            "request_id": "123e4567-e89b-12d3-a456-426614174073",
            "workspace_id": command.spec.workspace_id,
            "lease_id": command.lease.lease_id,
            "maximum_fencing_epoch": command.lease.fencing_epoch - 1,
            "placement_version": command.lease.placement_version,
            "reason": "lease_expired",
        },
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-absence-stale-01",
            ),
        )
        assert response.status == 400
        assert await response.json() == {
            "code": "invalid_runtime_absence_request"
        }

    assert resolver.events == []
    assert GatewayRouteRegistry(database).current_route(
        command.spec.workspace_id
    ) is not None


@pytest.mark.asyncio
async def test_signed_start_publishes_route_and_replay_survives_app_restart(tmp_path):
    """启动成功即发布路由并落全阶段指标，重启应用后重放同一请求仍判冲突。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    command = parse_runtime_start_command(start_payload())
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": route_publish(command),
        "secret_values_base64": {},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    headers = signed_headers("POST", path, body, nonce="nonce-management-start-00000001")
    resolver = Resolver(database=database)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(url + path, data=body, headers=headers)
        assert response.status == 200
        assert await response.json() == {"status": "running"}
        metrics = await (await client.get(url + "/metrics")).text()

    route = GatewayRouteRegistry(database).current_route(command.spec.workspace_id)
    assert route.lease_id == command.lease.lease_id
    assert resolver.events[0][0] == "start"
    assert 'phase="placement",result="success"' in metrics
    assert 'phase="lease",result="success"' in metrics
    assert 'phase="route",result="success"' in metrics
    assert 'phase="ready",result="success"' in metrics
    assert 'mode="new_cached"' in metrics
    assert "workspace_runtime_startups_total" in metrics
    ready_sum = re.search(
        r'workspace_runtime_startup_phase_duration_seconds_sum\{[^\n]*'
        r'phase="ready"[^\n]*\} ([0-9.]+)',
        metrics,
    )
    assert ready_sum is not None
    assert float(ready_sum.group(1)) >= startup_observability()["panel_elapsed_seconds"]

    async with running_app(app(database, Resolver())) as url, aiohttp.ClientSession() as client:
        replay = await client.post(url + path, data=body, headers=headers)
        assert replay.status == 409


@pytest.mark.asyncio
async def test_signed_start_accepts_workspace_plugin_environment_above_legacy_limit(
    tmp_path,
):
    """启动请求携带超过旧八条上限的插件环境时，网关与 Panel 共用放宽后的通用信封。"""
    from workspace_runtime_contracts import parse_runtime_start_command

    runtime_spec = start_payload()["spec"]
    assert isinstance(runtime_spec, dict)
    runtime_spec["plugin_environment"] = {
        "SM_WORKSPACE_PROJECT_ID": "123e4567-e89b-12d3-a456-426614174002",
        "SM_WORKSPACE_GIT_REPOSITORY_ID": "123e4567-e89b-12d3-a456-426614174020",
        "SM_WORKSPACE_GIT_REMOTE_URL": (
            "ssh://git@git.panel.example.com:2222/team/repository.git"
        ),
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
        "SM_WORKSPACE_GIT_CHECKOUT_COMMIT": "a" * 40,
        "SM_WORKSPACE_GIT_AUTHOR_NAME": "Tenon User 501",
        "SM_WORKSPACE_GIT_AUTHOR_EMAIL": "user-501@users.noreply.localhost",
        "SM_WORKSPACE_INFERENCE_ENDPOINT": "http://sm-inference-broker:8181/v1/workspaces/123e4567-e89b-12d3-a456-426614174001",
        "SM_WORKSPACE_INFERENCE_MODELS_JSON": '[{"id":"gpt-4.1-mini"}]',
        "SM_WORKSPACE_INFERENCE_EGRESS_HOSTS": "api.example.test",
        "SM_WORKSPACE_EXTENSION_MANIFEST_JSON": "[]",
    }
    command = parse_runtime_start_command(start_payload(spec=runtime_spec))
    assert len(command.spec.plugin_environment) == 11
    payload = {
        "command": command.to_dict(),
        "route": route_publish(command),
        "secret_values_base64": {},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    database = tmp_path / "gateway-plugin-environment.sqlite3"
    resolver = Resolver(database=database)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-plugin-env-0001"
            ),
        )

    assert response.status == 200
    assert resolver.events[0][0] == "start"
    forwarded = resolver.events[0][1]["command"]
    assert len(forwarded.spec.plugin_environment) == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_absence", (False, True))
async def test_start_timeout_runs_fencing_bound_absence_reconciliation(
    tmp_path,
    fail_absence,
):
    """启动超时后执行受隔离纪元约束的缺失对账，并按对账成败区分错误码。"""
    from workspace_runtime_contracts import parse_runtime_start_command

    database = tmp_path / "gateway.sqlite3"
    command = parse_runtime_start_command(start_payload())
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": route_publish(command),
        "secret_values_base64": {},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    resolver = Resolver(database=database)
    resolver.fail_absence = fail_absence

    async def timed_out_start(**kwargs):
        resolver.events.append(("start", kwargs))
        raise asyncio.TimeoutError

    resolver.start_runtime = timed_out_start
    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-timeout-000001"
            ),
        )
        result = await response.json()
        metrics = await (await client.get(url + "/metrics")).text()

    assert response.status == 503
    assert result == {
        "code": (
            "runtime_start_failed_ambiguous"
            if fail_absence
            else "runtime_start_failed_absent"
        )
    }
    assert [event[0] for event in resolver.events] == (
        ["start", "absence", "quarantine"]
        if fail_absence
        else ["start", "absence"]
    )
    absence = resolver.events[1][1]["command"]
    assert absence.workspace_id == command.spec.workspace_id
    assert absence.lease_id == command.lease.lease_id
    assert absence.maximum_fencing_epoch == command.lease.fencing_epoch
    assert absence.placement_version == command.lease.placement_version
    assert absence.reason == "panel_reconcile"
    rollback_metric = (
        'scope="gateway_reconcile",result="error",error_type="upstream"} 1'
        if fail_absence
        else 'scope="gateway_reconcile",result="success",error_type="none"} 1'
    )
    assert rollback_metric in metrics
    assert 'phase="ready",result="error",error_type="timeout",mode="unknown"' in metrics


@pytest.mark.asyncio
async def test_stop_revokes_route_after_runtime_stop_and_rejects_unsigned(tmp_path):
    """未签名停止请求被拒；签名请求先停运行时再撤路由，重放幂等且只上报一次结果。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    route = route_publish(start)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    stop = stop_payload()
    revoke = {
        "schema_version": 1,
        "resource_id": start.spec.workspace_id,
        "lease_id": start.lease.lease_id,
        "fencing_epoch": start.lease.fencing_epoch,
        "placement_version": start.lease.placement_version,
        "route_version": 1,
        "reason": "lease_revoked",
        "idempotency_key": "gateway-route-stop-0001",
    }
    body = json.dumps({"command": stop, "route": revoke}, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/stop"
    resolver = Resolver(database=database, forced_with_unsaved_risk=True)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        unsigned = await client.post(url + path, data=body)
        assert unsigned.status == 401
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers("POST", path, body, nonce="nonce-management-stop-00000001"),
        )
        assert response.status == 200
        assert await response.json() == {
            "status": "stopped",
            "forced_with_unsaved_risk": True,
        }

    assert GatewayRouteRegistry(database).current_route(start.spec.workspace_id) is None
    assert len(resolver.events) == 1
    assert resolver.events[0][0] == "stop"
    assert resolver.events[0][1]["route_active"] is True
    assert resolver.events[0][1]["command"].workspace_id == start.spec.workspace_id

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        replay = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-stop-00000002",
            ),
        )
        assert replay.status == 200
        assert await replay.json() == {
            "status": "stopped",
            "forced_with_unsaved_risk": True,
        }
    assert resolver.events[1][1]["route_active"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("notified", (True, False))
async def test_stop_notice_routes_signed_request_and_preserves_best_effort_result(
    tmp_path,
    notified,
):
    """stop-notice 绑定当前 route，并原样返回扩展 ack 状态。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    route = route_publish(start)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    command = {
        "request_id": "123e4567-e89b-12d3-a456-426614174030",
        "idempotency_key": "runtime-stop-notice-management-0001",
        "lease_id": start.lease.lease_id,
        "resource_id": start.spec.workspace_id,
        "placement_version": start.lease.placement_version,
        "fencing_epoch": start.lease.fencing_epoch,
        "countdown_seconds": 120,
        "reason": "idle_timeout",
        "cancellable": True,
    }
    payload = {
        "host_id": start.lease.host_id,
        "host_instance_id": route["host_instance_id"],
        "command": command,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/stop-notice"
    resolver = Resolver(database=database)
    resolver.stop_notice_result = notified

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce=(
                    "nonce-management-stop-notice-true-0001"
                    if notified
                    else "nonce-management-stop-notice-false-0001"
                ),
            ),
        )

    assert response.status == 200
    assert await response.json() == {
        "status": "notified",
        "notified": notified,
        "workspace_id": start.spec.workspace_id,
        "lease_id": start.lease.lease_id,
        "fencing_epoch": start.lease.fencing_epoch,
        "placement_version": start.lease.placement_version,
    }
    assert resolver.events[0][0] == "stop_notice"
    assert resolver.events[0][1]["command"].countdown_seconds == 120


@pytest.mark.asyncio
async def test_stop_notice_rejects_stale_route_binding_without_dispatch(tmp_path):
    """请求中的 host instance 与 route 不一致时拒绝派发。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    GatewayRouteRegistry(database).publish(route_publish(start), now=NOW)
    command = {
        "request_id": "123e4567-e89b-12d3-a456-426614174030",
        "idempotency_key": "runtime-stop-notice-management-stale",
        "lease_id": start.lease.lease_id,
        "workspace_id": start.spec.workspace_id,
        "placement_version": start.lease.placement_version,
        "fencing_epoch": start.lease.fencing_epoch,
        "countdown_seconds": 120,
        "reason": "max_runtime",
        "cancellable": False,
    }
    payload = {
        "host_id": start.lease.host_id,
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174098",
        "command": command,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/stop-notice"
    resolver = Resolver(database=database)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-stop-notice-stale-binding"
            ),
        )

    assert response.status == 400
    assert await response.json() == {"code": "invalid_stop_notice_request"}
    assert resolver.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", (False, True))
async def test_stop_failure_keeps_route_available_for_save_retry(tmp_path, blocked):
    """停止失败或保存被阻塞时保留原路由，让用户能重试保存后再停止。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    route = route_publish(start)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    revoke = {
        "schema_version": 1,
        "resource_id": start.spec.workspace_id,
        "lease_id": start.lease.lease_id,
        "fencing_epoch": start.lease.fencing_epoch,
        "placement_version": start.lease.placement_version,
        "route_version": 1,
        "reason": "lease_revoked",
        "idempotency_key": "gateway-route-stop-failed-0001",
    }
    body = json.dumps(
        {"command": stop_payload(), "route": revoke},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    path = "/_internal/runtime/stop"
    resolver = Resolver(database=database, fail_stop=True)
    if blocked:
        from workspace_runtime_gateway.upstreams import RuntimeStopSaveBlocked
        async def reject_save(**kwargs):
            raise RuntimeStopSaveBlocked("Workspace still has unsaved documents")
        resolver.stop_runtime = reject_save

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-stop-failed-0001",
            ),
        )

        assert response.status == (409 if blocked else 503)
        assert await response.json() == {
            "code": "runtime_stop_save_blocked" if blocked else "runtime_stop_failed"
        }
    current = GatewayRouteRegistry(database).current_route(start.spec.workspace_id)
    assert current is not None
    assert current.route_id == route["route_id"]


@pytest.mark.asyncio
async def test_management_signature_binds_body_and_rejects_stale_timestamp(tmp_path):
    """管理签名同时绑定请求体与时间戳：过期时间戳或篡改请求体均被拒且不派发。"""
    database = tmp_path / "gateway.sqlite3"
    resolver = Resolver()
    body = b'{}'
    path = "/_internal/runtime/start"
    stale_headers = signed_headers(
        "POST", path, body, nonce="nonce-management-stale-00000001"
    )
    stale_headers["X-SM-Control-Timestamp"] = str(NOW - 31)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        stale = await client.post(url + path, data=body, headers=stale_headers)
        assert stale.status == 401

        headers = signed_headers(
            "POST", path, body, nonce="nonce-management-body-00000001"
        )
        changed = await client.post(url + path, data=b'{"changed":true}', headers=headers)
        assert changed.status == 401

    assert resolver.events == []


@pytest.mark.asyncio
async def test_start_binding_mismatch_is_rejected_before_runtime_call(tmp_path):
    """路由摘要与命令 spec 摘要不一致时在调用运行时前拒绝启动。"""
    from workspace_runtime_contracts import parse_runtime_start_command

    database = tmp_path / "gateway.sqlite3"
    command = parse_runtime_start_command(start_payload())
    route = route_publish(command)
    route["spec_sha256"] = "f" * 64
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": route,
        "secret_values_base64": {},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    resolver = Resolver()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-binding-00000001"
            ),
        )

    assert response.status == 400
    assert resolver.events == []


@pytest.mark.asyncio
async def test_start_observability_rejects_identity_fields_before_runtime_call(tmp_path):
    """可观测性载荷夹带身份字段时被拒，防止指标标签注入资源标识。"""
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )

    database = tmp_path / "gateway.sqlite3"
    command = parse_runtime_start_command(start_payload())
    observability = startup_observability()
    observability["startup_phases"][0]["workspace_id"] = command.spec.workspace_id
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": route_publish(command),
        "secret_values_base64": {},
        "observability": observability,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    resolver = Resolver()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST",
                path,
                body,
                nonce="nonce-management-observability-0001",
            ),
        )

    assert response.status == 400
    assert resolver.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail_stop", "rollback_result"),
    ((False, "success"), (True, "error")),
)
async def test_route_publish_failure_records_real_runtime_rollback_outcome(
    tmp_path,
    fail_stop,
    rollback_result,
):
    """路由发布冲突时回滚已启动的运行时，并把回滚的真实成败写入指标。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    command = parse_runtime_start_command(start_payload())
    route = route_publish(command)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    conflicting_route = dict(route)
    conflicting_route["route_id"] = str(uuid.uuid4())
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": conflicting_route,
        "secret_values_base64": {},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/start"
    resolver = Resolver(fail_stop=fail_stop)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-rollback-000001"
            ),
        )
        result = await response.json()
        metrics = await (await client.get(url + "/metrics")).text()

    assert response.status == 503
    assert result == {
        "code": (
            "runtime_start_failed_ambiguous"
            if fail_stop
            else "runtime_start_failed_absent"
        )
    }
    assert [event[0] for event in resolver.events] == ["start", "stop"]
    assert GatewayRouteRegistry(database).current_route(command.spec.workspace_id).route_id == route["route_id"]
    assert 'phase="route",result="error"' in metrics
    assert f'scope="route",result="{rollback_result}"' in metrics
    assert 'phase="ready",result="error"' in metrics


@pytest.mark.asyncio
async def test_valid_management_request_can_exceed_old_global_16k_limit(tmp_path):
    """携带大体积密钥的管理请求可超过旧的 16K 全局上限，且密钥按引用正确解码转发。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from .test_agent_runtime import runtime_spec_payload

    database = tmp_path / "gateway.sqlite3"
    secret_ref = "plugin-secret://training-workspace/git-credential"
    spec = runtime_spec_payload(
        secret_files=[
            {
                "secret_ref": secret_ref,
                "mount_path": "/run/secrets/git-credential",
                "mode": 0o400,
            }
        ]
    )
    command = parse_runtime_start_command(start_payload(spec=spec))
    raw_secret = b"s" * (16 * 1024)
    payload = {
        "command": {
            "request_id": command.request_id,
            "idempotency_key": command.idempotency_key,
            "lease": command.lease.to_dict(),
            "spec": command.spec.to_dict(),
            "spec_sha256": command.spec_sha256,
        },
        "route": route_publish(command),
        "secret_values_base64": {secret_ref: base64.b64encode(raw_secret).decode()},
        "observability": startup_observability(),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    assert len(body) > 16 * 1024
    path = "/_internal/runtime/start"
    resolver = Resolver()

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-large-00000001"
            ),
        )

    assert response.status == 200
    assert resolver.events[0][1]["secret_values"] == {secret_ref: raw_secret}


@pytest.mark.asyncio
async def test_renew_validates_current_route_and_derives_physical_host_server_side(tmp_path):
    """续租校验当前路由后由服务端自行推导宿主实例，不接受调用方传入宿主。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    route = route_publish(start)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    payload = {
        "resource_id": start.spec.workspace_id,
        "lease_id": start.lease.lease_id,
        "fencing_epoch": start.lease.fencing_epoch,
        "placement_version": start.lease.placement_version,
        "previous_expires_at": start.lease.expires_at,
        "expires_at": start.lease.expires_at + 60,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    path = "/_internal/runtime/renew"
    resolver = Resolver(database=database)

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        response = await client.post(
            url + path,
            data=body,
            headers=signed_headers(
                "POST", path, body, nonce="nonce-management-renew-00000001"
            ),
        )
        result = await response.json()

    assert response.status == 200
    assert result == {"status": "renewed"}
    assert len(resolver.events) == 1
    _, call = resolver.events[0]
    assert call["host_id"] == route["host_id"]
    assert call["host_instance_id"] == route["host_instance_id"]
    assert call["binding"].workspace_id == start.spec.workspace_id
    assert call["binding"].expires_at == start.lease.expires_at
    assert call["expires_at"] == start.lease.expires_at + 60


@pytest.mark.asyncio
async def test_renew_rejects_stale_or_caller_supplied_host_before_tunnel_call(tmp_path):
    """租约不匹配或调用方自带 host_id 的续租请求在触达隧道前被拒。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    start = parse_runtime_start_command(start_payload())
    route = route_publish(start)
    GatewayRouteRegistry(database).publish(route, now=NOW)
    resolver = Resolver(database=database)
    path = "/_internal/runtime/renew"
    invalid_payloads = (
        {
            "resource_id": start.spec.workspace_id,
            "lease_id": str(uuid.uuid4()),
            "fencing_epoch": start.lease.fencing_epoch,
            "placement_version": start.lease.placement_version,
            "previous_expires_at": start.lease.expires_at,
            "expires_at": start.lease.expires_at + 60,
        },
        {
            "resource_id": start.spec.workspace_id,
            "lease_id": start.lease.lease_id,
            "fencing_epoch": start.lease.fencing_epoch,
            "placement_version": start.lease.placement_version,
            "previous_expires_at": start.lease.expires_at,
            "expires_at": start.lease.expires_at + 60,
            "host_id": route["host_id"],
        },
    )

    async with running_app(app(database, resolver)) as url, aiohttp.ClientSession() as client:
        for index, payload in enumerate(invalid_payloads):
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            response = await client.post(
                url + path,
                data=body,
                headers=signed_headers(
                    "POST",
                    path,
                    body,
                    nonce=f"nonce-management-renew-invalid-{index:04d}",
                ),
            )
            assert response.status == 400

    assert resolver.events == []


def test_security_matrix_covers_signed_management_and_live_lease_renewal():
    """安全矩阵必须登记签名管理面与在租续租的必测覆盖项。"""
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.management_control_lease_renewal"
    )
    coverage = " ".join(entry["must_cover"])
    assert "HMAC" in coverage
    assert "replay" in coverage
    assert "current server-owned route" in coverage
    assert "30-second" in coverage
    assert "RecoveryPoint delete" in coverage
    assert "idempotent" in coverage


@pytest.mark.asyncio
async def test_management_persists_trusted_host_and_revokes_old_certificate(tmp_path):
    """受信宿主写入存储后跨进程可解析，证书撤销后新实例不再承认该证书。"""
    from workspace_runtime_gateway.control import (
        RuntimeTrustedHostStore,
        TrustedRuntimeHost,
    )

    database = tmp_path / "gateway.sqlite3"
    store = RuntimeTrustedHostStore(database)
    host = {
        "host_id": "123e4567-e89b-12d3-a456-426614174040",
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174041",
        "certificate_fingerprint_sha256": "a" * 64,
        "certificate_serial": "424242",
        "status": "ready",
    }
    trust_path = "/_internal/runtime/hosts/trust"
    trust_body = json.dumps(
        {"schema_version": 1, **host},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    revoke_path = "/_internal/runtime/hosts/revoke-certificate"
    revoke_body = json.dumps(
        {
            "schema_version": 1,
            "host_id": host["host_id"],
            "host_instance_id": host["host_instance_id"],
            "certificate_fingerprint_sha256": host[
                "certificate_fingerprint_sha256"
            ],
            "certificate_serial": host["certificate_serial"],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()

    async with running_app(
        app(database, Resolver(database=database), trusted_host_store=store)
    ) as url, aiohttp.ClientSession() as client:
        trusted = await client.post(
            url + trust_path,
            data=trust_body,
            headers=signed_headers(
                "POST", trust_path, trust_body, nonce="nonce-host-trust-000000000001"
            ),
        )
        assert trusted.status == 200
        assert await trusted.json() == {
            "status": "trusted",
            "host_id": host["host_id"],
            "host_instance_id": host["host_instance_id"],
        }
        assert store.resolve("a" * 64, "424242") == TrustedRuntimeHost(**host)

        revoked = await client.post(
            url + revoke_path,
            data=revoke_body,
            headers=signed_headers(
                "POST",
                revoke_path,
                revoke_body,
                nonce="nonce-host-revoke-00000000001",
            ),
        )
        assert revoked.status == 200
        assert (await revoked.json())["status"] == "revoked"

    restarted = RuntimeTrustedHostStore(database)
    with pytest.raises(ValueError, match="not trusted"):
        restarted.resolve("a" * 64, "424242")


def test_gateway_static_trust_seed_never_reactivates_revoked_certificate(tmp_path):
    """静态受信种子重新灌入不会复活已撤销证书，撤销状态持久生效。"""
    from workspace_runtime_gateway.control import (
        RuntimeTrustedHostStore,
        TrustedRuntimeHost,
    )

    host = TrustedRuntimeHost(
        host_id="123e4567-e89b-12d3-a456-426614174080",
        host_instance_id="123e4567-e89b-12d3-a456-426614174081",
        certificate_fingerprint_sha256="a" * 64,
        certificate_serial="42",
        status="ready",
    )
    database = tmp_path / "gateway.sqlite3"
    store = RuntimeTrustedHostStore(database)
    store.seed((host,), now=100)
    assert store.revoke(
        host_id=host.host_id,
        host_instance_id=host.host_instance_id,
        certificate_fingerprint_sha256=host.certificate_fingerprint_sha256,
        certificate_serial=host.certificate_serial,
        now=110,
    )

    RuntimeTrustedHostStore(database).seed((host,), now=120)

    with pytest.raises(ValueError, match="not trusted"):
        RuntimeTrustedHostStore(database).resolve(
            host.certificate_fingerprint_sha256,
            host.certificate_serial,
        )
