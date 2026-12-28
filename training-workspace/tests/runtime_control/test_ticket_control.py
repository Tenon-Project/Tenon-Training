"""运行时票据控制面测试：租约权威性、宿主信息隔离与私钥加载校验。"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key

from .support import (
    FakeGateway,
    create_runtime_inventory,
    runtime_spec_payload,
)


@pytest.mark.django_db(transaction=True)
def test_ticket_control_uses_authoritative_active_lease_and_exposes_no_host():
    """验证票据绑定权威活跃租约、不泄漏宿主信息，并拒绝越权与过期签发。"""
    from django.utils import timezone

    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from src.apps.core.runtime_control.ticket_control import RuntimeTicketService
    from workspace_runtime_gateway.security import GatewayTicketVerifier

    now = timezone.now().replace(microsecond=0)
    clock = [now]
    pool, _host = create_runtime_inventory()
    binding = RuntimeControlService(
        gateway_client=FakeGateway(),
        clock=lambda: clock[0],
    ).start(
        owner_plugin_id="consumer-plugin",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key="ticket-control-start-0001",
        spec_value=runtime_spec_payload(),
        resolve_secret=lambda ref: pytest.fail(f"unexpected secret {ref}"),
    )
    from src.apps.core.runtime_control.models import RuntimeLease

    lease = RuntimeLease.objects.get(id=binding.lease_id)
    lease.expires_at = now + timedelta(seconds=30)
    lease.save(update_fields=["expires_at", "updated_at"])
    private_key = MLDSA87PrivateKey.generate()
    result = RuntimeTicketService(
        issuer=GatewayTicketIssuer("runtime-key-1", private_key),
        clock=lambda: clock[0],
    ).issue(
        owner_plugin_id="consumer-plugin",
        resource_id=binding.resource_id,
        user_id=42,
        scopes=("ide.connect",),
    )

    assert set(result) == {"ticket", "resource_id", "expires_at"}
    assert "host" not in repr(result)
    claims = GatewayTicketVerifier(
        public_keys={"runtime-key-1": private_key.public_key()},
        audience="resource-gateway",
        max_ttl_seconds=60,
    ).verify(result["ticket"], now=int(now.timestamp()))
    assert claims.resource_id == binding.resource_id
    assert claims.user_id == 42
    assert claims.lease_id == binding.lease_id
    assert claims.fencing_epoch == binding.fencing_epoch
    assert claims.exp == int(lease.expires_at.timestamp())
    assert result["expires_at"] == int(lease.expires_at.timestamp())

    with pytest.raises(PermissionError, match="owner"):
        RuntimeTicketService(
            issuer=GatewayTicketIssuer("runtime-key-1", private_key),
            clock=lambda: clock[0],
        ).issue(
            owner_plugin_id="attacker-plugin",
            resource_id=binding.resource_id,
            user_id=42,
            scopes=("ide.connect",),
        )

    clock[0] = now + timedelta(seconds=181)
    with pytest.raises(RuntimeError, match="active"):
        RuntimeTicketService(
            issuer=GatewayTicketIssuer("runtime-key-1", private_key),
            clock=lambda: clock[0],
        ).issue(
            owner_plugin_id="consumer-plugin",
            resource_id=binding.resource_id,
            user_id=42,
            scopes=("ide.connect",),
        )


def test_ticket_private_key_loader_accepts_only_regular_mldsa87_pem(tmp_path):
    """验证票据私钥加载只接受普通文件形式的 ML-DSA-87 PEM。"""
    from src.apps.core.runtime_control.ticket_control import load_ticket_private_key

    private_key = MLDSA87PrivateKey.generate()
    key_path = tmp_path / "ticket-private-key.pem"
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    loaded = load_ticket_private_key(key_path)
    assert loaded.private_bytes_raw() == private_key.private_bytes_raw()

    symlink = tmp_path / "ticket-private-key-link.pem"
    symlink.symlink_to(key_path)
    with pytest.raises(ValueError, match="regular file"):
        load_ticket_private_key(symlink)

    rsa_path = tmp_path / "rsa-private-key.pem"
    rsa_path.write_bytes(
        generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    with pytest.raises(ValueError, match="must be ML-DSA-87"):
        load_ticket_private_key(rsa_path)
