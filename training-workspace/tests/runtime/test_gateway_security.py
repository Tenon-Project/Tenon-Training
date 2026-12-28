"""网关票据与会话安全测试：声明校验、签名篡改拒绝、一次性兑换与库表 schema。"""
from __future__ import annotations

import base64
import json
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey


NOW = 1_752_355_200
WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"
TICKET_ID = "123e4567-e89b-12d3-a456-426614174009"


def ticket_claims(**overrides: object) -> dict[str, object]:
    """构造一份合法且类型严格的票据声明载荷。

    Args:
        **overrides: 需要覆盖默认字段的键值。

    Returns:
        票据声明字典。
    """
    payload: dict[str, object] = {
        "schema_version": 1,
        "aud": "resource-gateway",
        "iat": NOW,
        "nbf": NOW - 1,
        "exp": NOW + 59,
        "ticket_id": TICKET_ID,
        "nonce": "nonce_0123456789abcdef0123456789",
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


@pytest.fixture
def signing_key() -> MLDSA87PrivateKey:
    """生成一把用于签发与验证的 ML-DSA-87 私钥。"""
    return MLDSA87PrivateKey.generate()


@pytest.fixture
def issuer(signing_key: MLDSA87PrivateKey):
    """提供以固定 key id 绑定该私钥的票据签发器。"""
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer

    return GatewayTicketIssuer(key_id="key-2026-07", private_key=signing_key)


@pytest.fixture
def verifier(signing_key: MLDSA87PrivateKey):
    """提供只持有对应公钥的网关票据验证器。"""
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    return GatewayTicketVerifier(
        public_keys={"key-2026-07": signing_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )


def _payload_segment(token: str) -> dict[str, object]:
    """解出票据第三段的 JSON 载荷。

    Args:
        token: 以点号分隔的票据字符串。

    Returns:
        解码后的载荷字典。
    """
    encoded = token.split(".")[2]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    return json.loads(raw)


def _sign_unchecked(
    signing_key: MLDSA87PrivateKey,
    payload: dict[str, object],
    *,
    key_id: str = "key-2026-07",
) -> str:
    """绕过签发器直接按域分隔符规则签名任意载荷。

    Args:
        signing_key: 用于签名的私钥。
        payload: 待签名的载荷字典。
        key_id: 写入票据头部的密钥标识。

    Returns:
        四段式票据字符串。
    """
    from workspace_runtime_gateway.security import DOMAIN_SEPARATOR, TOKEN_VERSION

    encoded_payload = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("ascii")
    ).rstrip(b"=").decode("ascii")
    signing_input = DOMAIN_SEPARATOR + (
        f"{TOKEN_VERSION}.{key_id}.{encoded_payload}"
    ).encode("ascii")
    signature = base64.urlsafe_b64encode(signing_key.sign(signing_input)).rstrip(b"=").decode()
    return f"{TOKEN_VERSION}.{key_id}.{encoded_payload}.{signature}"


def _publish_session_route(
    database,
    *,
    lease_id: str = LEASE_ID,
    fencing_epoch: int = 7,
    placement_id: str = "123e4567-e89b-12d3-a456-426614174005",
    placement_version: int = 3,
    route_version: int = 5,
    route_id: str = "123e4567-e89b-12d3-a456-426614174010",
    idempotency_key: str = "route-publish-session-0001",
) -> None:
    """向路由注册表发布一条会话可用的工作区路由。

    Args:
        database: 网关 SQLite 数据库路径。
        lease_id: 租约标识。
        fencing_epoch: 围栏纪元。
        placement_id: 放置标识。
        placement_version: 放置版本号。
        route_version: 路由版本号。
        route_id: 路由标识。
        idempotency_key: 幂等键。
    """
    from workspace_runtime_gateway.routes import GatewayRouteRegistry

    host_id = "123e4567-e89b-12d3-a456-426614174004"
    GatewayRouteRegistry(database).publish(
        {
            "schema_version": 1,
            "route_id": route_id,
            "resource_id": WORKSPACE_ID,
            "host_id": host_id,
            "host_instance_id": "123e4567-e89b-12d3-a456-426614174008",
            "lease_id": lease_id,
            "fencing_epoch": fencing_epoch,
            "placement_id": placement_id,
            "placement_version": placement_version,
            "route_version": route_version,
            "spec_sha256": "a" * 64,
            "endpoint_ref": f"runtime-endpoint://{host_id}/{WORKSPACE_ID}",
            "transport": "reverse_tunnel",
            "idempotency_key": idempotency_key,
        },
        now=NOW,
    )


def test_ticket_round_trip_uses_strict_typed_claims(issuer, verifier):
    """验证票据往返后各声明字段类型严格一致，且令牌带版本与 key id 前缀。"""
    token = issuer.issue(ticket_claims())

    claims = verifier.verify(token, now=NOW)

    assert claims.resource_id == WORKSPACE_ID
    assert claims.user_id == 42
    assert claims.lease_id == LEASE_ID
    assert claims.fencing_epoch == 7
    assert claims.placement_version == 3
    assert claims.route_version == 5
    assert claims.scopes == ("ide.connect",)
    assert claims.to_dict() == ticket_claims()
    assert token.startswith("wrt2.key-2026-07.")


def test_gateway_verifier_contains_public_keys_only(signing_key):
    """验证验证器实例与模块源码都不持有或引用私钥与签发器。"""
    import inspect

    from workspace_runtime_gateway.security import GatewayTicketVerifier
    import workspace_runtime_gateway.security as gateway_security

    verifier = GatewayTicketVerifier(
        public_keys={"key-2026-07": signing_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )

    state = vars(verifier)
    assert "private_key" not in state
    assert all("private" not in name for name in state)
    assert signing_key not in state.values()
    source = inspect.getsource(gateway_security)
    assert "MLDSA87PrivateKey" not in source
    assert "GatewayTicketIssuer" not in source


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"aud": "another-gateway"}, "audience"),
        ({"iat": NOW + 10, "nbf": NOW + 10}, "not active"),
        ({"iat": NOW - 60, "nbf": NOW - 60, "exp": NOW - 1}, "expired"),
        ({"exp": NOW + 61}, "TTL"),
        ({"user_id": True}, "user_id"),
        ({"fencing_epoch": 0}, "fencing_epoch"),
        ({"resource_id": "not-a-uuid"}, "resource_id"),
        ({"nonce": "short"}, "nonce"),
        ({"scopes": ["ide.connect", "admin"]}, "scope"),
        ({"unexpected": "field"}, "unknown field"),
    ],
)
def test_ticket_rejects_invalid_or_unknown_claims(
    signing_key, verifier, override, message
):
    """验证参数化篡改的声明（受众、时间窗、TTL、类型、范围、未知字段）被拒绝。"""
    from workspace_runtime_gateway.security import TicketValidationError

    token = _sign_unchecked(signing_key, ticket_claims(**override))

    with pytest.raises(TicketValidationError, match=message):
        verifier.verify(token, now=NOW)


def test_ticket_rejects_tampering_wrong_key_and_unknown_key(issuer, verifier):
    """验证载荷篡改、错误公钥与未知 key id 三种情况均验证失败。"""
    from workspace_runtime_gateway.security import TicketValidationError

    token = issuer.issue(ticket_claims())
    parts = token.split(".")
    payload = _payload_segment(token)
    payload["user_id"] = 99
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ).rstrip(b"=").decode()
    tampered = ".".join([parts[0], parts[1], encoded, parts[3]])

    with pytest.raises(TicketValidationError, match="signature"):
        verifier.verify(tampered, now=NOW)

    other_key = MLDSA87PrivateKey.generate()
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    wrong_verifier = GatewayTicketVerifier(
        public_keys={"key-2026-07": other_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )
    with pytest.raises(TicketValidationError, match="signature"):
        wrong_verifier.verify(token, now=NOW)

    unknown_key_token = ".".join([parts[0], "missing-key", parts[2], parts[3]])
    with pytest.raises(TicketValidationError, match="unknown key"):
        verifier.verify(unknown_key_token, now=NOW)


def test_public_key_rotation_accepts_overlap_then_rejects_retired_key():
    """验证轮换重叠期新旧票据都可验证，旧 key 退出信任集后即拒绝。"""
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    old_key = MLDSA87PrivateKey.generate()
    new_key = MLDSA87PrivateKey.generate()
    old_token = GatewayTicketIssuer("old", old_key).issue(ticket_claims())
    new_token = GatewayTicketIssuer("new", new_key).issue(
        ticket_claims(ticket_id=str(uuid.uuid4()), nonce="nonce_new_0123456789abcdef012345")
    )
    overlap = GatewayTicketVerifier(
        public_keys={"old": old_key.public_key(), "new": new_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )

    assert overlap.verify(old_token, now=NOW).ticket_id == TICKET_ID
    assert overlap.verify(new_token, now=NOW).workspace_id == WORKSPACE_ID

    retired = GatewayTicketVerifier(
        public_keys={"new": new_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    )
    with pytest.raises(Exception, match="unknown key"):
        retired.verify(old_token, now=NOW)


def test_session_exchange_is_one_time_hash_only_and_persists_restart(
    tmp_path, issuer, verifier
):
    """验证票据只能兑换一次会话、令牌与 nonce 不落明文，且重启后仍可解析会话。"""
    from workspace_runtime_gateway.store import GatewaySessionStore, TicketReplayError

    database = tmp_path / "gateway.sqlite3"
    token = issuer.issue(ticket_claims())
    _publish_session_route(database)
    store = GatewaySessionStore(database)

    issued = store.exchange_ticket(token, verifier=verifier, now=NOW, session_ttl_seconds=7200)

    assert issued.token.startswith("wrs1_")
    assert issued.workspace_id == WORKSPACE_ID
    assert issued.expires_at == NOW + 7200
    assert store.resolve_session(issued.token, now=NOW + 1).lease_id == LEASE_ID
    with pytest.raises(TicketReplayError, match="already consumed"):
        store.exchange_ticket(token, verifier=verifier, now=NOW + 1, session_ttl_seconds=7200)

    reopened = GatewaySessionStore(database)
    assert reopened.resolve_session(issued.token, now=NOW + 2).fencing_epoch == 7
    with pytest.raises(TicketReplayError, match="already consumed"):
        reopened.exchange_ticket(token, verifier=verifier, now=NOW + 2, session_ttl_seconds=7200)

    database_bytes = database.read_bytes()
    assert token.encode() not in database_bytes
    assert issued.token.encode() not in database_bytes
    assert ticket_claims()["nonce"].encode() not in database_bytes


def test_concurrent_exchange_has_exactly_one_winner(tmp_path, issuer, verifier):
    """验证并发兑换同一票据时恰好一个成功，其余全部判为重放。"""
    from workspace_runtime_gateway.store import GatewaySessionStore, TicketReplayError

    store = GatewaySessionStore(tmp_path / "gateway.sqlite3")
    _publish_session_route(tmp_path / "gateway.sqlite3")
    token = issuer.issue(ticket_claims())

    def exchange() -> str:
        """执行一次兑换，重放时返回占位串以便统计。"""
        try:
            return store.exchange_ticket(
                token, verifier=verifier, now=NOW, session_ttl_seconds=7200
            ).token
        except TicketReplayError:
            return "replayed"

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: exchange(), range(8)))

    winners = [result for result in results if result != "replayed"]
    assert len(winners) == 1
    assert results.count("replayed") == 7


def test_expired_revoked_and_stale_sessions_fail_closed(tmp_path, issuer, verifier):
    """验证过期、水位前进后过期与工作区被撤销的会话一律失败关闭。"""
    from workspace_runtime_gateway.store import GatewaySessionStore, SessionRejectedError

    store = GatewaySessionStore(tmp_path / "gateway.sqlite3")
    _publish_session_route(tmp_path / "gateway.sqlite3")
    first = store.exchange_ticket(
        issuer.issue(ticket_claims()), verifier=verifier, now=NOW, session_ttl_seconds=10
    )
    with pytest.raises(SessionRejectedError, match="expired"):
        store.resolve_session(first.token, now=NOW + 11)

    second = store.exchange_ticket(
        issuer.issue(
            ticket_claims(
                ticket_id=str(uuid.uuid4()),
                nonce="nonce_second_0123456789abcdef0123",
            )
        ),
        verifier=verifier,
        now=NOW,
        session_ttl_seconds=7200,
    )
    store.advance_workspace_watermark(
        WORKSPACE_ID,
        minimum_fencing_epoch=8,
        minimum_placement_version=4,
        minimum_route_version=6,
        now=NOW + 2,
    )
    with pytest.raises(SessionRejectedError, match="stale"):
        store.resolve_session(second.token, now=NOW + 3)

    replacement_lease_id = "123e4567-e89b-12d3-a456-426614174016"
    _publish_session_route(
        tmp_path / "gateway.sqlite3",
        lease_id=replacement_lease_id,
        fencing_epoch=8,
        placement_id="123e4567-e89b-12d3-a456-426614174017",
        placement_version=4,
        route_version=6,
        route_id="123e4567-e89b-12d3-a456-426614174018",
        idempotency_key="route-publish-session-0002",
    )
    third_token = issuer.issue(
        ticket_claims(
            ticket_id=str(uuid.uuid4()),
            nonce="nonce_third_0123456789abcdef01234",
            lease_id=replacement_lease_id,
            fencing_epoch=8,
            placement_version=4,
            route_version=6,
        )
    )
    third = store.exchange_ticket(
        third_token, verifier=verifier, now=NOW, session_ttl_seconds=7200
    )
    store.revoke_workspace(WORKSPACE_ID, now=NOW + 4)
    with pytest.raises(SessionRejectedError, match="revoked"):
        store.resolve_session(third.token, now=NOW + 5)


def test_store_schema_never_has_plaintext_secret_columns(tmp_path):
    """验证票据与会话表不存在明文令牌/nonce 列，只存哈希列。"""
    from workspace_runtime_gateway.store import GatewaySessionStore

    database = tmp_path / "gateway.sqlite3"
    GatewaySessionStore(database)
    connection = sqlite3.connect(database)
    try:
        table_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"gateway_ticket_nonces", "gateway_sessions", "workspace_watermarks"} <= table_names
        for table in {"gateway_ticket_nonces", "gateway_sessions"}:
            columns = {
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            assert "token" not in columns
            assert "nonce" not in columns
            assert "ticket" not in columns
            assert any(column.endswith("_hash") for column in columns)
    finally:
        connection.close()


def test_future_store_schema_fails_closed_instead_of_downgrading(tmp_path):
    """验证遇到更高版本的库 schema 时拒绝打开且不做降级改写。"""
    from workspace_runtime_gateway.store import GatewaySessionStore, GatewayStoreSchemaError

    database = tmp_path / "gateway.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE schema_metadata(schema_name TEXT PRIMARY KEY, schema_version INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_metadata(schema_name, schema_version) VALUES (?, ?)",
            ("workspace_runtime_gateway", 99),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(GatewayStoreSchemaError, match="newer"):
        GatewaySessionStore(database)
    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT schema_version FROM schema_metadata WHERE schema_name = ?",
            ("workspace_runtime_gateway",),
        ).fetchone()[0] == 99
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert tables == {"schema_metadata"}
    finally:
        connection.close()


def test_version_one_store_is_upgraded_to_route_schema(tmp_path):
    """验证 v1 库被就地升级到路由 schema 并建出路由与隔离表。"""
    from workspace_runtime_gateway.store import GatewaySessionStore

    database = tmp_path / "gateway.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE schema_metadata(schema_name TEXT PRIMARY KEY, schema_version INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_metadata(schema_name, schema_version) VALUES (?, ?)",
            ("workspace_runtime_gateway", 1),
        )
        connection.commit()
    finally:
        connection.close()

    GatewaySessionStore(database)
    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT schema_version FROM schema_metadata WHERE schema_name = ?",
            ("workspace_runtime_gateway",),
        ).fetchone()[0] == 4
        assert connection.execute(
            "SELECT COUNT(*) FROM quarantined_host_instances"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'gateway_routes'"
        ).fetchone() == ("gateway_routes",)
    finally:
        connection.close()


def test_corrupt_persisted_session_scope_fails_closed(tmp_path, issuer, verifier):
    """验证库中被篡改的会话 scope 被判为损坏并拒绝解析。"""
    from workspace_runtime_gateway.store import GatewaySessionStore, SessionRejectedError

    database = tmp_path / "gateway.sqlite3"
    _publish_session_route(database)
    store = GatewaySessionStore(database)
    session = store.exchange_ticket(
        issuer.issue(ticket_claims()),
        verifier=verifier,
        now=NOW,
        session_ttl_seconds=7200,
    )
    connection = sqlite3.connect(database)
    try:
        connection.execute("UPDATE gateway_sessions SET scopes_json = '[\"admin\"]'")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(SessionRejectedError, match="corrupt"):
        store.resolve_session(session.token, now=NOW + 1)


def test_gateway_ticket_session_is_declared_in_security_matrix():
    """验证安全矩阵已声明网关票据会话的公钥校验、一次性与不落盘要求。"""
    from scripts.generate_security_matrix import security_matrix

    entry = next(
        item
        for item in security_matrix()
        if item["id"] == "runtime_control.gateway_ticket_session"
    )
    coverage = " ".join(entry["must_cover"])
    assert "public keys only" in coverage
    assert "one-time ticket nonce" in coverage
    assert "never persisted" in coverage
