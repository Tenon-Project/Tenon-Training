from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

from backend.services.extension_reconcile import WorkspaceExtensionReconcileService
from backend.exceptions import WorkspaceProtocolError


class _Repository:
    """扩展协调服务的测试仓储实现"""

    def __init__(self, descriptor, public_key: str):
        """初始化测试仓储，加载策略和安装配置"""
        self.policy = {"id": str(uuid4()), "state": "active", "extensions_json": [descriptor]}
        self.installation = {"id": str(uuid4()), "version_lock": 1, "state": "requested", "error_code": "", **descriptor}
        self.sources = ({
            "name": "internal", "state": "active",
            "artifact_prefix": "minio-object://training-workspace/extensions",
            "public_key_ref": "plugin-secret://training-workspace/extension-signing/internal",
        },)
        self.public_key = public_key
        self.updated: list[dict[str, object]] = []

    def get_policy(self, policy_id):
        return dict(self.policy) if policy_id == self.policy["id"] else None

    def list_policies(self):
        return (dict(self.policy),)

    def get_installation(self, installation_id):
        return dict(self.installation) if installation_id == self.installation["id"] else None

    def list_sources(self, *, active_only):
        assert active_only is True
        return self.sources

    def update_installation(self, installation_id, **kwargs):
        assert installation_id == self.installation["id"]
        self.updated.append(dict(kwargs))
        self.installation.update(kwargs)
        self.installation["version_lock"] += 1
        return dict(self.installation)


def _fixture():
    """构建扩展协调的测试夹具，生成签名归档和描述符"""
    private = MLDSA87PrivateKey.generate()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("extension/package.json", "{}")
    artifact = buffer.getvalue()
    descriptor = {
        "extension_id": "vendor.safe", "version": "1.2.3",
        "sha256": sha256(artifact).hexdigest(),
        "artifact_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix",
        "signature_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix.sig",
        "capabilities": ["chat"],
    }
    public_key = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return artifact, private.sign(artifact), descriptor, public_key


def test_worker_verifies_and_stages_policy_artifacts() -> None:
    """验证工作器验证并暂存策略制品"""
    artifact, signature, descriptor, public_key = _fixture()
    repository = _Repository(descriptor, public_key)
    objects = {
        "extensions/vendor.safe.vsix": artifact,
        "extensions/vendor.safe.vsix.sig": signature,
    }
    writes: dict[str, bytes] = {}
    service = WorkspaceExtensionReconcileService(
        repository,
        read=lambda key, **_kwargs: objects[key],
        write=lambda key, value, **_kwargs: writes.setdefault(key, value),
        resolve_secret=lambda namespace, key: public_key if (namespace, key) == ("extension-signing", "internal") else "",
    )

    assert service.reconcile({"policy_id": repository.policy["id"]}) == {
        "policy_id": repository.policy["id"], "state": "verified", "extensions": 1,
    }
    digest = descriptor["sha256"]
    assert writes[f"managed-extensions/internal/{digest}.vsix"] == artifact
    assert writes[f"managed-extensions/internal/{digest}.sig"] == signature


def test_worker_marks_installation_failed_without_staging_tampered_artifact() -> None:
    """验证工作器标记篡改制品的安装失败且不暂存"""
    artifact, signature, descriptor, public_key = _fixture()
    repository = _Repository(descriptor, public_key)
    writes: dict[str, bytes] = {}
    service = WorkspaceExtensionReconcileService(
        repository,
        read=lambda key, **_kwargs: (b"tampered" if key.endswith(".vsix") else signature),
        write=lambda key, value, **_kwargs: writes.setdefault(key, value),
        resolve_secret=lambda _namespace, _key: public_key,
    )

    with pytest.raises(WorkspaceProtocolError, match="digest"):
        service.reconcile({"installation_id": repository.installation["id"]})
    assert writes == {}
    assert repository.updated == [{
        "state": "failed", "error_code": "verification_failed", "applied_at": None,
        "expected_version": 1,
    }]


def test_worker_rejects_a_user_installation_denied_by_policy() -> None:
    """验证工作器拒绝被策略拒绝的用户安装"""
    _artifact, _signature, descriptor, public_key = _fixture()
    repository = _Repository(descriptor, public_key)
    repository.policy["extensions_json"] = [{**descriptor, "mode": "deny"}]
    writes: dict[str, bytes] = {}
    service = WorkspaceExtensionReconcileService(
        repository,
        read=lambda *_args, **_kwargs: b"unexpected",
        write=lambda key, value, **_kwargs: writes.setdefault(key, value),
        resolve_secret=lambda *_args: public_key,
    )

    with pytest.raises(WorkspaceProtocolError, match="denied"):
        service.reconcile({"installation_id": repository.installation["id"]})
    assert writes == {}
    assert repository.installation["state"] == "failed"
    assert repository.installation["error_code"] == "policy_denied"


def test_worker_application_receipt_converges_pending_restart_to_applied() -> None:
    """验证工作器应用回执将待重启收敛到已应用状态"""
    artifact, signature, descriptor, public_key = _fixture()
    repository = _Repository(descriptor, public_key)
    objects = {
        "extensions/vendor.safe.vsix": artifact,
        "extensions/vendor.safe.vsix.sig": signature,
    }
    service = WorkspaceExtensionReconcileService(
        repository,
        read=lambda key, **_kwargs: objects[key],
        write=lambda *_args, **_kwargs: None,
        resolve_secret=lambda *_args: public_key,
        now=lambda: datetime(2026, 8, 9, tzinfo=timezone.utc),
    )
    pending = service.reconcile({"installation_id": repository.installation["id"]})
    assert pending["state"] == "pending_restart"

    receipt = {
        "schema_version": 1, "state": "applied", "manifest_revision": 4,
        "applied_at": "2026-08-09T00:00:00+00:00",
        "extensions": [{
            "extension_id": descriptor["extension_id"], "version": descriptor["version"],
            "sha256": descriptor["sha256"], "installation_id": repository.installation["id"],
        }],
    }
    applied = service.reconcile({"receipt": receipt})
    assert applied == {"state": "applied", "manifest_revision": 4, "installations": 1}
    assert repository.installation["state"] == "applied"
    assert repository.installation["applied_at"] == datetime(2026, 8, 9, tzinfo=timezone.utc)


@pytest.mark.parametrize("member", ["../escape", "/absolute", "extension\\escape"])
def test_worker_rejects_signed_vsix_with_unsafe_member_paths(member: str) -> None:
    """验证工作器拒绝签名 VSIX 中的不安全成员路径"""
    artifact, _signature, descriptor, public_key = _fixture()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(member, "unsafe")
    malicious = buffer.getvalue()
    descriptor = {**descriptor, "sha256": sha256(malicious).hexdigest()}
    private = MLDSA87PrivateKey.generate()
    repository = _Repository(descriptor, private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8"))
    objects = {
        "extensions/vendor.safe.vsix": malicious,
        "extensions/vendor.safe.vsix.sig": private.sign(malicious),
    }
    service = WorkspaceExtensionReconcileService(
        repository,
        read=lambda key, **_kwargs: objects[key], write=lambda *_args, **_kwargs: None,
        resolve_secret=lambda _namespace, _key: repository.public_key,
    )

    with pytest.raises(WorkspaceProtocolError, match="VSIX"):
        service.reconcile({"policy_id": repository.policy["id"]})
