"""V3 Gang 会合密钥回归：单次申领、冲突恢复与删除的精确比对。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginConflictError


pytestmark = pytest.mark.unit


_NOW = datetime(2026, 7, 17, 4, 0, tzinfo=timezone.utc)


class _SecretHost:
    """模拟宿主密钥申领/解析/删除三接口的内存替身。"""

    def __init__(self) -> None:
        """初始化申领存储与各接口调用记录。"""
        self.claims: dict[tuple[str, str], dict[str, object]] = {}
        self.claim_calls: list[tuple[object, ...]] = []
        self.resolve_calls: list[tuple[str, str]] = []
        self.delete_calls: list[tuple[str, str, str, str, int]] = []

    def host_claim_secret(self, namespace, key, value, claim_token, **kwargs):
        """申领密钥：同值同令牌重复申领视为回放，否则冲突。"""
        self.claim_calls.append((namespace, key, value, claim_token, kwargs))
        identity = (namespace, key)
        existing = self.claims.get(identity)
        if existing is not None:
            if (
                existing["value"] == value
                and existing["claim_token"] == claim_token
                and existing["metadata"] == kwargs["metadata"]
                and existing["expires_at"] == kwargs["expires_at"]
                and existing["revoked"] is False
            ):
                created = False
            else:
                raise PluginConflictError("occupied")
        else:
            existing = {
                "value": value,
                "claim_token": claim_token,
                "claim_id": str(uuid4()),
                "claim_generation": 1,
                "metadata": dict(kwargs["metadata"]),
                "expires_at": kwargs["expires_at"],
                "revoked": False,
            }
            self.claims[identity] = existing
            created = True
        return {
            "plugin_id": "training-core",
            "namespace": namespace,
            "key": key,
            "secret_ref": f"plugin-secret://training-core/{namespace}/{key}",
            "key_version": 1,
            "masked_value": "abc***def",
            "metadata": dict(existing["metadata"]),
            "expires_at": existing["expires_at"].isoformat(),
            "revoked": bool(existing["revoked"]),
            "claim_token": claim_token,
            "claim_id": existing["claim_id"],
            "claim_generation": existing["claim_generation"],
            "created": created,
        }

    def host_resolve_secret(self, namespace, key):
        """解析已申领密钥，已撤销时抛 KeyError。"""
        self.resolve_calls.append((namespace, key))
        existing = self.claims[(namespace, key)]
        if existing["revoked"]:
            raise KeyError("revoked")
        return SimpleNamespace(
            plugin_id="training-core",
            namespace=namespace,
            key=key,
            secret_ref=f"plugin-secret://training-core/{namespace}/{key}",
            value=existing["value"],
            key_version=1,
            claim_token=existing["claim_token"],
            claim_id=existing["claim_id"],
            claim_generation=existing["claim_generation"],
        )

    def host_delete_claimed_secret(
        self,
        namespace,
        key,
        claim_token,
        claim_id,
        claim_generation,
    ):
        """按令牌、claim_id 与代号精确比对后撤销密钥；不匹配视为过期。"""
        self.delete_calls.append((namespace, key, claim_token, claim_id, claim_generation))
        existing = self.claims.get((namespace, key))
        if (
            existing is None
            or existing["claim_token"] != claim_token
            or existing["claim_id"] != claim_id
            or existing["claim_generation"] != claim_generation
        ):
            return {"deleted": False, "replayed": False, "stale": True}
        if existing["revoked"]:
            return {"deleted": False, "replayed": True, "stale": False}
        existing["revoked"] = True
        return {"deleted": True, "replayed": False, "stale": False}


def _ensure(host: _SecretHost, *, gang_id: str, root_job_id: str):
    """以固定时间窗为指定 gang 申领会合密钥。"""
    from backend.scheduler.services.rendezvous_secret_v3 import ensure_gang_rendezvous_secret

    return ensure_gang_rendezvous_secret(
        host,
        gang_id=gang_id,
        root_job_id=root_job_id,
        now=_NOW,
        expires_at=_NOW + timedelta(hours=2),
    )


def test_v3_gang_secret_claims_once_and_rebuilds_without_plaintext_repr():
    """密钥只申领一次，且 repr 不泄漏明文值与申领凭据。"""
    host = _SecretHost()
    gang_id = str(uuid4())
    root_job_id = str(uuid4())

    material = _ensure(host, gang_id=gang_id, root_job_id=root_job_id)

    assert material.created is True
    assert len(material.value) == 64
    assert material.value not in repr(material)
    assert material.claim_token not in repr(material)
    assert material.claim_id not in repr(material)
    assert "claim_token=" not in repr(material)
    assert "claim_id=" not in repr(material)
    assert "claim_generation=" not in repr(material)
    assert material.secret_ref == (
        f"plugin-secret://training-core/gang-rendezvous/{gang_id}"
    )
    assert host.claim_calls[0][4]["metadata"] == {
        "gang_id": gang_id,
        "root_job_id": root_job_id,
        "purpose": "ddp-rendezvous",
    }


def test_v3_gang_secret_new_process_resolves_persisted_winner_after_conflict():
    """冲突后新进程能解析出既有胜者的同一密钥，不再新建。"""
    from backend.scheduler.services.rendezvous_secret_v3 import resolve_gang_rendezvous_secret

    host = _SecretHost()
    gang_id = str(uuid4())
    root_job_id = str(uuid4())
    first = _ensure(host, gang_id=gang_id, root_job_id=root_job_id)

    replay = _ensure(host, gang_id=gang_id, root_job_id=root_job_id)
    recovered = resolve_gang_rendezvous_secret(host, gang_id=gang_id)

    assert replay.created is False
    assert recovered.created is False
    assert replay.value == recovered.value == first.value
    assert len(host.resolve_calls) == 2


def test_v3_gang_secret_compare_delete_is_exact_and_replay_safe():
    """删除要求令牌与代号完全匹配，重复删除只标记回放。"""
    from backend.scheduler.services.rendezvous_secret_v3 import delete_gang_rendezvous_secret

    host = _SecretHost()
    gang_id = str(uuid4())
    root_job_id = str(uuid4())
    material = _ensure(host, gang_id=gang_id, root_job_id=root_job_id)

    stale_host = _SecretHost()
    stale_host.claims = host.claims
    stale_host.claims[("gang-rendezvous", gang_id)]["claim_token"] = "0" * 64
    stale = delete_gang_rendezvous_secret(
        stale_host,
        gang_id=gang_id,
        claim_id=material.claim_id,
        claim_generation=material.claim_generation,
    )
    assert (stale.deleted, stale.replayed, stale.stale) == (False, False, True)
    stale_host.claims[("gang-rendezvous", gang_id)]["claim_token"] = material.claim_token

    deleted = delete_gang_rendezvous_secret(
        host,
        gang_id=gang_id,
        claim_id=material.claim_id,
        claim_generation=material.claim_generation,
    )
    replayed = delete_gang_rendezvous_secret(
        host,
        gang_id=gang_id,
        claim_id=material.claim_id,
        claim_generation=material.claim_generation,
    )

    assert (deleted.deleted, deleted.replayed, deleted.stale) == (True, False, False)
    assert (replayed.deleted, replayed.replayed, replayed.stale) == (False, True, False)


@pytest.mark.parametrize(
    "change",
    (
        {"plugin_id": "other-plugin"},
        {"key_version": True},
        {"revoked": True},
        {"created": 1},
        {"metadata": {}},
        {"claim_token": "0" * 64},
        {"claim_id": "0" * 32},
        {"claim_generation": True},
    ),
)
def test_v3_gang_secret_rejects_forged_claim_payload(change):
    """申领响应被篡改关键字段时拒绝接受。"""
    host = _SecretHost()
    original = host.host_claim_secret

    def forged(*args, **kwargs):
        """在真实响应上注入指定篡改字段。"""
        payload = original(*args, **kwargs)
        payload.update(change)
        return payload

    host.host_claim_secret = forged

    with pytest.raises(ValueError, match="响应事实"):
        _ensure(host, gang_id=str(uuid4()), root_job_id=str(uuid4()))


def test_v3_gang_secret_rejects_forged_resolve_payload():
    """解析响应中的非法密钥值被拒绝。"""
    from backend.scheduler.services.rendezvous_secret_v3 import resolve_gang_rendezvous_secret

    host = _SecretHost()
    gang_id = str(uuid4())
    first = _ensure(host, gang_id=gang_id, root_job_id=str(uuid4()))
    original = host.host_resolve_secret
    host.host_resolve_secret = lambda namespace, key: SimpleNamespace(
        plugin_id="training-core",
        namespace=namespace,
        key=key,
        secret_ref=first.secret_ref,
        value="not-hex",
        key_version=1,
        claim_token=first.claim_token,
        claim_id=first.claim_id,
        claim_generation=first.claim_generation,
    )

    with pytest.raises(ValueError, match="响应事实"):
        resolve_gang_rendezvous_secret(host, gang_id=gang_id)
    host.host_resolve_secret = original


@pytest.mark.parametrize(
    ("now", "expires_at"),
    (
        (_NOW, _NOW),
        (_NOW, _NOW + timedelta(days=7, microseconds=1)),
        (_NOW.replace(tzinfo=None), _NOW + timedelta(hours=1)),
    ),
)
def test_v3_gang_secret_rejects_invalid_lifetime(now, expires_at):
    """过期时间不晚于当前或超出上限、以及缺少时区的输入被拒绝。"""
    from backend.scheduler.services.rendezvous_secret_v3 import ensure_gang_rendezvous_secret

    with pytest.raises(ValueError):
        ensure_gang_rendezvous_secret(
            _SecretHost(),
            gang_id=str(uuid4()),
            root_job_id=str(uuid4()),
            now=now,
            expires_at=expires_at,
        )
