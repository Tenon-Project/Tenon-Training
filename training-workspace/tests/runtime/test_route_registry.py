"""校验网关路由注册表的持久化契约：严格解析、幂等发布、水位推进与原子回滚。

覆盖发布/撤销指令的冻结与字段白名单、同幂等键的冲突检测、过期与歧义版本
拒绝、主机隔离与重连核对、时间戳不可回退、并发首发只有一个胜者、事务失败
恢复旧活动路由，以及会话兑换与解析必须绑定精确的活动路由。
"""

from __future__ import annotations

import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey


NOW = 1_752_355_200
WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174008"
PLACEMENT_ID = "123e4567-e89b-12d3-a456-426614174005"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"
ROUTE_ID = "123e4567-e89b-12d3-a456-426614174010"
SPEC_SHA256 = "a" * 64


def publish_payload(**overrides: object) -> dict[str, object]:
    """返回一条字段完整的路由发布载荷，允许按关键字覆盖任意字段。

    Args:
        **overrides: 需要覆盖的载荷字段。

    Returns:
        可直接交给注册表解析的发布载荷字典。
    """
    payload: dict[str, object] = {
        "schema_version": 1,
        "route_id": ROUTE_ID,
        "resource_id": WORKSPACE_ID,
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_id": PLACEMENT_ID,
        "placement_version": 3,
        "route_version": 5,
        "spec_sha256": SPEC_SHA256,
        "endpoint_ref": f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
        "transport": "reverse_tunnel",
        "idempotency_key": "route-publish-0001",
    }
    payload.update(overrides)
    return payload


def revoke_payload(**overrides: object) -> dict[str, object]:
    """返回一条字段完整的路由撤销载荷，允许按关键字覆盖任意字段。

    Args:
        **overrides: 需要覆盖的载荷字段。

    Returns:
        可直接交给注册表解析的撤销载荷字典。
    """
    payload: dict[str, object] = {
        "schema_version": 1,
        "resource_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_version": 3,
        "route_version": 5,
        "reason": "agent_disconnected",
        "idempotency_key": "route-revoke-0001",
    }
    payload.update(overrides)
    return payload


def test_route_commands_are_strict_frozen_contracts():
    """验证路由指令解析为冻结对象，且未知字段、外部端点、非法摘要与摘要外理由均被拒。"""
    import dataclasses

    from workspace_runtime_gateway.routes import (
        RouteValidationError,
        parse_route_publish_command,
        parse_route_revoke_command,
    )

    publish = parse_route_publish_command(publish_payload())
    revoke = parse_route_revoke_command(revoke_payload())

    assert publish.workspace_id == WORKSPACE_ID
    assert publish.spec_sha256 == SPEC_SHA256
    assert publish.transport == "reverse_tunnel"
    assert revoke.reason == "agent_disconnected"
    with pytest.raises(dataclasses.FrozenInstanceError):
        publish.route_version = 99

    with pytest.raises(RouteValidationError, match="unknown field"):
        parse_route_publish_command(publish_payload(upstream_host="127.0.0.1"))
    with pytest.raises(RouteValidationError, match="endpoint_ref"):
        parse_route_publish_command(publish_payload(endpoint_ref="http://attacker.test"))
    with pytest.raises(RouteValidationError, match="spec_sha256"):
        parse_route_publish_command(publish_payload(spec_sha256="latest"))
    with pytest.raises(RouteValidationError, match="reason"):
        parse_route_revoke_command(revoke_payload(reason="whatever"))


def test_publish_is_persistent_idempotent_and_has_one_current_route(tmp_path):
    """验证发布持久幂等、只有一条活动路由，且数据库以 WAL 模式与固定 schema 版本落盘。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)

    first = registry.publish(publish_payload(), now=NOW)
    repeated = registry.publish(publish_payload(), now=NOW + 1)

    assert first.created is True
    assert repeated.created is False
    assert repeated.route == first.route
    assert first.route.state == "active"
    assert first.route.endpoint_ref.startswith("runtime-endpoint://")
    assert registry.current_route(WORKSPACE_ID) == first.route
    assert GatewayRouteRegistry(database).current_route(WORKSPACE_ID) == first.route

    connection = sqlite3.connect(database)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute(
            "SELECT schema_version FROM schema_metadata WHERE schema_name = ?",
            ("workspace_runtime_gateway",),
        ).fetchone()[0] == 4
        assert connection.execute(
            "SELECT COUNT(*) FROM gateway_routes WHERE workspace_id = ? AND state = 'active'",
            (WORKSPACE_ID,),
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_authenticated_host_disconnect_atomically_revokes_routes_and_watermarks(tmp_path):
    """验证主机断连原子地撤销其全部路由并推进工作区水位，重复撤销为空操作。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)

    revoked = registry.revoke_host_instance(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        reason="agent_disconnected",
        now=NOW + 10,
    )

    assert len(revoked) == 1
    assert revoked[0].state == "revoked"
    assert revoked[0].revoke_reason == "agent_disconnected"
    assert registry.current_route(WORKSPACE_ID) is None
    assert (
        registry.revoke_host_instance(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            reason="agent_disconnected",
            now=NOW + 11,
        )
        == ()
    )
    connection = sqlite3.connect(database)
    watermark = connection.execute(
        """
        SELECT minimum_fencing_epoch, minimum_placement_version,
               minimum_route_version, revoked_at
        FROM workspace_watermarks WHERE workspace_id = ?
        """,
        (WORKSPACE_ID,),
    ).fetchone()
    connection.close()
    assert watermark == (7, 3, 6, NOW + 10)


def test_quarantined_host_instance_is_persistent_and_cannot_publish_routes(tmp_path):
    """验证主机实例隔离状态跨进程持久，且隔离期间拒绝任何新路由发布。"""
    from workspace_runtime_gateway.routes import (
        GatewayRouteRegistry,
        RouteConflict,
    )

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)

    revoked = registry.quarantine_host_instance(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        reason="admin_forced",
        request_id="123e4567-e89b-12d3-a456-426614174090",
        now=NOW + 10,
    )

    assert len(revoked) == 1
    assert registry.current_route(WORKSPACE_ID) is None
    assert registry.is_host_instance_quarantined(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
    ) is True
    reopened = GatewayRouteRegistry(database)
    assert reopened.is_host_instance_quarantined(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
    ) is True
    assert reopened.quarantine_host_instance(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        reason="admin_forced",
        request_id="123e4567-e89b-12d3-a456-426614174090",
        now=NOW + 11,
    ) == ()
    with pytest.raises(RouteConflict, match="quarantined"):
        reopened.publish(
            publish_payload(
                route_id="123e4567-e89b-12d3-a456-426614174091",
                route_version=6,
                fencing_epoch=8,
                lease_id="123e4567-e89b-12d3-a456-426614174092",
                idempotency_key="route-publish-after-quarantine-0001",
            ),
            now=NOW + 12,
        )


def test_host_reconnect_keeps_exact_routes_and_revokes_missing_or_old_instance(tmp_path):
    """验证重连核对保留精确匹配的既有路由，撤销未上报的孤儿路由并拒绝新增工作区。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)
    other_workspace = "123e4567-e89b-12d3-a456-426614174021"
    other_route = registry.publish(
        publish_payload(
            route_id="123e4567-e89b-12d3-a456-426614174022",
            resource_id=other_workspace,
            lease_id="123e4567-e89b-12d3-a456-426614174023",
            placement_id="123e4567-e89b-12d3-a456-426614174024",
            endpoint_ref=f"runtime-endpoint://{HOST_ID}/{other_workspace}",
            idempotency_key="route-publish-reconnect-orphan-0001",
        ),
        now=NOW,
    ).route

    result = registry.reconcile_host_instance(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        bindings=(
            {
                "workspace_id": WORKSPACE_ID,
                "lease_id": LEASE_ID,
                "fencing_epoch": 7,
                "placement_version": 3,
            },
            {
                "workspace_id": "123e4567-e89b-12d3-a456-426614174025",
                "lease_id": "123e4567-e89b-12d3-a456-426614174026",
                "fencing_epoch": 9,
                "placement_version": 4,
            },
        ),
        now=NOW + 10,
    )

    assert [route.workspace_id for route in result.matched] == [WORKSPACE_ID]
    assert [route.workspace_id for route in result.revoked] == [
        other_route.workspace_id
    ]
    assert result.rejected_workspace_ids == (
        "123e4567-e89b-12d3-a456-426614174025",
    )
    assert registry.current_route(WORKSPACE_ID) is not None
    assert registry.current_route(other_workspace) is None


def test_same_idempotency_key_with_changed_binding_is_rejected(tmp_path):
    """验证同一幂等键配不同载荷被判为幂等冲突，不会被静默当作重试。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry, RouteIdempotencyConflict

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)

    with pytest.raises(RouteIdempotencyConflict, match="idempotency"):
        registry.publish(
            publish_payload(spec_sha256="b" * 64),
            now=NOW + 1,
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"fencing_epoch": 6, "route_id": "123e4567-e89b-12d3-a456-426614174011", "idempotency_key": "route-publish-stale-epoch"},
        {"placement_version": 2, "route_id": "123e4567-e89b-12d3-a456-426614174012", "idempotency_key": "route-publish-stale-placement"},
        {"route_version": 4, "route_id": "123e4567-e89b-12d3-a456-426614174013", "idempotency_key": "route-publish-stale-route"},
        {"route_version": 5, "route_id": "123e4567-e89b-12d3-a456-426614174014", "idempotency_key": "route-publish-duplicate-version"},
    ],
)
def test_stale_or_ambiguous_route_publish_is_rejected(tmp_path, overrides):
    """验证过期 epoch、过期 placement/route 版本与重复版本号发布均被拒绝且不改动当前路由。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry, StaleRouteError

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)

    with pytest.raises(StaleRouteError):
        registry.publish(publish_payload(**overrides), now=NOW + 1)
    assert registry.current_route(WORKSPACE_ID).route_id == ROUTE_ID


def test_higher_route_atomically_fences_old_route_and_advances_watermark(tmp_path):
    """验证更高版本路由原子地围栏旧路由并推进水位，历史记录保留 revoked 与 active 两条。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)
    replacement_id = "123e4567-e89b-12d3-a456-426614174015"

    replacement = registry.publish(
        publish_payload(
            route_id=replacement_id,
            route_version=6,
            idempotency_key="route-publish-0002",
        ),
        now=NOW + 10,
    )

    assert replacement.route.route_id == replacement_id
    assert registry.current_route(WORKSPACE_ID) == replacement.route
    history = registry.route_history(WORKSPACE_ID)
    assert [(item.route_version, item.state) for item in history] == [
        (5, "revoked"),
        (6, "active"),
    ]
    connection = sqlite3.connect(database)
    try:
        watermark = connection.execute(
            """
            SELECT minimum_fencing_epoch, minimum_placement_version,
                   minimum_route_version
            FROM workspace_watermarks WHERE workspace_id = ?
            """,
            (WORKSPACE_ID,),
        ).fetchone()
        assert watermark == (7, 3, 6)
    finally:
        connection.close()


def test_higher_epoch_must_replace_lease_and_may_advance_placement(tmp_path):
    """验证更高 fencing epoch 的发布必须换租约，并可同时推进 placement 版本。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)
    new_lease = "123e4567-e89b-12d3-a456-426614174016"
    new_placement = "123e4567-e89b-12d3-a456-426614174017"

    result = registry.publish(
        publish_payload(
            route_id="123e4567-e89b-12d3-a456-426614174018",
            lease_id=new_lease,
            fencing_epoch=8,
            placement_id=new_placement,
            placement_version=4,
            route_version=6,
            idempotency_key="route-publish-epoch-0008",
        ),
        now=NOW + 20,
    )

    assert result.route.fencing_epoch == 8
    assert result.route.lease_id == new_lease
    assert result.route.placement_version == 4


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "host_instance_id": "123e4567-e89b-12d3-a456-426614174099",
            "route_id": "123e4567-e89b-12d3-a456-426614174021",
            "route_version": 6,
            "idempotency_key": "route-publish-host-instance-change",
        },
        {
            "spec_sha256": "b" * 64,
            "route_id": "123e4567-e89b-12d3-a456-426614174022",
            "route_version": 6,
            "idempotency_key": "route-publish-spec-change",
        },
    ],
)
def test_same_epoch_cannot_change_runtime_identity_or_spec(tmp_path, overrides):
    """验证同一 epoch 内不允许更换主机实例或改变 spec 摘要。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry, StaleRouteError

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)

    with pytest.raises(StaleRouteError):
        registry.publish(publish_payload(**overrides), now=NOW + 1)
    assert registry.current_route(WORKSPACE_ID).route_id == ROUTE_ID


def test_route_publish_timestamp_cannot_regress(tmp_path):
    """验证发布时间戳回退被拒绝，防止用旧时间覆盖新路由。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry, StaleRouteError

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)

    with pytest.raises(StaleRouteError, match="time"):
        registry.publish(
            publish_payload(
                route_id="123e4567-e89b-12d3-a456-426614174023",
                route_version=6,
                idempotency_key="route-publish-time-regression",
            ),
            now=NOW - 1,
        )


def test_revoke_is_immediate_idempotent_and_preserves_history(tmp_path):
    """验证撤销立即生效且幂等、历史保留撤销原因，撤销后不接受过期版本再发布。"""
    from workspace_runtime_gateway.routes import (
        GatewayRouteRegistry,
        RouteIdempotencyConflict,
        StaleRouteError,
    )

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)

    first = registry.revoke(revoke_payload(), now=NOW + 10)
    repeated = registry.revoke(revoke_payload(), now=NOW + 11)

    assert first.changed is True
    assert repeated.changed is False
    assert registry.current_route(WORKSPACE_ID) is None
    history = GatewayRouteRegistry(database).route_history(WORKSPACE_ID)
    assert len(history) == 1
    assert history[0].state == "revoked"
    assert history[0].revoke_reason == "agent_disconnected"

    with pytest.raises(RouteIdempotencyConflict, match="idempotency"):
        registry.revoke(
            revoke_payload(idempotency_key="route-revoke-other"), now=NOW + 12
        )
    with pytest.raises(StaleRouteError):
        registry.publish(
            publish_payload(
                route_id="123e4567-e89b-12d3-a456-426614174024",
                idempotency_key="route-publish-after-revoke-stale",
            ),
            now=NOW + 13,
        )


def test_route_revoke_timestamp_cannot_precede_publish(tmp_path):
    """验证撤销时间戳早于发布时间时被判过期，当前路由保持不变。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry, StaleRouteError

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")
    registry.publish(publish_payload(), now=NOW)

    with pytest.raises(StaleRouteError, match="time"):
        registry.revoke(revoke_payload(), now=NOW - 1)
    assert registry.current_route(WORKSPACE_ID).route_id == ROUTE_ID


def test_publish_transaction_failure_restores_old_active_route(tmp_path):
    """验证注入的插入失败让发布事务整体回滚，旧活动路由与水位保持不变。"""
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    database = tmp_path / "gateway.sqlite3"
    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            """
            CREATE TRIGGER fail_replacement_route
            BEFORE INSERT ON gateway_routes
            WHEN NEW.route_version = 6
            BEGIN
                SELECT RAISE(ABORT, 'injected route insert failure');
            END
            """
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        registry.publish(
            publish_payload(
                route_id="123e4567-e89b-12d3-a456-426614174019",
                route_version=6,
                idempotency_key="route-publish-failure",
            ),
            now=NOW + 10,
        )

    assert registry.current_route(WORKSPACE_ID).route_id == ROUTE_ID
    assert [(item.route_id, item.state) for item in registry.route_history(WORKSPACE_ID)] == [
        (ROUTE_ID, "active")
    ]
    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT minimum_route_version FROM workspace_watermarks WHERE workspace_id = ?",
            (WORKSPACE_ID,),
        ).fetchone()[0] == 5
    finally:
        connection.close()


def test_concurrent_initial_publish_has_exactly_one_winner(tmp_path):
    """验证并发首发只有一个胜者，其余全部判冲突，历史只留一条记录。"""
    from workspace_runtime_gateway.routes import (
        GatewayRouteRegistry,
        RouteConflict,
        StaleRouteError,
    )

    registry = GatewayRouteRegistry(tmp_path / "gateway.sqlite3")

    def publish(index: int) -> str:
        """执行一次发布并按结果返回 created 或 conflict 标记。"""
        try:
            registry.publish(
                publish_payload(
                    route_id=str(uuid.uuid4()),
                    idempotency_key=f"route-concurrent-{index:04d}",
                ),
                now=NOW,
            )
            return "created"
        except (RouteConflict, StaleRouteError):
            return "conflict"

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(publish, range(8)))

    assert outcomes.count("created") == 1
    assert outcomes.count("conflict") == 7
    assert len(registry.route_history(WORKSPACE_ID)) == 1


def test_session_exchange_and_resolution_require_exact_active_route(tmp_path):
    """验证会话兑换与解析都要求精确匹配的活动路由，路由升级或撤销后旧会话立即失效。"""
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from workspace_runtime_gateway.routes import GatewayRouteRegistry
    from workspace_runtime_gateway.security import GatewayTicketVerifier
    from workspace_runtime_gateway.store import GatewaySessionStore, SessionRejectedError

    database = tmp_path / "gateway.sqlite3"
    signing_key = MLDSA87PrivateKey.generate()
    issuer = GatewayTicketIssuer("route-key", signing_key)
    verifier = GatewayTicketVerifier(
        public_keys={"route-key": signing_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )
    store = GatewaySessionStore(database)

    def claims(**overrides: object) -> dict[str, object]:
        """返回一份字段完整的票据声明，允许按关键字覆盖以构造各类越权场景。"""
        payload: dict[str, object] = {
            "schema_version": 1,
            "aud": "resource-gateway",
            "iat": NOW,
            "nbf": NOW - 1,
            "exp": NOW + 59,
            "ticket_id": str(uuid.uuid4()),
            "nonce": f"nonce_{uuid.uuid4().hex}",
            "resource_id": WORKSPACE_ID,
            "user_id": 42,
            "lease_id": LEASE_ID,
            "fencing_epoch": 7,
            "placement_version": 3,
            "route_version": 5,
            "scopes": ["ide.connect"],
        }
        payload.update(overrides)
        return payload

    with pytest.raises(SessionRejectedError, match="active route"):
        store.exchange_ticket(
            issuer.issue(claims()),
            verifier=verifier,
            now=NOW,
            session_ttl_seconds=7200,
        )

    registry = GatewayRouteRegistry(database)
    registry.publish(publish_payload(), now=NOW)
    old_session = store.exchange_ticket(
        issuer.issue(claims()),
        verifier=verifier,
        now=NOW,
        session_ttl_seconds=7200,
    )
    assert store.resolve_session(old_session.token, now=NOW + 1).route_version == 5

    registry.publish(
        publish_payload(
            route_id="123e4567-e89b-12d3-a456-426614174020",
            route_version=6,
            idempotency_key="route-publish-session-upgrade",
        ),
        now=NOW + 2,
    )
    with pytest.raises(SessionRejectedError, match="stale"):
        store.resolve_session(old_session.token, now=NOW + 3)

    current_session = store.exchange_ticket(
        issuer.issue(claims(route_version=6)),
        verifier=verifier,
        now=NOW + 3,
        session_ttl_seconds=7200,
    )
    registry.revoke(
        revoke_payload(
            route_version=6,
            idempotency_key="route-revoke-session-upgrade",
        ),
        now=NOW + 4,
    )
    with pytest.raises(SessionRejectedError, match="stale|active route"):
        store.resolve_session(current_session.token, now=NOW + 5)


def test_gateway_route_registry_is_declared_in_security_matrix():
    """验证路由注册表已在安全矩阵中声明，且覆盖单活动路由、事务回滚与精确匹配。"""
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.gateway_route_registry"
    )
    coverage = " ".join(entry["must_cover"])
    assert "one active route" in coverage
    assert "transaction rollback" in coverage
    assert "exact active route" in coverage
