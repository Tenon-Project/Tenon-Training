import asyncio
import hashlib
import json
import tarfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from workspace_image_builder import protocol, service


def recipe():
    return {"code_server": "4.150.0", "packages": [],
            "scripts": {"build": "", "startup": "echo startup", "timeout_seconds": 60}}


def request(arch="arm64", value=None):
    value = recipe() if value is None else value
    return {"arch": arch, "recipe": value, "recipe_hash": protocol.sha(protocol.canonical(value))}


def settings(tmp):
    return {
        "state": str(tmp), "repository": "registry.test/workspace/ide",
        "bases": {"arm64": {"4.150.0": "registry.test/workspace/base@sha256:" + "a"*64}},
        "builders": {"arm64": "arm64-worker"},
        "s3_endpoint": "https://objects.test", "bucket": "evidence",
    }


def manifest():
    raw = protocol.canonical({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                            "config": {"digest": "sha256:" + "d"*64},
                            "layers": [{"digest": "sha256:" + "c"*64}]})
    return raw, "sha256:" + protocol.sha(raw)


@pytest.mark.parametrize("kind,name", [
    ("system", "--no-check-certificate"), ("pip", "-r"), ("npm", "@bad/../../other"),
    ("extension", "anything&&exit"), ("pip", "https://user:secret@host/pkg"),
])
def test_builder_rejects_argument_and_path_injection(kind, name):
    value = recipe()
    value["packages"] = [{"kind": kind, "name": name, "version": None}]
    with pytest.raises(ValueError):
        protocol.validate(str(uuid4()) + ":arm64:1", request(value=value))


def test_builder_rehashes_frozen_recipe_and_single_image():
    job = str(uuid4()) + ":arm64:1"
    body = request()
    protocol.validate(job, body)
    body["recipe"]["scripts"]["startup"] += " tampered"
    with pytest.raises(ValueError):
        protocol.validate(job, body)
    raw, digest = manifest()
    assert protocol.verify_manifest(raw + b"\n", digest) == raw
    with pytest.raises(ValueError):
        protocol.verify_manifest(raw + b" ", digest)
    index = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
    with pytest.raises(ValueError):
        protocol.verify_manifest(index, "sha256:" + protocol.sha(index))


def test_dynamic_base_catalog_remains_operator_owned(tmp_path):
    cfg = settings(tmp_path)
    cfg["base_repositories"] = {"arm64": "registry.test/curated/base"}
    cfg["bases"]["arm64"] = {}
    protocol.validate_settings(cfg)
    cfg["base_repositories"]["arm64"] = cfg["repository"]
    with pytest.raises(ValueError):
        protocol.validate_settings(cfg)


def test_offline_wheelhouse_exact_inventory_and_digest(tmp_path):
    source = tmp_path / "approved"
    source.mkdir()
    name = "six-1.17.0-py2.py3-none-any.whl"
    data = b"test wheel bytes"
    (source / name).write_bytes(data)
    cfg = settings(tmp_path)
    cfg.update(build_network="none", pip_wheelhouse=str(source), pip_wheelhouse_hashes={name: protocol.sha(data)})
    protocol.validate_settings(cfg)
    context = tmp_path / "context"
    context.mkdir()
    service.copy_wheelhouse(cfg, context)
    assert (context / "wheels" / name).read_bytes() == data
    changed = tmp_path / "changed"; changed.mkdir()
    (source / name).write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest mismatch"):
        service.copy_wheelhouse(cfg, changed)
    linked = tmp_path / "linked"; linked.mkdir()
    (source / name).unlink(); (source / name).symlink_to(context / "wheels" / name)
    with pytest.raises((OSError, ValueError)):
        service.copy_wheelhouse(cfg, linked)


def test_manual_base_resolution_pins_the_operator_repository_before_build(monkeypatch, tmp_path):
    folder = tmp_path / (str(uuid4()) + ":arm64:1")
    folder.mkdir()
    cfg = settings(tmp_path)
    cfg["build_network"] = "none"
    cfg["bases"]["arm64"] = {}
    cfg["base_repositories"] = {"arm64": "registry.test/curated/base"}
    service.store(folder / "input.json", {"request": request(), "base": None})
    raw, digest = manifest()
    seen = []
    def run(*args, **_kwargs):
        seen.append(args)
        if args[:2] == ("crane", "digest"):
            assert args[2] == "registry.test/curated/base:4.150.0-arm64"
            return (digest + "\n").encode()
        if args[:2] == ("crane", "manifest"):
            assert args[2] == "registry.test/curated/base@" + digest
            return raw
        # The base is now frozen; reject invalid platform, no build submitted.
        if args[:2] == ("crane", "config"):
            return b'{"os":"linux","architecture":"amd64","config":{"User":"coder"}}'
        raise AssertionError(args)
    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "run_build", lambda *_args, **_kwargs: pytest.fail("wrong-platform base built"))
    monkeypatch.setattr(service, "persist_failed_log", lambda *_args: None)
    service.build(folder, cfg)
    assert json.loads((folder / "input.json").read_bytes())["base"] == "registry.test/curated/base@" + digest
    assert json.loads((folder / "result.json").read_bytes())["state"] == "failed"
    assert len(seen) == 3


@pytest.mark.parametrize("finding,success", [("HIGH", False), ("CRITICAL", False), ("MEDIUM", True)])
def test_builder_records_actual_digest_and_scan_evidence(monkeypatch, tmp_path, finding, success):
    folder = tmp_path / (str(uuid4()) + ":arm64:1")
    folder.mkdir()
    cfg = settings(tmp_path)
    cfg["build_network"] = "none"
    raw, digest = manifest()
    cfg["bases"]["arm64"]["4.150.0"] = "registry.test/workspace/base@" + digest
    service.store(folder / "input.json", {"request": request(), "base": cfg["bases"]["arm64"]["4.150.0"]})
    objects = {}
    cache = tmp_path / "trivy"
    (cache / "db").mkdir(parents=True)
    now = datetime.now(timezone.utc)
    (cache / "db" / "metadata.json").write_text(json.dumps({"UpdatedAt": now.isoformat(), "NextUpdate": (now + timedelta(hours=24)).isoformat()}))
    monkeypatch.setenv("TRIVY_CACHE_DIR", str(cache))

    def fake_build(*args, **kwargs):
        assert "--push" in args and "--platform" in args and "linux/arm64" in args
        assert args[args.index("--network") + 1] == "none"
        metadata = Path(args[args.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": digest}))
        kwargs["log"]("BuildKit #2 DONE 0.3s")

    def fake_run(*args, **kwargs):
        if args[:2] == ("crane", "manifest"):
            return raw + b"\n"
        if args[:2] == ("crane", "config"):
            return json.dumps({"os": "linux", "architecture": "arm64",
                               "config": {"User": "coder", "Entrypoint": ["/opt/tenon/bin/code-server-entrypoint"]}}).encode()
        if args[0] == "trivy" and "--output" in args:
            Path(args[args.index("--output") + 1]).write_text(json.dumps(
                {"Results": [{"Target": "wolfi", "Class": "os-pkgs", "Vulnerabilities": [{"Severity": finding}]}]}))
            return b""
        if args[0] == "trivy":
            return b'{"bomFormat":"CycloneDX","components":[{"name":"demo"}]}'
        if args[:2] == ("crane", "export"):
            with tarfile.open(args[-1], "w") as tar:
                content = {
                    "opt/tenon/environment/package-lock.json": protocol.canonical(
                        dict(code_server="4.150.0", system=[], pip=[], npm=[], extensions=[])),
                    "opt/tenon/environment/startup.sh": b"echo startup",
                }
                for name, data in content.items():
                    item = tarfile.TarInfo(name)
                    item.size = len(data)
                    tar.addfile(item, BytesIO(data))
            return b""
        raise AssertionError(args)

    monkeypatch.setattr(service, "run_build", fake_build)
    monkeypatch.setattr(service, "run", fake_run)
    monkeypatch.setattr(service.boto3, "client", lambda *_args, **_kwargs:
        SimpleNamespace(put_object=lambda **kwargs: objects.update({kwargs["Key"]: kwargs["Body"]})))
    service.build(folder, cfg)
    state = json.loads((folder / "result.json").read_bytes())
    events = json.loads((folder / "events.json").read_bytes())
    assert "BuildKit #2 DONE 0.3s" in events
    assert state["finished_at"]
    assert state["state"] == ("succeeded" if success else "failed")
    assert any(key.endswith("/scan.json") for key in objects)
    if success:
        assert len(objects) == 4
        assert state["image_ref"] == cfg["repository"] + "@" + digest
        assert state["startup_digest"] == "sha256:" + hashlib.sha256(b"echo startup").hexdigest()
    else:
        assert state["error_code"] == "vulnerabilities"
        assert "digest" not in state


def test_http_service_auth_idempotency_and_redacted_cursor(monkeypatch, tmp_path):
    async def exercise():
        cfg = settings(tmp_path)
        token = b"s" * 48
        # Safe task simulation at executor boundary; real HTTP routing and state
        # persistence still run exactly as production.
        def fake_build(directory, _settings):
            frozen = json.loads((directory / "input.json").read_bytes())
            status = {"job_id": directory.name, "arch": "arm64", "state": "failed",
                      "recipe_hash": frozen["request"]["recipe_hash"]}
            service.record_stage(directory, status, "failed")

        monkeypatch.setattr(service, "build", fake_build)
        job = str(uuid4()) + ":arm64:1"
        client = TestClient(TestServer(service.application(cfg, token)))
        await client.start_server()
        auth = {"Authorization": "Bearer " + token.decode()}
        try:
            assert (await client.get("/v1/catalog")).status == 401
            assert (await client.get("/v1/catalog", headers=auth)).status == 200
            base = "/v1/jobs/" + job
            assert (await client.put(base, json=request(), headers=auth)).status == 202
            for _ in range(50):
                contents = await (await client.get(base, headers=auth)).json()
                if contents["state"] == "failed":
                    break
                await asyncio.sleep(.01)
            assert contents["state"] == "failed"
            assert (await client.put(base, json=request(), headers=auth)).status == 200
            changed = recipe()
            changed["scripts"]["startup"] = "changed"
            assert (await client.put(base, json=request(value=changed), headers=auth)).status == 409
            assert (await client.get(base + "/logs?cursor=999", headers=auth)).status == 400
            logs = await (await client.get(base + "/logs?cursor=0", headers=auth)).json()
            assert logs["lines"] == ["构建失败"] and logs["done"]
            assert (await client.get(base + "/verify", headers=auth)).status == 409
        finally:
            await client.close()

    asyncio.run(exercise())


def test_operator_proxy_and_fresh_database_fail_closed(tmp_path):
    cfg = settings(tmp_path)
    cfg["package_proxy"] = "http://172.31.240.3:3128"
    protocol.validate_settings(cfg)
    args = protocol.package_proxy_args(cfg)
    assert "HTTPS_PROXY=http://172.31.240.3:3128" in args
    for value in ("https://172.31.240.3:3128", "http://user:pass@host:3128", "http://host:8080"):
        cfg["package_proxy"] = value
        with pytest.raises(ValueError):
            protocol.validate_settings(cfg)
    cfg["package_proxy"] = "http://172.31.240.3:3128"
    cfg["build_network"] = "none"
    with pytest.raises(ValueError):
        protocol.validate_settings(cfg)
    now = datetime.now(timezone.utc)
    (tmp_path / "db").mkdir()
    metadata = tmp_path / "db" / "metadata.json"
    with pytest.raises(ValueError):
        protocol.validate_scan_database(tmp_path, now)
    metadata.write_text(json.dumps({"UpdatedAt": (now - timedelta(hours=25)).isoformat(),
                                    "NextUpdate": (now - timedelta(hours=1)).isoformat()}))
    with pytest.raises(ValueError):
        protocol.validate_scan_database(tmp_path, now)
    metadata.write_text(json.dumps({"UpdatedAt": (now - timedelta(hours=1)).isoformat(),
                                    "NextUpdate": (now + timedelta(hours=23)).isoformat()}))
    protocol.validate_scan_database(tmp_path, now)


def test_preheated_database_provenance_must_match_raw_files(tmp_path):
    db = tmp_path / "db"
    db.mkdir()
    now = datetime.now(timezone.utc)
    raw = b"test database"
    metadata = json.dumps({"UpdatedAt": (now - timedelta(hours=1)).isoformat(),
                           "NextUpdate": (now + timedelta(hours=23)).isoformat()}).encode()
    (db / "trivy.db").write_bytes(raw)
    (db / "metadata.json").write_bytes(metadata)
    (db / "provenance.json").write_text(json.dumps({"layer_digest": "sha256:" + "a" * 64,
        "db_sha256": hashlib.sha256(raw).hexdigest(), "metadata_sha256": hashlib.sha256(metadata).hexdigest()}))
    protocol.validate_scan_database_provenance(tmp_path)
    (db / "trivy.db").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        protocol.validate_scan_database_provenance(tmp_path)


def test_production_snapshotter_is_explicit_copy_on_write_without_new_privilege():
    from pathlib import Path
    import yaml

    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "deploy/workspace-image-builder/production.compose.example.yml").read_text())
    runner = compose["services"]["workspace-buildkit"]
    flags = [item for item in runner["command"] if item.startswith("--oci-worker-snapshotter=")]
    assert flags == ["--oci-worker-snapshotter=overlayfs"]
    assert not runner.get("privileged", False)
    assert not runner.get("devices")
    assert not any("/var/run/docker.sock" in item for item in runner["volumes"])


def test_managed_build_preserves_immutable_base_runtime_hooks():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    docker = (root / "deploy/code-server/Dockerfile.environment").read_text()
    service = (root / "python/workspace_image_builder/service.py").read_text()
    assert "FROM ${WORKSPACE_BASE} AS trusted_runtime" in docker
    assert "COPY --from=trusted_runtime --chmod=0555 /opt/tenon/bin/code-server-entrypoint" in docker
    assert "COPY --from=trusted_runtime --chmod=0555 /opt/tenon/bin/run-startup.py" in docker
    assert "cmp /opt/tenon/bin/code-server-entrypoint /run/tenon-base-runtime/code-server-entrypoint" in docker
    assert "COPY --chmod=0555 entrypoint.sh" not in docker
    assert 'ASSETS / "entrypoint.sh"' not in service
    assert 'ASSETS / "run_startup.py"' not in service


@pytest.mark.parametrize("kind,pin,valid", [
    ("system", "2.43.0-1ubuntu7.3", True),
    ("system", "1:2.43.0-1ubuntu7.3+build~noble", True),
    ("system", "1:-unsafe", False), ("system", "1:2:3", False),
    ("system", "1:2/../foo", False), ("system", "1:2=3", False),
    ("system", "1:2 " , False), ("system", "1:" + "2"*127, False),
    ("pip", "1:2.0", False), ("npm", "1:2.0", False),
    ("extension", "1:2.0", False),
])
def test_system_only_epoch_pin_format(kind, pin, valid):
    value = recipe()
    name = "libstdc++6" if kind == "system" else "vendor.pkg"
    value["packages"] = [{"kind": kind, "name": name, "version": pin}]
    if valid:
        protocol.validate(str(uuid4()) + ":arm64:1", request(value=value))
    else:
        with pytest.raises(ValueError):
            protocol.validate(str(uuid4()) + ":arm64:1", request(value=value))
