from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest


HOST_ID = "123e4567-e89b-12d3-a456-426614174060"
INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174061"
AGENT_DIGEST = "sha256:" + "a" * 64
ROTATED_DIGEST = "sha256:" + "c" * 64
IMAGE_DIGEST = "sha256:" + "b" * 64


@pytest.fixture
def runtime_config(tmp_path, monkeypatch):
    from src.apps.core.runtime_control.panel_local import PanelLocalRuntimeBootstrapConfig

    plugin = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(plugin))
    from bootstrap_secrets import bootstrap

    def create(name: str, agent_digest: str = AGENT_DIGEST):
        target = tmp_path / name
        bootstrap(
            output_dir=target, host_id=HOST_ID, host_instance_id=INSTANCE_ID,
            gateway_server_name="resource-gateway.internal", agent_digest=agent_digest,
            image_digest=IMAGE_DIGEST, image_reference=f"registry.internal/code-server@{IMAGE_DIGEST}",
            ticket_key_id="runtime-key-1",
        )
        return PanelLocalRuntimeBootstrapConfig(
            ca_certificate_file=target / "ca.pem", agent_certificate_file=target / "agent.pem",
            trusted_hosts_file=target / "trusted-hosts.json", image_catalog_file=target / "image-catalog.json",
            host_id=HOST_ID, host_instance_id=INSTANCE_ID, architecture="x86_64",
            agent_version="1.0.0", agent_digest=agent_digest,
            allowed_agent_digests=frozenset({AGENT_DIGEST, ROTATED_DIGEST}),
            display_name="Panel Local Runtime", pool_name="Panel Local",
            cpu_capacity_millicores=8000, memory_capacity_bytes=16 * 1024**3,
            disk_capacity_bytes=200 * 1024**3, max_running=8, max_starting=2,
        )

    return create


def _payload(host, report, time, **overrides):
    payload = {
        "schema_version": 1, "host_id": str(host.id), "host_instance_id": str(host.host_instance_id),
        "agent_version": host.agent_version, "agent_digest": host.agent_digest,
        "certificate_fingerprint_sha256": host.client_cert_sha256,
        "certificate_serial": host.certificate_serial, "observed_at": int(time.timestamp()),
        "capability": report,
    }
    payload.update(overrides)
    return payload


def _heartbeat(host, report, time, **overrides):
    from src.apps.core.runtime_control.heartbeat import RuntimeHostHeartbeatService

    return RuntimeHostHeartbeatService(clock=lambda: time).touch(_payload(host, report, time, **overrides))


def _signed_heartbeat_request(host, report, time, monkeypatch):
    from django.test import RequestFactory
    from src.apps.core.runtime_control import views
    from src.apps.core.runtime_control.heartbeat import RuntimeHostHeartbeatService

    secret = b"isolated-test-only-runtime-heartbeat-secret"
    path = "/_internal/runtime/hosts/heartbeat"
    timestamp = int(time.timestamp())
    nonce = uuid.uuid4().hex
    payload = json.dumps(_payload(host, report, time), separators=(",", ":"), sort_keys=True).encode()
    canonical = f"v1\nPOST\n{path}\n{timestamp}\n{nonce}\n{hashlib.sha256(payload).hexdigest()}".encode()
    signature = hmac.new(secret, canonical, hashlib.sha256).hexdigest()
    monkeypatch.setattr(views, "load_control_secret", lambda _file: secret)
    monkeypatch.setattr(views, "time", SimpleNamespace(time=lambda: timestamp))
    monkeypatch.setattr(views, "RuntimeHostHeartbeatService", lambda: RuntimeHostHeartbeatService(clock=lambda: time))

    def send(*, valid: bool = True):
        request = RequestFactory().post(
            path, data=payload, content_type="application/json",
            HTTP_X_SM_CONTROL_TIMESTAMP=str(timestamp), HTTP_X_SM_CONTROL_NONCE=nonce,
            HTTP_X_SM_CONTROL_SIGNATURE=signature if valid else "0" * 64,
        )
        return views.runtime_host_heartbeat(request)

    return send


def _boot_and_attest(config):
    from src.apps.core.runtime_control.models import RuntimeHost, RuntimePool
    from src.apps.core.runtime_control.panel_local import PanelLocalRuntimeBootstrapService

    now = dt.datetime.now(dt.UTC)
    result = PanelLocalRuntimeBootstrapService(clock=lambda: now).sync(config)
    host = RuntimeHost.objects.get(pk=result["host_id"])
    pool = RuntimePool.objects.get(pk=result["pool_id"])
    report = {
        **host.capabilities, "challenge": "challenge-live-0123456789abcdef0123456789abcdef",
        "reported_at": int(now.timestamp()), "disk_hard_quota": True, "inode_quota": False,
        "storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes",
    }
    assert _heartbeat(host, report, now) == {"accepted": True}
    host.refresh_from_db()
    return now, host, pool, report


def _eligible(pool, time):
    from src.apps.core.runtime_control.registry import OrmRuntimeHostProvider, RuntimePlacementRequirement

    return OrmRuntimeHostProvider().eligible_hosts(
        pool=pool, now=time,
        requirement=RuntimePlacementRequirement(
            resource_id=str(uuid.uuid4()), image_digest=IMAGE_DIGEST, architecture="x86_64",
            storage_mode="node_local", cpu_millicores=1000,
            memory_bytes=2 * 1024**3, disk_bytes=10 * 1024**3,
        ),
    )


@pytest.mark.django_db(transaction=True)
def test_cold_panel_boot_preserves_expired_attestation_without_forging_liveness(runtime_config, monkeypatch):
    from src.apps.core.runtime_control.panel_local import PanelLocalRuntimeBootstrapService

    config = runtime_config("original")
    now, host, pool, report = _boot_and_attest(config)
    proof_epoch, expiry, last_seen = host.capability_verified_at, host.probe_expires_at, host.last_seen_at
    assert _eligible(pool, now)

    later = now + dt.timedelta(minutes=5)
    assert expiry < later
    assert not _eligible(pool, later)
    service = PanelLocalRuntimeBootstrapService(clock=lambda: later)
    assert service.sync(config)["rotated_agent"] is False
    service.sync(config)
    host.refresh_from_db()
    assert host.capabilities == report
    assert host.capability_verified_at == proof_epoch
    assert host.probe_expires_at == expiry
    assert host.last_seen_at == last_seen
    assert not _eligible(pool, later)

    # No different stale report, wrong certificate, or replayed heartbeat can
    # re-establish liveness. Only today's HMAC-authenticated Gateway heartbeat
    # carrying the exact existing challenge-bound proof may do so.
    for alternate, kwargs in (
        ({**report, "challenge": "changed-stale-0123456789abcdef0123456789abcdef"}, {}),
        (report, {"certificate_fingerprint_sha256": "c" * 64}),
        (report, {"certificate_serial": "314159"}),
        (report, {"observed_at": int(now.timestamp())}),
    ):
        with pytest.raises(ValueError):
            _heartbeat(host, alternate, later, **kwargs)
        host.refresh_from_db()
        assert host.probe_expires_at == expiry
        assert not _eligible(pool, later)

    send = _signed_heartbeat_request(host, report, later, monkeypatch)
    assert send(valid=False).status_code == 403
    host.refresh_from_db()
    assert host.probe_expires_at == expiry
    assert not _eligible(pool, later)
    accepted = send()
    assert accepted.status_code == 200
    assert json.loads(accepted.content) == {"ok": True, "data": {"accepted": True}}
    host.refresh_from_db()
    assert host.capabilities == report
    assert host.capability_verified_at == proof_epoch
    assert host.probe_expires_at == later + dt.timedelta(seconds=90)
    assert host.last_seen_at == later
    assert _eligible(pool, later)
    assert send().status_code == 409  # identical signed request nonce replay


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("rotate_agent", [False, True])
def test_identity_rotation_never_carries_prior_hard_quota_attestation(runtime_config, rotate_agent):
    from src.apps.core.runtime_control.panel_local import PanelLocalRuntimeBootstrapService

    original = runtime_config("original")
    now, host, _pool, report = _boot_and_attest(original)
    original_cert = host.client_cert_sha256
    original_serial = host.certificate_serial
    # Production image-only updates intentionally reuse the same certificate.
    # The certificate-only variant must also reset the old runtime proof.
    replacement = replace(original, agent_digest=ROTATED_DIGEST) if rotate_agent else runtime_config("replacement")
    later = now + dt.timedelta(minutes=5)
    PanelLocalRuntimeBootstrapService(clock=lambda: later).sync(replacement)
    host.refresh_from_db()
    assert (host.client_cert_sha256 == original_cert) == rotate_agent
    assert host.capabilities["disk_hard_quota"] is False
    assert "storage_backend" not in host.capabilities
    with pytest.raises(ValueError):
        _heartbeat(host, report, later, agent_digest=AGENT_DIGEST,
                   certificate_fingerprint_sha256=original_cert, certificate_serial=original_serial)
    with pytest.raises(ValueError):
        _heartbeat(host, report, later)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("tamper", ["wrong_architecture", "wrong_instance", "bootstrap_challenge", "wrong_digest"])
def test_malformed_existing_attestation_is_never_preserved(runtime_config, tamper):
    from src.apps.core.runtime_control.models import RuntimeHost
    from src.apps.core.runtime_control.panel_local import PanelLocalRuntimeBootstrapService

    config = runtime_config("original")
    now, host, _pool, report = _boot_and_attest(config)
    override = {
        "wrong_architecture": {"architecture": "arm64"},
        "wrong_instance": {"host_instance_id": str(uuid.uuid4())},
        "bootstrap_challenge": {"challenge": "panel_local_bootstrap_verified_v1"},
        "wrong_digest": {"agent_digest": ROTATED_DIGEST},
    }[tamper]
    RuntimeHost.objects.filter(pk=host.pk).update(capabilities={**report, **override})
    PanelLocalRuntimeBootstrapService(clock=lambda: now + dt.timedelta(minutes=5)).sync(config)
    host.refresh_from_db()
    assert host.capabilities["disk_hard_quota"] is False
    assert "storage_backend" not in host.capabilities
