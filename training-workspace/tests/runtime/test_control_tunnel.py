from __future__ import annotations

import datetime as dt
import asyncio
import hashlib
import json
import sqlite3
import struct
import uuid
from typing import TYPE_CHECKING

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from workspace_runtime_pki import generate_runtime_pki_key, signing_hash_algorithm
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

if TYPE_CHECKING:
    from workspace_runtime_agent.tunnel import AgentRuntimeBinding
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamOpen, TunnelStreamRegistry


HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
HOST_INSTANCE_ID = "123e4567-e89b-12d3-a456-426614174005"
WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"


def certificate_chain(
    *,
    instance_id=HOST_INSTANCE_ID,
    eku=ExtendedKeyUsageOID.CLIENT_AUTH,
    dns_name=None,
    authority=None,
    return_keys=False,
):
    # These are socket-level TLS fixtures.  Their verifier tests use the fixed
    # July 12, 2026 clock below, while OpenSSL correctly validates against the
    # host's real clock.  Keep the leaf valid across both clocks so a calendar
    # change cannot turn a mutual-TLS behavior test into an accidental expiry
    # test.  Explicit expiry behavior has dedicated verifier tests elsewhere.
    now = dt.datetime(2026, 7, 12, tzinfo=dt.UTC)
    if authority is None:
        ca_key = generate_runtime_pki_key()
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Workspace Runtime CA")])
        ca = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
        )
    else:
        ca_key, ca = authority
    leaf_key = generate_runtime_pki_key()
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Runtime Agent")])
    identity = (
        x509.DNSName(dns_name)
        if dns_name
        else x509.UniformResourceIdentifier(
            "spiffe://tenon/runtime/host/"
            f"{HOST_ID}/instance/{instance_id}"
        )
    )
    leaf = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([identity]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([eku]), critical=True)
        .sign(ca_key, algorithm=signing_hash_algorithm(ca_key))
    )
    if return_keys:
        return ca_key, ca, leaf_key, leaf
    return ca, leaf


def pem(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM)


def fingerprint(certificate):
    return certificate.fingerprint(hashes.SHA256()).hex()


def write_tls_file(path, value):
    path.write_bytes(value)
    path.chmod(0o600)
    return path


def private_key_pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def test_runtime_peer_certificate_verifies_ca_san_eku_fingerprint_and_revocation():
    from workspace_runtime_gateway.control import (
        CertificateIdentityError,
        RuntimePeerCertificateVerifier,
        TrustedRuntimeHost,
    )

    ca, leaf = certificate_chain()
    trusted = TrustedRuntimeHost(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        certificate_fingerprint_sha256=fingerprint(leaf),
        certificate_serial=str(leaf.serial_number),
        status="ready",
    )
    verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        clock=lambda: dt.datetime(2026, 7, 12, tzinfo=dt.UTC),
    )

    identity = verifier.verify_agent(pem(leaf), trusted)
    assert identity.host_id == HOST_ID
    assert identity.host_instance_id == HOST_INSTANCE_ID
    assert identity.fingerprint_sha256 == fingerprint(leaf)

    _, wrong_instance = certificate_chain(instance_id=str(uuid.uuid4()))
    with pytest.raises(CertificateIdentityError):
        verifier.verify_agent(pem(wrong_instance), trusted)
    _, server_only = certificate_chain(eku=ExtendedKeyUsageOID.SERVER_AUTH)
    with pytest.raises(CertificateIdentityError, match="EKU"):
        verifier.verify_agent(pem(server_only), trusted)
    revoked = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        revoked_fingerprints=frozenset({fingerprint(leaf)}),
        clock=lambda: dt.datetime(2026, 7, 12, tzinfo=dt.UTC),
    )
    with pytest.raises(CertificateIdentityError, match="revoked"):
        revoked.verify_agent(pem(leaf), trusted)


def test_runtime_gateway_certificate_verifies_server_eku_dns_ca_and_pin():
    from workspace_runtime_gateway.control import (
        CertificateIdentityError,
        RuntimePeerCertificateVerifier,
    )

    ca, gateway = certificate_chain(
        eku=ExtendedKeyUsageOID.SERVER_AUTH,
        dns_name="workspace-gateway.internal",
    )
    verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        clock=lambda: dt.datetime(2026, 7, 12, tzinfo=dt.UTC),
    )
    identity = verifier.verify_gateway(
        pem(gateway),
        expected_hostname="workspace-gateway.internal",
        expected_fingerprint_sha256=fingerprint(gateway),
    )
    assert identity.hostname == "workspace-gateway.internal"
    with pytest.raises(CertificateIdentityError, match="DNS"):
        verifier.verify_gateway(
            pem(gateway), expected_hostname="other-gateway.internal"
        )
    with pytest.raises(CertificateIdentityError, match="fingerprint"):
        verifier.verify_gateway(
            pem(gateway),
            expected_hostname="workspace-gateway.internal",
            expected_fingerprint_sha256="0" * 64,
        )


def test_agent_certificate_rotation_accepts_new_pin_and_rejects_old_leaf():
    from workspace_runtime_gateway.control import (
        CertificateIdentityError,
        RuntimePeerCertificateVerifier,
        TrustedRuntimeHost,
    )

    ca_key, ca, _, old_leaf = certificate_chain(return_keys=True)
    _, _, _, new_leaf = certificate_chain(
        authority=(ca_key, ca),
        return_keys=True,
    )
    verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        revoked_fingerprints=frozenset({fingerprint(old_leaf)}),
        revoked_serials=frozenset({str(old_leaf.serial_number)}),
        clock=lambda: dt.datetime(2026, 7, 12, tzinfo=dt.UTC),
    )
    trusted = TrustedRuntimeHost(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        certificate_fingerprint_sha256=fingerprint(new_leaf),
        certificate_serial=str(new_leaf.serial_number),
        status="ready",
    )

    assert verifier.verify_agent(pem(new_leaf), trusted).certificate_serial == str(
        new_leaf.serial_number
    )
    with pytest.raises(CertificateIdentityError, match="revoked"):
        verifier.verify_agent(pem(old_leaf), trusted)


@pytest.mark.asyncio
async def test_real_mutual_tls_socket_requires_both_certificates_and_application_identity(tmp_path):
    from workspace_runtime_gateway.control import (
        RuntimePeerCertificateVerifier,
        TrustedRuntimeHost,
        create_agent_client_ssl_context,
        create_gateway_server_ssl_context,
    )

    ca_key, ca, gateway_key, gateway = certificate_chain(
        eku=ExtendedKeyUsageOID.SERVER_AUTH,
        dns_name="workspace-gateway.internal",
        return_keys=True,
    )
    _, _, agent_key, agent = certificate_chain(
        authority=(ca_key, ca),
        return_keys=True,
    )
    ca_file = write_tls_file(tmp_path / "ca.pem", pem(ca))
    gateway_cert = write_tls_file(tmp_path / "gateway.pem", pem(gateway))
    gateway_key_file = write_tls_file(tmp_path / "gateway.key", private_key_pem(gateway_key))
    agent_cert = write_tls_file(tmp_path / "agent.pem", pem(agent))
    agent_key_file = write_tls_file(tmp_path / "agent.key", private_key_pem(agent_key))
    gateway_context = create_gateway_server_ssl_context(
        ca_file=ca_file,
        certificate_file=gateway_cert,
        private_key_file=gateway_key_file,
    )
    agent_context = create_agent_client_ssl_context(
        ca_file=ca_file,
        certificate_file=agent_cert,
        private_key_file=agent_key_file,
    )
    assert gateway_context.verify_mode.name == "CERT_REQUIRED"
    assert agent_context.check_hostname is True

    verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        clock=lambda: dt.datetime(2026, 7, 12, tzinfo=dt.UTC),
    )
    trusted = TrustedRuntimeHost(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        certificate_fingerprint_sha256=fingerprint(agent),
        certificate_serial=str(agent.serial_number),
        status="ready",
    )
    accepted = asyncio.get_running_loop().create_future()

    async def handle(reader, writer):
        try:
            ssl_object = writer.get_extra_info("ssl_object")
            peer_der = ssl_object.getpeercert(binary_form=True)
            peer = x509.load_der_x509_certificate(peer_der)
            accepted.set_result(verifier.verify_agent(pem(peer), trusted))
            writer.write(b"ok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(
        handle,
        "127.0.0.1",
        0,
        ssl=gateway_context,
        ssl_handshake_timeout=3,
    )
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1",
            port,
            ssl=agent_context,
            server_hostname="workspace-gateway.internal",
            ssl_handshake_timeout=3,
        )
        ssl_object = writer.get_extra_info("ssl_object")
        gateway_peer = x509.load_der_x509_certificate(
            ssl_object.getpeercert(binary_form=True)
        )
        verifier.verify_gateway(
            pem(gateway_peer),
            expected_hostname="workspace-gateway.internal",
            expected_fingerprint_sha256=fingerprint(gateway),
        )
        assert await reader.readexactly(2) == b"ok"
        assert (await accepted).host_instance_id == HOST_INSTANCE_ID
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


def control_hello(**overrides):
    payload = {
        "schema_version": 1,
        "protocol": "workspace-runtime-control.v1",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "agent_version": "1.0.0",
        "agent_digest": "sha256:" + "a" * 64,
        "challenge": "challenge-token-0000000000000001",
        "nonce": "nonce-token-0000000000000000000001",
        "sent_at": 1_752_355_200,
    }
    payload.update(overrides)
    return payload


def test_control_handshake_challenge_nonce_replay_survives_gateway_restart(tmp_path):
    from workspace_runtime_gateway.control import (
        ControlHandshakeError,
        ControlHandshakeStore,
        RuntimePeerIdentity,
        parse_control_hello,
    )

    database = tmp_path / "control.sqlite3"
    identity = RuntimePeerIdentity(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        fingerprint_sha256="b" * 64,
        certificate_serial="42",
        not_after=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
    )
    store = ControlHandshakeStore(database, clock=lambda: 1_752_355_200)
    challenge = store.issue_challenge(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        ttl_seconds=60,
        token="challenge-token-0000000000000001",
    )
    assert challenge == "challenge-token-0000000000000001"

    session = store.authenticate(parse_control_hello(control_hello()), identity)
    assert session.host_id == HOST_ID
    assert session.protocol == "workspace-runtime-control.v1"
    assert session.certificate_serial == "42"
    assert session.reconnected is False

    restarted = ControlHandshakeStore(database, clock=lambda: 1_752_355_201)
    with pytest.raises(ControlHandshakeError, match="replay"):
        restarted.authenticate(parse_control_hello(control_hello()), identity)
    second_challenge = restarted.issue_challenge(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        ttl_seconds=60,
        token="challenge-token-0000000000000002",
    )
    second = restarted.authenticate(
        parse_control_hello(
            control_hello(
                challenge=second_challenge,
                nonce="nonce-token-0000000000000000000002",
                sent_at=1_752_355_201,
            )
        ),
        identity,
    )
    assert second.reconnected is True
    with pytest.raises(ValueError, match="unknown field"):
        parse_control_hello(control_hello(endpoint="127.0.0.1"))
    with pytest.raises(ValueError, match="protocol"):
        parse_control_hello(control_hello(protocol="workspace-runtime-control.v2"))


def test_control_hello_rejects_capability_with_different_challenge_or_identity():
    from workspace_runtime_gateway.control import ControlHandshakeError, parse_control_hello
    from workspace_runtime_agent.enrollment import capability_report

    hello = control_hello(challenge="challenge-token-000000000000000000001")
    report = capability_report(host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
        agent_version=hello["agent_version"], agent_digest=hello["agent_digest"], architecture="x86_64",
        challenge=hello["challenge"], storage_modes=("node_local",), reported_at=hello["sent_at"],
        checks={"container": True, "non_root": True, "cgroup_v2": True, "disk_hard_quota": True,
                "inode_quota": False, "io_limit": True, "network_namespace": True, "reverse_proxy": True,
                "reverse_tunnel": True, "storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes"})
    assert parse_control_hello({**hello, "capability": report}).capability == report
    for field, bad in (("challenge", "different-challenge-0123456789abcdef"),
                       ("agent_digest", "sha256:" + "b" * 64), ("reported_at", hello["sent_at"] - 1)):
        with pytest.raises(ControlHandshakeError, match="binding differs"):
            parse_control_hello({**hello, "capability": {**report, field: bad}})


def test_control_handshake_future_schema_fails_before_writes(tmp_path):
    from workspace_runtime_gateway.control import ControlHandshakeError, ControlHandshakeStore

    database = tmp_path / "control.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE control_schema_metadata (schema_name TEXT PRIMARY KEY, schema_version INTEGER NOT NULL)"
    )
    connection.execute(
        "INSERT INTO control_schema_metadata VALUES ('workspace_runtime_control', 99)"
    )
    connection.commit()
    connection.close()

    with pytest.raises(ControlHandshakeError, match="newer"):
        ControlHandshakeStore(database, clock=lambda: 1_752_355_200)
    connection = sqlite3.connect(database)
    tables = {
        item[0]
        for item in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    connection.close()
    assert tables == {"control_schema_metadata"}


def route_binding(*, transport="reverse_tunnel", epoch=7, placement_version=3):
    from workspace_runtime_gateway.tunnel import RuntimeRouteBinding

    return RuntimeRouteBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=epoch,
        placement_version=placement_version,
        container_port=3000,
        transport=transport,
    )


def stream_payload(**overrides):
    payload = {
        "schema_version": 1,
        "protocol": "workspace-runtime-tunnel.v1",
        "stream_id": "stream-00000001",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "workspace_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_version": 3,
        "container_port": 3000,
        "plane": "data",
        "initial_window_bytes": 65536,
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_tunnel_stream_registry_binds_route_rejects_replay_and_bounds_window():
    from workspace_runtime_gateway.tunnel import (
        StaleTunnelStream,
        TunnelFlowControlError,
        TunnelStreamRegistry,
        TunnelStreamReplay,
        parse_tunnel_stream_open,
    )

    binding = route_binding()
    registry = TunnelStreamRegistry(
        route_resolver=lambda workspace_id: binding if workspace_id == WORKSPACE_ID else None,
        maximum_streams_per_host=4,
        maximum_streams_per_workspace=2,
        maximum_window_bytes=128 * 1024,
        maximum_frame_bytes=16 * 1024,
    )
    command = parse_tunnel_stream_open(stream_payload())

    stream = await registry.open(command)
    await stream.consume_send_credit(16 * 1024)
    assert stream.send_credit == 48 * 1024
    await stream.update_send_window(16 * 1024)
    assert stream.send_credit == 64 * 1024
    with pytest.raises(TunnelFlowControlError):
        await stream.consume_send_credit(64 * 1024 + 1)
    with pytest.raises(TunnelFlowControlError):
        await stream.update_send_window(128 * 1024)
    with pytest.raises(TunnelStreamReplay):
        await registry.open(command)
    with pytest.raises(StaleTunnelStream):
        await registry.open(
            parse_tunnel_stream_open(
                stream_payload(stream_id="stream-stale-0001", fencing_epoch=6)
            )
        )
    with pytest.raises(ValueError, match="unknown field"):
        parse_tunnel_stream_open(stream_payload(upstream_host="127.0.0.1"))
    await stream.close()
    assert registry.active_streams == 0

    direct_registry = TunnelStreamRegistry(
        route_resolver=lambda workspace_id: route_binding(transport="direct"),
        maximum_streams_per_host=1,
        maximum_streams_per_workspace=1,
        maximum_window_bytes=64 * 1024,
        maximum_frame_bytes=16 * 1024,
    )
    direct = await direct_registry.open(
        parse_tunnel_stream_open(stream_payload(stream_id="stream-direct-001"))
    )
    await direct.close()


@pytest.mark.asyncio
async def test_real_multiplex_tunnel_transfers_bounded_data_and_window_updates():
    from workspace_runtime_gateway.tunnel import (
        TunnelMultiplexer,
        TunnelStreamRegistry,
        parse_tunnel_stream_open,
    )

    received = []
    received_event = asyncio.Event()

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=4,
            maximum_streams_per_workspace=2,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=16 * 1024,
        )

    server_mux = None

    async def on_server_connection(reader, writer):
        nonlocal server_mux

        async def receive(command, payload):
            received.append((command.stream_id, payload))
            received_event.set()

        server_mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=receive,
            maximum_frame_bytes=16 * 1024,
        )
        try:
            await server_mux.serve()
        finally:
            await server_mux.close()

    server = await asyncio.start_server(on_server_connection, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    client_mux = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        maximum_frame_bytes=16 * 1024,
    )
    serve_task = asyncio.create_task(client_mux.serve())
    try:
        stream = await client_mux.open_stream(
            parse_tunnel_stream_open(stream_payload())
        )
        original_credit = stream.send_credit
        await client_mux.send_data(stream.command.stream_id, b"hello tunnel")
        await asyncio.wait_for(received_event.wait(), timeout=2)
        assert received == [("stream-00000001", b"hello tunnel")]
        for _ in range(20):
            if stream.send_credit == original_credit:
                break
            await asyncio.sleep(0.01)
        assert stream.send_credit == original_credit
        await client_mux.close_stream(stream.command.stream_id)
    finally:
        await client_mux.close()
        if not serve_task.done():
            serve_task.cancel()
        await asyncio.gather(serve_task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_rejected_runtime_stream_does_not_abort_host_tunnel():
    from workspace_runtime_gateway.tunnel import (
        TunnelMultiplexer,
        TunnelStreamRegistry,
        TunnelStreamRejected,
        parse_tunnel_stream_open,
    )

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=4,
            maximum_streams_per_workspace=2,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=16 * 1024,
        )

    server_mux = None

    async def reject_runtime(_command):
        raise TunnelStreamRejected("Runtime upstream is temporarily unavailable")

    async def accepted(reader, writer):
        nonlocal server_mux
        server_mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=lambda command, payload: asyncio.sleep(0),
            on_open=reject_runtime,
            maximum_frame_bytes=16 * 1024,
        )
        try:
            await server_mux.serve()
        finally:
            await server_mux.close()

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    pong = asyncio.Event()
    client = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        on_pong=lambda _payload: pong.set(),
        maximum_frame_bytes=16 * 1024,
    )
    serve_task = asyncio.create_task(client.serve())
    try:
        stream = await client.open_stream(parse_tunnel_stream_open(stream_payload()))
        for _ in range(100):
            if stream.command.stream_id not in client._streams:
                break
            await asyncio.sleep(0.01)
        assert stream.command.stream_id not in client._streams
        assert not serve_task.done()
        await client.send_ping(b"0123456789abcdef")
        await asyncio.wait_for(pong.wait(), timeout=2)
    finally:
        await client.close()
        if not serve_task.done():
            serve_task.cancel()
        await asyncio.gather(serve_task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_late_window_update_during_remote_close_does_not_abort_tunnel():
    from workspace_runtime_gateway.tunnel import (
        TunnelFrame,
        TunnelFrameCodec,
        TunnelMultiplexer,
        TunnelStreamRegistry,
    )

    data_entered = asyncio.Event()
    release_data = asyncio.Event()

    async def accepted(reader, writer):
        try:
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async def receive(_command, _payload):
        data_entered.set()
        await release_data.wait()

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    mux = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2,
            maximum_streams_per_workspace=1,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=16 * 1024,
        ),
        on_data=receive,
        maximum_frame_bytes=16 * 1024,
    )
    stream_id = stream_payload()["stream_id"]
    encode = mux._encode_stream_payload
    try:
        await mux._handle(
            TunnelFrame(
                frame_type=TunnelFrameCodec.OPEN,
                payload=json.dumps(stream_payload()).encode("utf-8"),
            )
        )
        await mux._handle(
            TunnelFrame(
                frame_type=TunnelFrameCodec.DATA,
                payload=encode(stream_id, b"pending response"),
            )
        )
        await asyncio.wait_for(data_entered.wait(), timeout=1)
        await mux._handle(
            TunnelFrame(
                frame_type=TunnelFrameCodec.CLOSE,
                payload=encode(stream_id, b""),
            )
        )

        await mux._handle(
            TunnelFrame(
                frame_type=TunnelFrameCodec.WINDOW_UPDATE,
                payload=encode(stream_id, struct.pack("!I", 16)),
            )
        )
    finally:
        release_data.set()
        await mux.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_tunnel_ping_pong_invokes_bounded_rtt_callback():
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2,
            maximum_streams_per_workspace=1,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=16 * 1024,
        )

    server_mux = None

    async def accepted(reader, writer):
        nonlocal server_mux
        server_mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=lambda command, payload: asyncio.sleep(0),
            maximum_frame_bytes=16 * 1024,
        )
        try:
            await server_mux.serve()
        finally:
            await server_mux.close()

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    pong = asyncio.Event()
    payloads = []

    async def received_pong(payload):
        payloads.append(payload)
        pong.set()

    client = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        on_pong=received_pong,
        maximum_frame_bytes=16 * 1024,
    )
    task = asyncio.create_task(client.serve())
    try:
        await client.send_ping(b"0123456789abcdef")
        await asyncio.wait_for(pong.wait(), timeout=2)
        assert payloads == [b"0123456789abcdef"]
        with pytest.raises(ValueError, match="PING"):
            await client.send_ping(b"short")
    finally:
        await client.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_tunnel_frame_codec_rejects_oversize_before_reading_payload():
    import struct

    from workspace_runtime_gateway.tunnel import TunnelFrameCodec, TunnelProtocolError

    failure = asyncio.get_running_loop().create_future()

    async def handler(reader, writer):
        try:
            await TunnelFrameCodec(maximum_payload_bytes=1024).read(reader)
        except Exception as error:
            failure.set_result(error)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(struct.pack("!4sBBI", b"WRT1", 1, 2, 1025))
        await writer.drain()
        error = await asyncio.wait_for(failure, timeout=2)
        assert isinstance(error, TunnelProtocolError)
        assert "payload" in str(error)
    finally:
        writer.close()
        await writer.wait_closed()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_slow_data_stream_does_not_block_control_stream_processing():
    from workspace_runtime_gateway.tunnel import (
        TunnelMultiplexer,
        TunnelStreamRegistry,
        parse_tunnel_stream_open,
    )

    data_entered = asyncio.Event()
    release_data = asyncio.Event()
    control_processed = asyncio.Event()
    host_control_payloads = []
    server_tasks = []

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2,
            maximum_streams_per_workspace=1,
            maximum_control_streams_per_host=1,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=16 * 1024,
        )

    async def accepted(reader, writer):
        async def receive(command, payload):
            if command.plane == "data":
                data_entered.set()
                await release_data.wait()
            else:
                control_processed.set()

        async def receive_host_control(payload):
            host_control_payloads.append(payload)
            control_processed.set()

        mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=receive,
            on_control=receive_host_control,
            maximum_frame_bytes=16 * 1024,
        )
        task = asyncio.create_task(mux.serve())
        server_tasks.append((task, mux))
        await task

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    client = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        maximum_frame_bytes=16 * 1024,
    )
    client_task = asyncio.create_task(client.serve())
    try:
        data = await client.open_stream(
            parse_tunnel_stream_open(
                stream_payload(stream_id="stream-slow-data-01")
            )
        )
        await client.send_data(data.command.stream_id, b"slow")
        await asyncio.wait_for(data_entered.wait(), timeout=2)
        await client.send_control(b'{"type":"heartbeat"}')
        await asyncio.wait_for(control_processed.wait(), timeout=0.5)
        assert host_control_payloads == [b'{"type":"heartbeat"}']
    finally:
        release_data.set()
        await client.close()
        if not client_task.done():
            client_task.cancel()
        for task, mux in server_tasks:
            await mux.close()
            if not task.done():
                task.cancel()
        await asyncio.gather(
            client_task,
            *(task for task, _ in server_tasks),
            return_exceptions=True,
        )
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_slow_stream_open_does_not_block_host_control() -> None:
    """慢速建流不阻塞控制消息，数据须在初始化后按序交付。"""
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry, parse_tunnel_stream_open

    entered, release, control, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    servers = []

    def registry() -> TunnelStreamRegistry:
        """创建测试流的有限容量注册表。"""
        return TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2, maximum_streams_per_workspace=2,
            maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)

    async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """接收真实隧道并暂停其建流初始化。"""
        async def opened(command: TunnelStreamOpen) -> None:
            """等待受控初始化完成信号。"""
            entered.set()
            await release.wait()

        async def received_control(payload: bytes) -> None:
            """记录建流期间收到的控制消息。"""
            control.set()

        async def received_data(command: TunnelStreamOpen, payload: bytes) -> None:
            """核对初始化后交付的排队数据。"""
            assert payload == b'queued'
            delivered.set()

        mux = TunnelMultiplexer(reader=reader, writer=writer, registry=registry(),
            on_data=received_data, on_open=opened,
            on_control=received_control, maximum_frame_bytes=16 * 1024)
        servers.append(mux)
        await mux.serve()

    server = await asyncio.start_server(accepted, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    client = TunnelMultiplexer(reader=reader, writer=writer, registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0), maximum_frame_bytes=16 * 1024)
    task = asyncio.create_task(client.serve())
    try:
        stream = await client.open_stream(parse_tunnel_stream_open(stream_payload()))
        await client.send_data(stream.command.stream_id, b'queued')
        await asyncio.wait_for(entered.wait(), 2)
        await client.send_control(b'heartbeat')
        await asyncio.wait_for(control.wait(), 0.5)
        assert not delivered.is_set()
        release.set()
        await asyncio.wait_for(delivered.wait(), 2)
    finally:
        release.set()
        await client.close()
        await asyncio.gather(task, return_exceptions=True)
        for mux in servers:
            await mux.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('during_cleanup', (False, True))
async def test_closing_host_during_pending_remote_stream_close_releases_open_worker(during_cleanup: bool) -> None:
    """交错关闭及重复取消调用者不得丢失流资源回收。"""
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry, parse_tunnel_stream_open

    entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
    server_muxes, notifications = [], []
    registry = TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
        maximum_streams_per_host=2, maximum_streams_per_workspace=2,
        maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)

    async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """接收真实隧道并保留可控的取消清理窗口。"""
        async def opened(command: TunnelStreamOpen) -> None:
            """等待打开或取消清理的放行信号。"""
            entered.set()
            try:
                await release.wait()
            finally:
                if during_cleanup:
                    cleanup_entered.set()
                    await cleanup_release.wait()

        async def on_close(command: TunnelStreamOpen) -> None:
            """记录已回收流的唯一关闭通知。"""
            notifications.append(command.stream_id)
            closed.set()

        mux = TunnelMultiplexer(reader=reader, writer=writer, registry=registry,
            on_data=lambda command, payload: asyncio.sleep(0), on_open=opened,
            on_close=on_close, maximum_frame_bytes=16 * 1024)
        server_muxes.append(mux)
        await mux.serve()

    server = await asyncio.start_server(accepted, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    client_registry = TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
        maximum_streams_per_host=2, maximum_streams_per_workspace=2,
        maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)
    client = TunnelMultiplexer(reader=reader, writer=writer, registry=client_registry,
        on_data=lambda command, payload: asyncio.sleep(0), maximum_frame_bytes=16 * 1024)
    task = asyncio.create_task(client.serve())
    try:
        stream = await client.open_stream(parse_tunnel_stream_open(stream_payload()))
        if not during_cleanup:
            await client.send_data(stream.command.stream_id, b'queued')
        await asyncio.wait_for(entered.wait(), 2)
        await client.close_stream(stream.command.stream_id)
        mux = server_muxes[0]
        for _ in range(100):
            if mux._remote_close_tasks:
                break
            await asyncio.sleep(0.01)
        assert mux._remote_close_tasks
        if during_cleanup:
            await asyncio.wait_for(cleanup_entered.wait(), 2)
        close_task = asyncio.create_task(mux.close())
        if during_cleanup:
            await asyncio.sleep(0.05)
            assert not close_task.done()
            close_task.cancel()
            await asyncio.gather(close_task, return_exceptions=True)
            second_close = asyncio.create_task(mux.close())
            await asyncio.sleep(0.05)
            assert not second_close.done()
            second_close.cancel()
            await asyncio.gather(second_close, return_exceptions=True)
            close_task = asyncio.create_task(mux.close())
            cleanup_release.set()
        await asyncio.wait_for(close_task, 2)
        assert closed.is_set()
        assert notifications == [stream.command.stream_id]
        assert not mux._inbound_workers
        assert not mux._stream_cleanup_tasks
        assert not registry._active
    finally:
        release.set()
        cleanup_release.set()
        await client.close()
        await asyncio.gather(task, return_exceptions=True)
        for mux in server_muxes:
            await mux.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ('open', 'data'))
async def test_host_close_waits_for_local_stream_cleanup(failure: str) -> None:
    """本地拒绝或数据失败后的回收必须被主机关闭等待。"""
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry, TunnelStreamRejected, parse_tunnel_stream_open

    cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()
    notifications: list[str] = []
    muxes: list[TunnelMultiplexer] = []
    tasks: list[asyncio.Task[None]] = []

    def registry() -> TunnelStreamRegistry:
        """创建真实 TCP 两端使用的隔离注册表。"""
        return TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2, maximum_streams_per_workspace=2,
            maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)

    async def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """运行一个带可控清理窗口的真实隧道端点。"""
        async def opened(command: TunnelStreamOpen) -> None:
            """按测试场景拒绝初始化。"""
            if failure == 'open':
                raise TunnelStreamRejected('unavailable')

        async def received(command: TunnelStreamOpen, payload: bytes) -> None:
            """模拟已打开流的数据写入失败。"""
            raise ConnectionError('unavailable')

        async def closed(command: TunnelStreamOpen) -> None:
            """保留清理窗口并记录通知次数。"""
            cleanup_entered.set()
            await cleanup_release.wait()
            notifications.append(command.stream_id)
            await mux.close()

        mux = TunnelMultiplexer(reader=reader, writer=writer, registry=registry(),
            on_data=received, on_open=opened, on_close=closed, maximum_frame_bytes=16 * 1024)
        muxes.append(mux)
        serving = asyncio.create_task(mux.serve())
        tasks.append(serving)
        await serving

    server = await asyncio.start_server(accepted, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    client = TunnelMultiplexer(reader=reader, writer=writer, registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0), maximum_frame_bytes=16 * 1024)
    serving = asyncio.create_task(client.serve())
    try:
        stream = await client.open_stream(parse_tunnel_stream_open(stream_payload()))
        if failure == 'data':
            await client.send_data(stream.command.stream_id, b'queued')
        await asyncio.wait_for(cleanup_entered.wait(), 2)
        mux = muxes[0]
        first_close = asyncio.create_task(mux.close())
        await asyncio.sleep(0.05)
        assert not first_close.done()
        first_close.cancel()
        await asyncio.gather(first_close, return_exceptions=True)
        assert mux._stream_cleanup_tasks
        cleanup_release.set()
        await asyncio.wait_for(mux.close(), 2)
        assert notifications == [stream.command.stream_id]
        assert not mux._registry._active and not mux._inbound_workers
        assert not mux._stream_cleanup_tasks
    finally:
        cleanup_release.set()
        await client.close()
        await asyncio.gather(serving, *tasks, return_exceptions=True)
        for mux in muxes:
            await mux.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_default_control_queue_accepts_startup_control_burst_at_64k_frames():
    """A runtime-event response may be immediately followed by a start result."""
    from workspace_runtime_gateway.tunnel import (
        TunnelMultiplexer,
        TunnelStreamRegistry,
    )

    first_control_started = asyncio.Event()
    release_first_control = asyncio.Event()
    all_controls_processed = asyncio.Event()
    processed: list[bytes] = []
    server_tasks = []
    server_mux = None

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2,
            maximum_streams_per_workspace=1,
            maximum_control_streams_per_host=1,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=64 * 1024,
        )

    async def accepted(reader, writer):
        nonlocal server_mux

        async def receive_host_control(payload):
            processed.append(payload)
            if len(processed) == 1:
                first_control_started.set()
                await release_first_control.wait()
            if len(processed) == 3:
                all_controls_processed.set()

        server_mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=lambda command, payload: asyncio.sleep(0),
            on_control=receive_host_control,
            maximum_frame_bytes=64 * 1024,
        )
        task = asyncio.create_task(server_mux.serve())
        server_tasks.append(task)
        await task

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    client = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        maximum_frame_bytes=64 * 1024,
    )
    try:
        await client.send_control(b"runtime-event")
        await asyncio.wait_for(first_control_started.wait(), timeout=1)
        await client.send_control(b"runtime-event-result")
        await client.send_control(b"runtime-result")
        assert server_mux is not None
        assert server_mux._maximum_control_pending == 4 * 64 * 1024
        assert server_mux._control_queue.maxsize == 4
        release_first_control.set()
        await asyncio.wait_for(all_controls_processed.wait(), timeout=1)
        assert processed == [
            b"runtime-event",
            b"runtime-event-result",
            b"runtime-result",
        ]
    finally:
        release_first_control.set()
        await client.close()
        for task in server_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*server_tasks, return_exceptions=True)
        server.close()
        await asyncio.wait_for(server.wait_closed(), timeout=3)


@pytest.mark.asyncio
async def test_control_fast_path_unblocks_response_while_start_control_is_running():
    from workspace_runtime_gateway.tunnel import (
        TunnelMultiplexer,
        TunnelStreamRegistry,
    )

    normal_control_started = asyncio.Event()
    release_normal_control = asyncio.Event()
    fast_control_processed = asyncio.Event()
    normal_payloads: list[bytes] = []
    fast_payloads: list[bytes] = []
    server_tasks = []

    def registry():
        return TunnelStreamRegistry(
            route_resolver=lambda workspace_id: route_binding(),
            maximum_streams_per_host=2,
            maximum_streams_per_workspace=1,
            maximum_control_streams_per_host=1,
            maximum_window_bytes=64 * 1024,
            maximum_frame_bytes=64 * 1024,
        )

    async def accepted(reader, writer):
        async def receive_control(payload):
            normal_payloads.append(payload)
            normal_control_started.set()
            await release_normal_control.wait()

        async def receive_fast_control(payload):
            if payload != b"runtime-event-result":
                return False
            fast_payloads.append(payload)
            fast_control_processed.set()
            return True

        mux = TunnelMultiplexer(
            reader=reader,
            writer=writer,
            registry=registry(),
            on_data=lambda command, payload: asyncio.sleep(0),
            on_control=receive_control,
            on_control_fast_path=receive_fast_control,
            maximum_frame_bytes=64 * 1024,
        )
        task = asyncio.create_task(mux.serve())
        server_tasks.append(task)
        await task

    server = await asyncio.start_server(accepted, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.sockets[0].getsockname()[1]
    )
    client = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=registry(),
        on_data=lambda command, payload: asyncio.sleep(0),
        maximum_frame_bytes=64 * 1024,
    )
    try:
        await client.send_control(b"start-runtime")
        await asyncio.wait_for(normal_control_started.wait(), timeout=1)
        await client.send_control(b"runtime-event-result")
        await asyncio.wait_for(fast_control_processed.wait(), timeout=1)
        assert fast_payloads == [b"runtime-event-result"]
        assert normal_payloads == [b"start-runtime"]
    finally:
        release_normal_control.set()
        await client.close()
        for task in server_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*server_tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_control_plane_stream_has_independent_capacity_from_saturated_data_plane():
    from workspace_runtime_gateway.tunnel import (
        TunnelCapacityExceeded,
        TunnelStreamRegistry,
        parse_tunnel_stream_open,
    )

    registry = TunnelStreamRegistry(
        route_resolver=lambda workspace_id: route_binding(),
        maximum_streams_per_host=1,
        maximum_streams_per_workspace=1,
        maximum_control_streams_per_host=1,
        maximum_window_bytes=64 * 1024,
        maximum_frame_bytes=16 * 1024,
    )
    data = await registry.open(parse_tunnel_stream_open(stream_payload()))
    with pytest.raises(TunnelCapacityExceeded):
        await registry.open(
            parse_tunnel_stream_open(stream_payload(stream_id="stream-data-0002"))
        )
    control = await registry.open(
        parse_tunnel_stream_open(
            stream_payload(stream_id="stream-control-01", plane="control")
        )
    )
    assert registry.active_streams == 2
    await data.close()
    await control.close()


@pytest.mark.asyncio
async def test_lease_lost_watchdog_fences_shared_immediately_and_node_local_after_grace():
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog

    now = [1000.0]
    events = []

    async def event(name, binding):
        events.append((name, binding.workspace_id, binding.fencing_epoch))

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(
            renew_interval_seconds=30,
            lease_ttl_seconds=180,
            lost_grace_seconds=180,
        ),
        clock=lambda: now[0],
        revoke_route=lambda binding: event("route.revoke", binding),
        fence_runtime=lambda binding: event("runtime.fence", binding),
    )
    shared = watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="shared",
        expires_at=1180,
    )
    local_workspace = "123e4567-e89b-12d3-a456-426614174010"
    local = watchdog.register(
        workspace_id=local_workspace,
        lease_id="123e4567-e89b-12d3-a456-426614174011",
        fencing_epoch=8,
        placement_version=4,
        storage_mode="node_local",
        expires_at=1180,
    )

    assert watchdog.can_report_stop_refusal(local)
    await watchdog.control_disconnected()
    assert not watchdog.can_report_stop_refusal(watchdog.get(local_workspace))
    assert ("route.revoke", shared.workspace_id, 7) in events
    assert ("runtime.fence", shared.workspace_id, 7) in events
    assert not any(item[0] == "runtime.fence" and item[1] == local.workspace_id for item in events)

    now[0] = 1100
    await watchdog.control_restored()
    before_renew = watchdog.get(local_workspace)
    assert before_renew.route_revoked
    assert watchdog.can_report_stop_refusal(before_renew)
    assert watchdog.get(local_workspace) == before_renew
    assert not watchdog.can_report_stop_refusal(watchdog.get(shared.workspace_id))
    watchdog.renew(
        workspace_id=local.workspace_id,
        lease_id=local.lease_id,
        fencing_epoch=local.fencing_epoch,
        placement_version=local.placement_version,
        expires_at=1300,
    )
    now[0] = 1179
    await watchdog.tick()
    assert not any(item[0] == "runtime.fence" and item[1] == local.workspace_id for item in events)
    now[0] = 1299
    await watchdog.tick()
    assert not any(item[0] == "runtime.fence" and item[1] == local.workspace_id for item in events)
    now[0] = 1300
    await watchdog.tick()
    assert ("runtime.fence", local.workspace_id, 8) in events
    assert not watchdog.can_report_stop_refusal(watchdog.get(local_workspace))
    replacement = dict(
        workspace_id=local.workspace_id,
        lease_id="123e4567-e89b-12d3-a456-426614174012",
        fencing_epoch=9,
        placement_version=4,
        storage_mode="node_local",
        expires_at=1480,
    )
    for invalid in ({"fencing_epoch": 8}, {"placement_version": 3}, {"lease_id": local.lease_id}):
        with pytest.raises(ValueError, match="different watched lease"):
            watchdog.register(**{**replacement, **invalid})
    restarted = watchdog.register(**replacement)
    assert not restarted.runtime_fenced
    assert watchdog.get(local.workspace_id) == restarted
    with pytest.raises(ValueError, match="different watched lease"):
        watchdog.register(**{**replacement, "fencing_epoch": 10, "lease_id": local.lease_id})

    with pytest.raises(ValueError, match="stale"):
        watchdog.renew(
            workspace_id=WORKSPACE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=6,
            placement_version=3,
            expires_at=1300,
        )


def test_agent_lease_renewal_is_idempotent_after_uncertain_gateway_response():
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000.0,
        revoke_route=lambda _binding: None,
        fence_runtime=lambda _binding: None,
    )
    binding = watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="shared",
        expires_at=1180,
    )

    renewed = watchdog.renew(
        workspace_id=binding.workspace_id,
        lease_id=binding.lease_id,
        fencing_epoch=binding.fencing_epoch,
        placement_version=binding.placement_version,
        expires_at=1240,
    )
    repeated = watchdog.renew(
        workspace_id=binding.workspace_id,
        lease_id=binding.lease_id,
        fencing_epoch=binding.fencing_epoch,
        placement_version=binding.placement_version,
        expires_at=1240,
    )

    assert repeated == renewed


@pytest.mark.asyncio
async def test_agent_router_persists_each_accepted_lease_renewal():
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBindingRegistry,
        encode_lease_renewal,
    )

    persisted = []

    async def record(lease):
        persisted.append(lease)

    async def ignore(_lease):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000.0,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )
    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=AgentRuntimeBindingRegistry(),
        start_runtime=ignore,
        stop_runtime=ignore,
        persist_lease_renewal=record,
    )

    await router.handle_host(encode_lease_renewal(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        expires_at=1240,
    ))

    assert len(persisted) == 1
    assert persisted[0].expires_at == 1240


@pytest.mark.asyncio
async def test_gateway_lease_renewal_uses_fixed_interval_and_disconnects_on_failure():
    from workspace_runtime_gateway.control import (
        GatewayLeaseRenewalCoordinator,
        LeaseRenewalBinding,
    )

    now = [1000.0]
    events = []
    fail_send = [False]

    async def renew(binding):
        events.append(("database.renew", binding.workspace_id))
        return now[0] + 180

    async def send(binding, expires_at):
        events.append(("agent.renew", binding.workspace_id, expires_at))
        if fail_send[0]:
            raise ConnectionError("control link failed")

    async def disconnect(host_id):
        events.append(("host.disconnect", host_id))

    coordinator = GatewayLeaseRenewalCoordinator(
        renew_interval_seconds=30,
        clock=lambda: now[0],
        renew_control_plane=renew,
        send_agent_renewal=send,
        disconnect_host=disconnect,
    )
    binding = LeaseRenewalBinding(
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        expires_at=1180,
    )
    coordinator.register(binding)

    now[0] = 1029
    await coordinator.tick()
    assert events == []
    now[0] = 1030
    await coordinator.tick()
    assert events[:2] == [
        ("database.renew", WORKSPACE_ID),
        ("agent.renew", WORKSPACE_ID, 1210),
    ]

    fail_send[0] = True
    now[0] = 1060
    await coordinator.tick()
    assert events[-1] == ("host.disconnect", HOST_ID)
    assert coordinator.registered_leases == 0


@pytest.mark.asyncio
async def test_agent_control_router_routes_runtime_stop_notice_and_rejects_stale_binding():
    """runtime_stop_notice 经 watchdog 校验 binding，未注册回调时返回 best-effort。"""
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageError,
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
    )

    calls = []

    async def ignore(binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )

    async def notify(**kwargs):
        calls.append(kwargs)
        return True

    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
        )
    )
    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=ignore,
        heartbeat=ignore,
        stop_runtime=ignore,
        notify_stop_imminent=notify,
    )
    payload = {
        "schema_version": 1,
        "type": "runtime_stop_notice",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "command": {
            "request_id": "123e4567-e89b-12d3-a456-426614174030",
            "idempotency_key": "runtime-stop-notice-router-0001",
            "lease_id": LEASE_ID,
            "workspace_id": WORKSPACE_ID,
            "placement_version": 3,
            "fencing_epoch": 7,
            "countdown_seconds": 120,
            "reason": "idle_timeout",
            "cancellable": True,
        },
    }
    result = json.loads(await router.handle_host(json.dumps(payload).encode()))
    assert result["type"] == "runtime_stop_notice_result"
    assert result["notified"] is True
    assert result["cancellable"] is True
    assert calls == [{
        "workspace_id": WORKSPACE_ID,
        "lease_id": LEASE_ID,
        "fencing_epoch": 7,
        "placement_version": 3,
        "reason": "idle_timeout",
        "countdown_seconds": 120,
    }]

    stale = json.loads(json.dumps(payload))
    stale["command"]["fencing_epoch"] = 6
    with pytest.raises(AgentControlMessageError, match="binding differs"):
        await router.handle_host(json.dumps(stale).encode())

    unavailable = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=ignore,
        heartbeat=ignore,
        stop_runtime=ignore,
    )
    fallback = json.loads(
        await unavailable.handle_host(json.dumps(payload).encode())
    )
    assert fallback["notified"] is False
    assert fallback["error_code"] == "stop_notice_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize('timeout_checks', (False, True))
async def test_agent_limits_concurrent_runtime_port_checks_without_blocking_ping(timeout_checks: bool) -> None:
    """检查并发预算耗尽时仍处理主机保活消息。"""
    from workspace_runtime_agent.tunnel import AgentRuntimeBinding, AgentRuntimeBindingRegistry, AgentTunnelEndpoint
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry, parse_tunnel_stream_open

    release, saturated, ninth, pong = (asyncio.Event() for _ in range(4))
    active = peak = started = 0

    async def runtime(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """等待测试 Runtime 对端正常结束。"""
        await reader.read()
        writer.close()
        await writer.wait_closed()

    runtime_server = await asyncio.start_server(runtime, '127.0.0.1', 0)
    port = runtime_server.sockets[0].getsockname()[1]
    bindings = AgentRuntimeBindingRegistry()
    bindings.register(AgentRuntimeBinding(workspace_id=WORKSPACE_ID, host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID, lease_id=LEASE_ID, fencing_epoch=7,
        placement_version=3, container_port=3000, local_port=port, state='running'))

    class Router:
        """提供测试所需的最小控制连接生命周期。"""
        async def control_connected(self) -> None:
            """接受控制连接。"""
            return None

        async def control_disconnected(self) -> None:
            """接受控制断开。"""
            return None

    async def refresh(binding: AgentRuntimeBinding) -> int:
        """记录实际并发检查并等待释放预算。"""
        nonlocal active, peak, started
        active += 1
        started += 1
        peak = max(peak, active)
        if active == 8:
            saturated.set()
        if started == 9:
            ninth.set()
        try:
            await release.wait()
            return port
        finally:
            active -= 1

    endpoint = AgentTunnelEndpoint(bindings=bindings, control_router=Router(),
        maximum_streams_per_host=12, maximum_streams_per_workspace=12,
        maximum_frame_bytes=16 * 1024, maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024, refresh_runtime_port=refresh,
        connect_timeout_seconds=0.3 if timeout_checks else 5)
    accepted = []

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """运行真实 Agent 隧道。"""
        task = asyncio.create_task(endpoint.serve(reader, writer))
        accepted.append(task)
        await task

    server = await asyncio.start_server(accept, '127.0.0.1', 0)
    reader, writer = await asyncio.open_connection('127.0.0.1', server.sockets[0].getsockname()[1])
    registry = TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
        maximum_streams_per_host=12, maximum_streams_per_workspace=12,
        maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)

    async def received_pong(payload: bytes) -> None:
        """确认异步保活回调完成且不终止隧道。"""
        pong.set()

    client = TunnelMultiplexer(reader=reader, writer=writer, registry=registry,
        on_data=lambda command, payload: asyncio.sleep(0), on_pong=received_pong,
        maximum_frame_bytes=16 * 1024)
    task = asyncio.create_task(client.serve())
    try:
        for index in range(9):
            await client.open_stream(parse_tunnel_stream_open(stream_payload(stream_id=f'bounded-open-{index:02d}')))
        await asyncio.wait_for(saturated.wait(), 2)
        assert peak == 8 and not ninth.is_set()
        await client.send_ping(b'0123456789abcdef')
        await asyncio.wait_for(pong.wait(), 1)
        if timeout_checks:
            for _ in range(200):
                if not registry._active:
                    break
                await asyncio.sleep(0.01)
            assert not registry._active and active == 0
            assert endpoint._refresh_slots._value == 8
        else:
            release.set()
            await asyncio.wait_for(ninth.wait(), 2)
        assert peak == 8
        assert not task.done() and all(not item.done() for item in accepted)
        pong.clear()
        await client.send_ping(b'fedcba9876543210')
        await asyncio.wait_for(pong.wait(), 1)
        assert not task.done() and all(not item.done() for item in accepted)
    finally:
        release.set()
        await client.close()
        await asyncio.gather(task, *accepted, return_exceptions=True)
        server.close()
        runtime_server.close()
        await server.wait_closed()
        await runtime_server.wait_closed()
    assert active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ('replace', 'unregister'))
async def test_agent_rejects_stream_if_binding_changes_during_connect(change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """连接期间换代或注销必须拒绝旧流及其排队数据。"""
    from dataclasses import replace
    from workspace_runtime_agent.tunnel import AgentRuntimeBinding, AgentRuntimeBindingRegistry, AgentTunnelEndpoint
    from workspace_runtime_gateway.tunnel import TunnelMultiplexer, TunnelStreamRegistry, parse_tunnel_stream_open

    connected, release, changed, peer_eof, control_after = (asyncio.Event() for _ in range(5))
    payloads = []

    async def runtime(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """记录真实 Runtime 收到的数据及 EOF。"""
        payloads.append(await reader.read())
        peer_eof.set()
        writer.close()
        await writer.wait_closed()

    runtime_server = await asyncio.start_server(runtime, '127.0.0.1', 0)
    port = runtime_server.sockets[0].getsockname()[1]
    binding = AgentRuntimeBinding(workspace_id=WORKSPACE_ID, host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID, lease_id=LEASE_ID, fencing_epoch=7,
        placement_version=3, container_port=3000, local_port=port, state='running')
    bindings = AgentRuntimeBindingRegistry()
    bindings.register(binding)

    class Router:
        """通过同一隧道控制帧改变测试工作区绑定。"""
        async def control_connected(self) -> None:
            """接受控制连接。"""
            return None

        async def control_disconnected(self) -> None:
            """接受控制断开。"""
            return None

        async def handle_host(self, data: bytes) -> None:
            """执行绑定改变并确认后续控制消息仍可到达。"""
            if data == b'change':
                if change == 'replace':
                    bindings.register(replace(binding, fencing_epoch=8))
                else:
                    bindings.unregister(WORKSPACE_ID, fencing_epoch=7)
                changed.set()
            else:
                control_after.set()
            return None

    async def refresh(current: AgentRuntimeBinding) -> int:
        """返回真实测试 Runtime 的当前端口。"""
        return port

    original_connect = asyncio.open_connection

    async def delayed_connect(host: str, target_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """在真实建连后暂停，以确定性触发并发换代。"""
        result = await original_connect(host, target_port)
        if target_port == port:
            connected.set()
            await release.wait()
        return result

    monkeypatch.setattr(asyncio, 'open_connection', delayed_connect)
    endpoint = AgentTunnelEndpoint(bindings=bindings, control_router=Router(),
        maximum_streams_per_host=4, maximum_streams_per_workspace=2,
        maximum_frame_bytes=16 * 1024, maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024, refresh_runtime_port=refresh)
    accepted = []

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """运行真实 Agent 隧道并保留任务以便关闭。"""
        task = asyncio.create_task(endpoint.serve(reader, writer))
        accepted.append(task)
        await task

    server = await asyncio.start_server(accept, '127.0.0.1', 0)
    reader, writer = await original_connect('127.0.0.1', server.sockets[0].getsockname()[1])
    registry = TunnelStreamRegistry(route_resolver=lambda workspace_id: route_binding(),
        maximum_streams_per_host=4, maximum_streams_per_workspace=2,
        maximum_window_bytes=64 * 1024, maximum_frame_bytes=16 * 1024)
    client = TunnelMultiplexer(reader=reader, writer=writer, registry=registry,
        on_data=lambda command, payload: asyncio.sleep(0), maximum_frame_bytes=16 * 1024)
    task = asyncio.create_task(client.serve())
    try:
        stream = await client.open_stream(parse_tunnel_stream_open(stream_payload()))
        await client.send_data(stream.command.stream_id, b'private')
        await asyncio.wait_for(connected.wait(), 2)
        await client.send_control(b'change')
        await asyncio.wait_for(changed.wait(), 2)
        release.set()
        await asyncio.wait_for(peer_eof.wait(), 2)
        assert payloads == [b'']
        for _ in range(100):
            if not registry._active:
                break
            await asyncio.sleep(0.01)
        assert not registry._active
        await client.send_control(b'after')
        await asyncio.wait_for(control_after.wait(), 2)
    finally:
        release.set()
        await client.close()
        await asyncio.gather(task, *accepted, return_exceptions=True)
        server.close()
        runtime_server.close()
        await server.wait_closed()
        await runtime_server.wait_closed()


@pytest.mark.asyncio
async def test_agent_endpoint_bridges_only_registered_loopback_runtime_and_routes_renewal():
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
        AgentTunnelEndpoint,
    )
    from workspace_runtime_gateway.tunnel import (
        RuntimeRouteBinding,
        TunnelMultiplexer,
        TunnelStreamRegistry,
        parse_tunnel_stream_open,
    )
    from workspace_runtime_gateway.control import (
        GatewayTunnelControlSender,
        LeaseRenewalBinding,
    )

    echo_connections = []

    async def echo(reader, writer):
        echo_connections.append(writer.get_extra_info("peername"))
        try:
            while data := await reader.read(16 * 1024):
                writer.write(data.upper())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    echo_server = await asyncio.start_server(echo, "127.0.0.1", 0)
    runtime_port = echo_server.sockets[0].getsockname()[1]
    stale_connections = []

    async def stale(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """记录错误旧端口是否被连接。"""
        stale_connections.append(True)
        writer.close()
        await writer.wait_closed()

    stale_server = await asyncio.start_server(stale, "127.0.0.1", 0)
    stale_runtime_port = stale_server.sockets[0].getsockname()[1]
    events = []
    refreshes = []

    async def refresh_runtime_port(binding):
        refreshes.append(binding.local_port)
        return runtime_port

    async def event(name, binding):
        events.append((name, binding.workspace_id))

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000.0,
        revoke_route=lambda binding: event("revoke", binding),
        fence_runtime=lambda binding: event("fence", binding),
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )
    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            local_port=stale_runtime_port,
            state="running",
        )
    )
    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=lambda command: event("start", command),
        stop_runtime=lambda command: event("stop", command),
    )
    endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=router,
        maximum_streams_per_host=4,
        maximum_streams_per_workspace=2,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
        refresh_runtime_port=refresh_runtime_port,
    )
    endpoint_tasks = []

    async def accept_agent(reader, writer):
        task = asyncio.create_task(endpoint.serve(reader, writer))
        endpoint_tasks.append(task)
        await task

    tunnel_server = await asyncio.start_server(accept_agent, "127.0.0.1", 0)
    tunnel_port = tunnel_server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", tunnel_port)
    responses = []
    response_event = asyncio.Event()

    async def receive(command, payload):
        responses.append((command.stream_id, payload))
        response_event.set()

    gateway_registry = TunnelStreamRegistry(
        route_resolver=lambda workspace_id: RuntimeRouteBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            transport="reverse_tunnel",
        ),
        maximum_streams_per_host=4,
        maximum_streams_per_workspace=2,
        maximum_control_streams_per_host=2,
        maximum_window_bytes=64 * 1024,
        maximum_frame_bytes=16 * 1024,
    )
    gateway = TunnelMultiplexer(
        reader=reader,
        writer=writer,
        registry=gateway_registry,
        on_data=receive,
        maximum_frame_bytes=16 * 1024,
    )
    gateway_task = asyncio.create_task(gateway.serve())
    data_payload = stream_payload(
        stream_id="stream-agent-data-01",
        container_port=3000,
    )
    try:
        data_stream = await gateway.open_stream(parse_tunnel_stream_open(data_payload))
        await gateway.send_data(data_stream.command.stream_id, b"hello runtime")
        await asyncio.wait_for(response_event.wait(), timeout=2)
        assert responses == [("stream-agent-data-01", b"HELLO RUNTIME")]
        assert echo_connections
        assert not stale_connections
        assert refreshes == [stale_runtime_port]

        sender = GatewayTunnelControlSender(
            multiplexer=gateway,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
        )
        await sender.start()
        await sender.send_lease_renewal(
            LeaseRenewalBinding(
                workspace_id=WORKSPACE_ID,
                host_id=HOST_ID,
                lease_id=LEASE_ID,
                fencing_epoch=7,
                placement_version=3,
                expires_at=1180,
            ),
            1300,
        )
        for _ in range(100):
            if watchdog.get(WORKSPACE_ID).expires_at == 1300:
                break
            await asyncio.sleep(0.01)
        assert watchdog.get(WORKSPACE_ID).expires_at == 1300
        await gateway.close()
        for _ in range(100):
            if ("revoke", WORKSPACE_ID) in events:
                break
            await asyncio.sleep(0.01)
        assert ("revoke", WORKSPACE_ID) in events

        reconnect_reader, reconnect_writer = await asyncio.open_connection(
            "127.0.0.1", tunnel_port
        )
        reconnect_gateway = TunnelMultiplexer(
            reader=reconnect_reader,
            writer=reconnect_writer,
            registry=TunnelStreamRegistry(
                route_resolver=lambda workspace_id: RuntimeRouteBinding(
                    workspace_id=WORKSPACE_ID,
                    host_id=HOST_ID,
                    host_instance_id=HOST_INSTANCE_ID,
                    lease_id=LEASE_ID,
                    fencing_epoch=7,
                    placement_version=3,
                    container_port=runtime_port,
                    transport="reverse_tunnel",
                ),
                maximum_streams_per_host=4,
                maximum_streams_per_workspace=2,
                maximum_control_streams_per_host=2,
                maximum_window_bytes=64 * 1024,
                maximum_frame_bytes=16 * 1024,
            ),
            on_data=receive,
            maximum_frame_bytes=16 * 1024,
        )
        reconnect_task = asyncio.create_task(reconnect_gateway.serve())
        reconnect_sender = GatewayTunnelControlSender(
            multiplexer=reconnect_gateway,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
        )
        await reconnect_sender.start()
        await reconnect_sender.send_lease_renewal(
            LeaseRenewalBinding(
                workspace_id=WORKSPACE_ID,
                host_id=HOST_ID,
                lease_id=LEASE_ID,
                fencing_epoch=7,
                placement_version=3,
                expires_at=1300,
            ),
            1480,
        )
        for _ in range(100):
            if watchdog.get(WORKSPACE_ID).expires_at == 1480:
                break
            await asyncio.sleep(0.01)
        assert watchdog.get(WORKSPACE_ID).expires_at == 1480
        await reconnect_gateway.close()
        if not reconnect_task.done():
            reconnect_task.cancel()
        await asyncio.gather(reconnect_task, return_exceptions=True)
    finally:
        stale_server.close()
        await stale_server.wait_closed()
        await gateway.close()
        if not gateway_task.done():
            gateway_task.cancel()
        await asyncio.gather(gateway_task, *endpoint_tasks, return_exceptions=True)
        tunnel_server.close()
        echo_server.close()
        await tunnel_server.wait_closed()
        await echo_server.wait_closed()


def test_agent_binding_registry_rejects_unknown_port_and_stale_epoch():
    from workspace_runtime_agent.tunnel import (
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
        AgentTunnelBindingError,
    )
    from workspace_runtime_gateway.tunnel import parse_tunnel_stream_open

    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
        )
    )
    with pytest.raises(AgentTunnelBindingError, match="port"):
        bindings.resolve_command(
            parse_tunnel_stream_open(stream_payload(container_port=3001))
        )
    with pytest.raises(AgentTunnelBindingError, match="stale"):
        bindings.resolve_command(
            parse_tunnel_stream_open(stream_payload(fencing_epoch=6))
        )


@pytest.mark.asyncio
async def test_agent_control_router_strictly_routes_heartbeat_and_stop_commands():
    from workspace_runtime_contracts import RuntimeStopCommand
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.runtime import RuntimeLifecycleResult
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageError,
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
        encode_heartbeat,
        encode_runtime_stop,
    )

    events = []

    async def ignore(binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )

    async def heartbeat(host_id, host_instance_id, sent_at):
        events.append(("heartbeat", host_id, host_instance_id, sent_at))

    async def stop(command):
        events.append(("stop", command))
        return RuntimeLifecycleResult(
            workspace_id=WORKSPACE_ID,
            state="stopped",
            runtime_id="runtime-0007",
            container_id=None,
            fencing_epoch=7,
            reused=False,
            container_port=3000,
            local_port=49152,
        )

    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
        )
    )
    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=stop,
        heartbeat=heartbeat,
        stop_runtime=stop,
    )
    await router.handle_host(
        encode_heartbeat(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            sent_at=1000,
        ),
    )
    await router.handle_host(
        encode_runtime_stop(
            {
                "request_id": "123e4567-e89b-12d3-a456-426614174030",
                "idempotency_key": "runtime-stop-control-0001",
                "lease_id": LEASE_ID,
                "workspace_id": WORKSPACE_ID,
                "placement_version": 3,
                "fencing_epoch": 7,
                "grace_seconds": 30,
                "reason": "lease_lost",
            },
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
        ),
    )
    assert events[0] == ("heartbeat", HOST_ID, HOST_INSTANCE_ID, 1000)
    assert events[1][0] == "stop"
    assert isinstance(events[1][1], RuntimeStopCommand)
    assert bindings.route(WORKSPACE_ID) is None
    with pytest.raises(ValueError, match="unknown watched lease"):
        watchdog.get(WORKSPACE_ID)

    invalid = json.loads(
        encode_heartbeat(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            sent_at=1000,
        )
    )
    invalid["target_host"] = "127.0.0.1"
    with pytest.raises(AgentControlMessageError, match="fields"):
        await router.handle_host(json.dumps(invalid).encode())


@pytest.mark.asyncio
async def test_host_control_start_registers_runtime_before_any_workspace_route_exists(
    caplog,
):
    from workspace_runtime_contracts import (
        RuntimeStartCommand,
        parse_runtime_start_command,
    )
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.runtime import (
        AgentRuntimeSecretBundleStore,
        RuntimeLifecycleResult,
    )
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageError,
        AgentControlMessageRouter,
        AgentRuntimeBindingRegistry,
    )
    from workspace_runtime_gateway.control import GatewayTunnelControlSender

    runtime_spec = {
        "schema_version": 2,
        "workspace_id": WORKSPACE_ID,
        "owner_user_id": 42,
        "project_id": "123e4567-e89b-12d3-a456-426614174002",
        "image_digest": "sha256:" + "a" * 64,
        "resources": {
            "cpu_millicores": 1000,
            "cpu_weight": 100,
            "memory_high_bytes": 1024**3,
            "memory_max_bytes": 2 * 1024**3,
            "memory_swap_max_bytes": 0,
            "pids_max": 256,
            "nofile_max": 4096,
            "max_runtime_seconds": 3600,
        },
        "volume": {
            "volume_ref": f"workspace-volume://{WORKSPACE_ID}",
            "storage_mode": "node_local",
            "bytes_logical_limit": 10 * 1024**3,
            "inodes_logical_limit": 100_000,
            "single_file_bytes": 2 * 1024**3,
            "tmpfs_bytes": 256 * 1024**2,
            "uid": 1000,
            "gid": 1000,
        },
        "io": {
            "read_bps": 100 * 1024**2,
            "write_bps": 50 * 1024**2,
            "read_iops": 5000,
            "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20 * 1024**2,
            "max_connections": 256,
            "dns_policy": "allowlist",
            "allowed_hosts": ["git.panel.example.com", "panel.example.com"],
            "allowed_ports": [443],
        },
        "secret_files": [{
            "secret_ref": "workspace-secret://runtime/capability/grant-0001",
            "mount_path": "/run/secrets/workspace-capability",
            "mode": 0o400,
        }],
        "environment": {
            "SM_PANEL_PUBLIC_URL": "https://panel.example.com",
            "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "1800",
        },
        "container_port": 3000,
        "base_path": "/",
        "image_pull_policy": "if_not_present",
    }
    canonical_spec = json.dumps(
        runtime_spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    command = parse_runtime_start_command(
        {
            "request_id": "123e4567-e89b-12d3-a456-426614174030",
            "idempotency_key": "runtime-start-control-0001",
            "lease": {
                "lease_id": LEASE_ID,
                "workspace_id": WORKSPACE_ID,
                "placement_id": "123e4567-e89b-12d3-a456-426614174005",
                "placement_version": 3,
                "host_id": HOST_ID,
                "runtime_id": "runtime-0007",
                "holder_gateway_id": "gateway-a",
                "fencing_epoch": 7,
                "state": "acquiring",
                "issued_at": 1000,
                "renewed_at": 1000,
                "expires_at": 1180,
                "config_version": 1,
            },
            "spec": runtime_spec,
            "spec_sha256": hashlib.sha256(canonical_spec).hexdigest(),
        }
    )
    sent = []

    class ControlMultiplexer:
        async def send_control(self, payload):
            sent.append(payload)

    sender = GatewayTunnelControlSender(
        multiplexer=ControlMultiplexer(),
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
    )
    secret_ref = command.spec.secret_files[0].secret_ref
    secret_value = b"workspace-capability-value"
    with pytest.raises(ValueError, match="secret"):
        await sender.send_runtime_start(command)
    await sender.send_runtime_start(
        command,
        secret_values={secret_ref: secret_value},
    )

    forged = json.loads(sent[0])
    forged["host_instance_id"] = "123e4567-e89b-12d3-a456-426614174099"

    events = []
    secret_bundles = AgentRuntimeSecretBundleStore()

    async def ignore(binding):
        return None

    async def start_runtime(value):
        from workspace_runtime_agent.runtime import (
            RuntimeCacheObservation,
            RuntimeStartupObservation,
        )

        resolved = await secret_bundles.consume(value, (secret_ref,))
        events.append((value, resolved))
        return RuntimeLifecycleResult(
            workspace_id=WORKSPACE_ID,
            state="running",
            runtime_id="runtime-0007",
            container_id="container-0007",
            fencing_epoch=7,
            reused=False,
            container_port=3000,
            local_port=49152,
                startup_observations=(
                    RuntimeStartupObservation("volume_mount", 0.25),
                    RuntimeStartupObservation("volume_scan", 0.1),
                    RuntimeStartupObservation("container", 1.25),
                    RuntimeStartupObservation("extension", 0.5),
            ),
            cache_observations=(
                RuntimeCacheObservation("image", "hit"),
                RuntimeCacheObservation("volume", "miss"),
            ),
        )

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    bindings = AgentRuntimeBindingRegistry()

    async def wrong_start_result(value):
        return RuntimeLifecycleResult(
            workspace_id=WORKSPACE_ID,
            state="running",
            runtime_id="runtime-wrong",
            container_id="container-wrong",
            fencing_epoch=7,
            reused=False,
        )

    rejecting_router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=wrong_start_result,
        stop_runtime=ignore,
        secret_bundles=secret_bundles,
    )
    with pytest.raises(AgentControlMessageError, match="Host control identity"):
        await rejecting_router.handle_host(json.dumps(forged).encode())
    malformed_bundle = json.loads(sent[0])
    malformed_bundle["secret_bundle"][0]["content_base64"] = "%%%"
    with pytest.raises(AgentControlMessageError, match="secret bundle"):
        await rejecting_router.handle_host(json.dumps(malformed_bundle).encode())
    with pytest.raises(AgentControlMessageError, match="start result differs"):
        await rejecting_router.handle_host(sent[0])
    assert bindings.route(WORKSPACE_ID) is None
    with pytest.raises(ValueError, match="unknown watched lease"):
        watchdog.get(WORKSPACE_ID)

    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=start_runtime,
        stop_runtime=ignore,
        secret_bundles=secret_bundles,
    )
    assert bindings.route(WORKSPACE_ID) is None
    start_result = json.loads(await router.handle_host(sent[0]))

    assert len(events) == 1
    assert isinstance(events[0][0], RuntimeStartCommand)
    assert events[0][1] == {secret_ref: secret_value}
    wire = json.loads(sent[0])
    assert wire["secret_bundle"][0]["secret_ref"] == secret_ref
    assert "workspace-capability-value" not in sent[0].decode()
    assert bindings.route(WORKSPACE_ID).container_port == 3000
    assert watchdog.get(WORKSPACE_ID).lease_id == LEASE_ID
    assert start_result["reused"] is False
    assert start_result["observability"] == {
        "startup_phases": [
            {"phase": "volume_mount", "duration_seconds": 0.25},
            {"phase": "volume_scan", "duration_seconds": 0.1},
            {"phase": "container", "duration_seconds": 1.25},
            {"phase": "extension", "duration_seconds": 0.5},
        ],
        "cache": [
            {"cache_kind": "image", "result": "hit"},
            {"cache_kind": "volume", "result": "miss"},
        ],
        "failure": None,
        "rollback": None,
    }

    async def failed_start(_value):
        from workspace_runtime_agent.runtime import RuntimePolicyError

        raise RuntimePolicyError("runtime launch failed")

    from workspace_runtime_agent.runtime import (
        RuntimeCacheObservation,
        RuntimeStartupFailureObservation,
        RuntimeStartupObservation,
    )

    failure_observation = RuntimeStartupFailureObservation(
        startup_observations=(
            RuntimeStartupObservation("volume_mount", 0.25),
        ),
        cache_observations=(RuntimeCacheObservation("volume", "miss"),),
        failed_phase="volume_scan",
        failure_duration_seconds=0.5,
        error_type="upstream",
        rollback_result="success",
        rollback_error_type="none",
    )

    failed_router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=RuntimeLeaseWatchdog(
            policy=LeaseLostPolicy(30, 180, 180),
            clock=lambda: 1000,
            revoke_route=ignore,
            fence_runtime=ignore,
        ),
        bindings=AgentRuntimeBindingRegistry(),
        start_runtime=failed_start,
        stop_runtime=ignore,
        take_start_failure=lambda _request_id: failure_observation,
        secret_bundles=AgentRuntimeSecretBundleStore(),
    )
    failed = json.loads(await failed_router.handle_host(sent[0]))

    assert failed["type"] == "runtime_result"
    assert failed["operation"] == "start"
    assert failed["state"] == "failed"
    assert failed["error_code"] == "runtime_start_failed"
    assert failed["observability"] == failure_observation.to_dict()
    assert "Runtime start failed" in caplog.text
    assert f"workspace_id={WORKSPACE_ID}" in caplog.text
    assert "error_type=RuntimePolicyError" in caplog.text
    assert "error_detail=runtime launch failed" in caplog.text
    assert secret_value.decode() not in caplog.text


@pytest.mark.asyncio
async def test_agent_routes_volume_operation_only_when_runtime_binding_is_absent():
    from .test_gateway_management import volume_command
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageError,
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
    )

    async def ignore(_binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    bindings = AgentRuntimeBindingRegistry()
    calls = []

    async def migrate(command):
        calls.append(command)
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "target_config_schema_version": command.target_config_schema_version,
            "target_volume_schema_version": command.target_volume_schema_version,
            "healthcheck_passed": True,
        }

    async def delete(command):
        calls.append(command)
        return {
            "workspace_id": command.workspace_id,
            "recovery_ref": command.recovery_ref,
            "volume_ref": command.volume_ref,
            "deleted": True,
        }

    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=ignore,
        stop_runtime=ignore,
        create_recovery_point=ignore,
        migrate_volume=migrate,
        restore_recovery_point=ignore,
        delete_recovery_point=delete,
    )
    payload = {
        "schema_version": 1,
        "type": "volume_operation",
        "operation": "migrate",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "command": volume_command("migrate"),
    }

    encoded = await router.handle_host(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    )
    result = json.loads(encoded)
    assert result["type"] == "volume_result"
    assert result["ok"] is True
    assert result["result"]["healthcheck_passed"] is True
    assert len(calls) == 1

    delete_payload = {
        **payload,
        "operation": "recovery.delete",
        "command": volume_command("recovery.delete"),
    }
    delete_encoded = await router.handle_host(
        json.dumps(
            delete_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    delete_result = json.loads(delete_encoded)
    assert delete_result["type"] == "volume_result"
    assert delete_result["ok"] is True
    assert delete_result["result"]["deleted"] is True
    assert len(calls) == 2

    bindings.register(
        AgentRuntimeBinding(
            workspace_id=calls[0].workspace_id,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
            local_port=3000,
        )
    )
    with pytest.raises(AgentControlMessageError, match="absent"):
        await router.handle_host(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        )


@pytest.mark.asyncio
async def test_agent_ensure_absent_is_epoch_bound_idempotent_and_unregisters_runtime():
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageError,
        AgentControlMessageRouter,
        AgentRuntimeBinding,
        AgentRuntimeBindingRegistry,
    )

    async def ignore(_binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1000,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    watchdog.register(
        workspace_id=WORKSPACE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_version=3,
        storage_mode="node_local",
        expires_at=1180,
    )
    bindings = AgentRuntimeBindingRegistry()
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
            local_port=3000,
        )
    )
    calls = []

    async def ensure_absent(command):
        calls.append(command)
        return {
            "workspace_id": command.workspace_id,
            "maximum_fencing_epoch": command.maximum_fencing_epoch,
            "absent": True,
        }

    router = AgentControlMessageRouter(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        watchdog=watchdog,
        bindings=bindings,
        start_runtime=ignore,
        stop_runtime=ignore,
        ensure_runtime_absent=ensure_absent,
    )
    payload = {
        "schema_version": 1,
        "type": "runtime_ensure_absent",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "command": {
            "schema_version": 1,
            "request_id": "123e4567-e89b-12d3-a456-426614174071",
            "workspace_id": WORKSPACE_ID,
            "lease_id": LEASE_ID,
            "maximum_fencing_epoch": 7,
            "placement_version": 3,
            "reason": "lease_expired",
        },
    }

    result = json.loads(await router.handle_host(json.dumps(payload).encode()))
    assert result == {
        "schema_version": 1,
        "type": "runtime_absence_result",
        "host_id": HOST_ID,
        "host_instance_id": HOST_INSTANCE_ID,
        "request_id": payload["command"]["request_id"],
        "workspace_id": WORKSPACE_ID,
        "maximum_fencing_epoch": 7,
        "absent": True,
        "error_code": None,
    }
    assert len(calls) == 1
    assert bindings.route(WORKSPACE_ID) is None
    with pytest.raises(ValueError, match="unknown watched lease"):
        watchdog.get(WORKSPACE_ID)

    replay = json.loads(await router.handle_host(json.dumps(payload).encode()))
    assert replay == result
    assert len(calls) == 2

    newer = json.loads(json.dumps(payload))
    newer["command"]["maximum_fencing_epoch"] = 6
    bindings.register(
        AgentRuntimeBinding(
            workspace_id=WORKSPACE_ID,
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            lease_id=LEASE_ID,
            fencing_epoch=7,
            placement_version=3,
            container_port=3000,
            state="running",
            local_port=3000,
        )
    )
    with pytest.raises(AgentControlMessageError, match="newer"):
        await router.handle_host(json.dumps(newer).encode())
