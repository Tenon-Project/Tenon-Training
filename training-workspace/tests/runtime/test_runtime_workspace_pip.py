from __future__ import annotations

import base64
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from src.apps.core.runtime_control.control_plane import RuntimeControlService
from src.apps.core.runtime_control.models import RuntimeLease, RuntimeLeaseState
from src.apps.package_proxy.models import PipSession, SourceGroup
from src.apps.package_proxy.services import sessions
from src.apps.core.runtime_control.tests.test_runtime_control_plane import FakeGateway, _runtime_inventory
from src.apps.core.runtime_control.tests.support import runtime_spec_payload
from src.apps.plugin.models import PluginRuntimePackageGrant


@pytest.fixture(autouse=True)
def _real_seeded_runtime_package_owner(db):
    from src.apps.plugin.tests.host_grant_policy_support import install_test_policy
    PluginRuntimePackageGrant.objects.all().delete()
    install_test_policy(package=[{"owner_plugin_id": "training-workspace"}])
    assert list(PluginRuntimePackageGrant.objects.values_list("owner_plugin_id",flat=True))==["training-workspace"]



@pytest.mark.django_db(transaction=True)
def test_workspace_pip_credential_is_bound_to_active_runtime_lease():
    group = SourceGroup.objects.create(group_id="workspace-public", name="workspace-public", index_hosts=[],
                                       file_hosts=[], enabled=True, is_default=True)
    pool, _ = _runtime_inventory()
    gateway = FakeGateway()
    service = RuntimeControlService(gateway_client=gateway)
    request_id = str(uuid.uuid4())
    ref = "resource-secret://package-proxy/" + request_id
    spec = runtime_spec_payload(secret_files=[{"secret_ref": ref,
        "mount_path": "/run/secrets/workspace-pip-netrc", "mode": 0o400}],
        environment={"SM_PANEL_PUBLIC_URL": "https://panel.example.com"})
    spec["resources"]["max_runtime_seconds"] = 7 * 24 * 3600
    args = dict(owner_plugin_id="training-workspace", pool_id=str(pool.id), request_id=request_id,
                idempotency_key="workspace-pip-session", spec_value=spec,
                resolve_secret=lambda ref: pytest.fail("No plugin secret resolver for central pip"))
    first = service.start(**args)
    assert service.start(**args) == first
    assert len(gateway.starts) == 1
    credential = base64.b64decode(gateway.starts[0]["secret_values_base64"][ref]).decode()
    assert credential.startswith("machine panel.example.com login pip password ")
    token = credential.split()[-1]
    row = PipSession.objects.get()
    assert token not in row.token_digest and row.group == group and row.project_id == ""
    assert row.expires_at == RuntimeLease.objects.get(pk=first.lease_id).issued_at + timedelta(days=7)
    assert sessions.check_session(token, "files") is not None
    assert sessions.check_session(token, "index") is not None
    # Removing only the host owner grant invalidates a warm cached session.
    PluginRuntimePackageGrant.objects.filter(owner_plugin_id=row.plugin_id).delete()
    assert sessions.check_session(token, "index") is None
    assert sessions.check_session(token, "files") is None
    PluginRuntimePackageGrant.objects.create(owner_plugin_id=row.plugin_id)
    assert sessions.check_session(token, "index") is not None
    assert sessions.check_session(token, "admin") is None
    assert not sessions.renew_session(token)
    # cache loss and lease renewal do not silently break the session.
    cache.delete("pip_session:lease:" + row.token_digest)
    RuntimeLease.objects.filter(pk=first.lease_id).update(expires_at=timezone.now()+timedelta(minutes=10))
    assert sessions.check_session(token, "index") is not None
    now = timezone.now()
    RuntimeLease.objects.filter(pk=first.lease_id).update(renewed_at=now-timedelta(minutes=2), expires_at=now-timedelta(seconds=1))
    assert sessions.check_session(token, "index") is None
    RuntimeLease.objects.filter(pk=first.lease_id).update(renewed_at=now, expires_at=now+timedelta(minutes=3))
    assert sessions.check_session(token, "index") is not None
    RuntimeLease.objects.filter(pk=first.lease_id).update(state=RuntimeLeaseState.REVOKING)
    assert sessions.check_session(token, "index") is None
    assert sessions.check_session(token, "files") is None
    assert sessions.revoke_session(row.task_id) == 1
    RuntimeLease.objects.filter(pk=first.lease_id).update(state=RuntimeLeaseState.ACTIVE)
    assert sessions.check_session(token, "index") is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["SM_WORKSPACE_ENV_PREVIEW", "SM_WORKSPACE_RECOVERY_LIMIT_BYTES"])
def test_workspace_pip_credential_rejected_in_restricted_mode(mode):
    pool, _ = _runtime_inventory()
    gateway = FakeGateway()
    service = RuntimeControlService(gateway_client=gateway)
    request_id = str(uuid.uuid4())
    spec = runtime_spec_payload(secret_files=[{"secret_ref": "resource-secret://package-proxy/" + request_id,
        "mount_path": "/run/secrets/workspace-pip-netrc", "mode": 0o400}],
        environment={"SM_PANEL_PUBLIC_URL": "https://panel.example.com"}, plugin_environment={mode: "1"})
    with pytest.raises(ValueError, match="Invalid workspace pip runtime binding"):
        service.start(owner_plugin_id="training-workspace", pool_id=str(pool.id), request_id=request_id,
                      idempotency_key="restricted-runtime-pip", spec_value=spec, resolve_secret=lambda _: b"secret")
    assert not gateway.starts and not PipSession.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_other_runtime_cannot_self_issue_a_package_proxy_credential():
    pool, _ = _runtime_inventory()
    gateway = FakeGateway()
    service = RuntimeControlService(gateway_client=gateway)
    request_id = str(uuid.uuid4())
    spec = runtime_spec_payload(secret_files=[{"secret_ref": "resource-secret://package-proxy/" + request_id,
        "mount_path": "/run/secrets/workspace-pip-netrc", "mode": 0o400}],
        environment={"SM_PANEL_PUBLIC_URL": "https://panel.example.com"})
    with pytest.raises(ValueError, match="Invalid workspace pip runtime binding"):
        service.start(owner_plugin_id="unapproved-runtime", pool_id=str(pool.id), request_id=request_id,
                      idempotency_key="foreign-runtime-pip", spec_value=spec, resolve_secret=lambda _: b"secret")
    assert not gateway.starts and not PipSession.objects.exists()
