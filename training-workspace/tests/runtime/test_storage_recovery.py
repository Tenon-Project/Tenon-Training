"""受限存储恢复文件、HTTP 与启动边界回归。"""
from __future__ import annotations

import io
import tarfile
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from .test_agent_runtime import IMAGE_DIGEST, WORKSPACE_ID, runtime_spec_payload, start_payload


@pytest.fixture
def recovery_files(tmp_path):
    from workspace_runtime_agent.storage_recovery import RecoveryFiles
    root = tmp_path / "volume"
    root.mkdir()
    (root / "project").mkdir()
    (root / "project" / "weights.bin").write_bytes(b"training-weights" * 1024)
    (root / "project" / "keep.txt").write_text("preserve")
    other = tmp_path / "outside"
    other.write_text("do-not-touch")
    (root / "outside-link").symlink_to(other)
    files = RecoveryFiles(root)
    try:
        yield files, root, other
    finally:
        files.close()


def test_recovery_list_download_and_explicit_delete(recovery_files):
    from workspace_runtime_agent.storage_recovery import RecoveryError
    files, root, outside = recovery_files
    entries, more = files.list()
    assert not more and {item.kind for item in entries} == {"directory", "symlink"}
    project = next(item for item in entries if item.name == "project")
    items, _ = files.list(project.token)
    weights = next(item for item in items if item.name == "weights.bin")
    with files.open_file(weights.token) as handle:
        assert handle.read() == (root / "project" / "weights.bin").read_bytes()
    with pytest.raises(RecoveryError, match="confirmation"):
        files.delete(weights.token, "wrong")
    assert (root / "project" / "weights.bin").exists()
    files.delete(weights.token, files.csrf)
    files.delete(weights.token, files.csrf)  # 重放不影响其他条目。
    assert not (root / "project" / "weights.bin").exists()
    assert (root / "project" / "keep.txt").read_text() == "preserve"
    assert outside.read_text() == "do-not-touch"


def test_recovery_rejects_stale_and_cross_root_links(recovery_files):
    from workspace_runtime_agent.storage_recovery import RecoveryError
    files, root, outside = recovery_files
    entries, _ = files.list()
    link = next(item for item in entries if item.kind == "symlink")
    with pytest.raises(RecoveryError):
        with files.open_file(link.token):
            pass
    with pytest.raises(RecoveryError):
        files.list(link.token)
    with pytest.raises(RecoveryError):
        files.describe(link.token[:-1] + ("A" if link.token[-1] != "A" else "B"))
    files.delete(link.token, files.csrf)
    assert outside.read_text() == "do-not-touch"
    project = next(item for item in entries if item.name == "project")
    items, _ = files.list(project.token)
    old = next(item for item in items if item.name == "keep.txt")
    (root / "project" / "keep.txt").write_text("new-generation-data")
    with pytest.raises(RecoveryError, match="changed"):
        files.delete(old.token, files.csrf)
    assert (root / "project" / "keep.txt").read_text() == "new-generation-data"


def test_recovery_directory_archive_streams_without_workspace_copy(recovery_files):
    files, root, _outside = recovery_files
    entries, _ = files.list()
    project = next(item for item in entries if item.name == "project")
    output = io.BytesIO()
    files.archive(project.token, output)
    with tarfile.open(fileobj=io.BytesIO(output.getvalue())) as archive:
        assert archive.extractfile("project/keep.txt").read() == b"preserve"
        assert archive.extractfile("project/weights.bin").read() == b"training-weights" * 1024
    assert set(item.name for item in root.iterdir()) == {"project", "outside-link"}


def test_recovery_http_only_allows_browse_download_confirm_delete(recovery_files):
    from workspace_runtime_agent.storage_recovery import RecoveryServer
    files, root, _outside = recovery_files
    server = RecoveryServer(0, files, 16 << 20)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}/"
    try:
        assert urlopen(base + "healthz", timeout=3).read() == b"ok"
        root_html = urlopen(base, timeout=3).read().decode()
        assert "Workspace storage recovery" in root_html and "Delete" in root_html
        project = next(item for item in files.list()[0] if item.name == "project")
        weight = next(item for item in files.list(project.token)[0] if item.name == "weights.bin")
        response = urlopen(base + "download?" + urlencode({"id": weight.token}), timeout=3)
        assert response.headers["Content-Disposition"].startswith("attachment")
        assert response.read() == b"training-weights" * 1024
        with pytest.raises(HTTPError) as upload:
            urlopen(Request(base + "upload", data=b"inject", method="POST"), timeout=3)
        assert upload.value.code == 405
        with pytest.raises(HTTPError) as invalid:
            urlopen(Request(base + "delete", data=urlencode({"id": weight.token, "csrf": "wrong"}).encode()), timeout=3)
        assert invalid.value.code == 409 and (root / "project" / "weights.bin").exists()
        assert "Confirm permanent deletion" in urlopen(base + "confirm?" + urlencode({"id": weight.token}), timeout=3).read().decode()
        urlopen(Request(base + "delete", data=urlencode({"id": weight.token, "csrf": files.csrf}).encode()), timeout=3).read()
        assert not (root / "project" / "weights.bin").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_recovery_plan_uses_agent_script_without_secrets_or_ide():
    from workspace_runtime_agent.runtime import AgentRuntimePolicy, DockerRuntimePlanCompiler, WorkspaceVolumeMount, RuntimePolicyError
    from workspace_runtime_contracts import parse_runtime_start_command
    from src.apps.core.runtime_control.contracts import ContractValidationError
    spec = runtime_spec_payload()
    spec["plugin_environment"] = {"SM_WORKSPACE_RECOVERY_LIMIT_BYTES": str(16 << 20)}
    spec["network"].update(dns_policy="deny_all", allowed_hosts=[], allowed_ports=[])
    command = parse_runtime_start_command(start_payload(spec=spec))
    mount = WorkspaceVolumeMount(WORKSPACE_ID, spec["volume"]["volume_ref"], f"/srv/workspaces/{WORKSPACE_ID}", "/dev/loop7", 7)
    policy = AgentRuntimePolicy("/usr/bin/docker", ((IMAGE_DIGEST, f"registry.example.com/ide@{IMAGE_DIGEST}"),), "sm-workspace",
                                require_ipc=False, storage_recovery_script="/srv/tenon/control/storage-recovery.py")
    plan = DockerRuntimePlanCompiler(policy).compile(command, mount)
    assert plan.storage_recovery and plan.argv[-3:] == ("python3", "-I", "/opt/tenon-storage-recovery.py")
    assert not any(arg.startswith("VSCODE_OPTIONS=") for arg in plan.argv)
    assert not any("tenon-build" in arg for arg in plan.argv)
    assert "SM_WORKSPACE_TMP_BIND=1" not in plan.argv
    assert any(arg.startswith("/tmp:rw,noexec,nosuid,nodev") for arg in plan.argv)
    from dataclasses import replace
    with pytest.raises(RuntimePolicyError, match="tmp mount binding"):
        DockerRuntimePlanCompiler(policy).compile(
            command, replace(mount, runtime_tmp_path=f"/srv/control/runtime-tmp/{WORKSPACE_ID}"),
        )
    assert "sm.workspace.storage_recovery=true" in plan.argv
    assert "SM_EGRESS_ALLOWED_HOSTS=" in plan.egress_proxy_argv
    assert not plan.secret_mounts and not plan.broker_argv
    assert not any("dst=/run/secrets" in arg or "dst=/run/tenon" in arg for arg in plan.argv)
    unsafe = runtime_spec_payload()
    unsafe["plugin_environment"]["SM_WORKSPACE_RECOVERY_LIMIT_BYTES"] = str(16 << 20)
    with pytest.raises(ContractValidationError, match="restricted storage recovery"):
        parse_runtime_start_command(start_payload(spec=unsafe))


def test_managed_image_reference_only_under_fixed_registry():
    from workspace_runtime_agent.runtime import AgentRuntimePolicy, RuntimePolicyError
    old = AgentRuntimePolicy("/usr/bin/docker", ((IMAGE_DIGEST, f"registry.example.com/legacy@{IMAGE_DIGEST}"),), "sm-workspace")
    unknown = "sha256:" + "b" * 64
    assert old.image_reference(unknown) is None
    managed = AgentRuntimePolicy("/usr/bin/docker", old.image_references, "sm-workspace", managed_image_repository="127.0.0.1:15090/tenon/ide")
    assert managed.image_reference(unknown) == f"127.0.0.1:15090/tenon/ide@{unknown}"
    assert managed.image_reference("other/repo:latest") is None
    assert managed.image_reference(IMAGE_DIGEST) == old.image_reference(IMAGE_DIGEST)
    for value in ("https://registry.example.org/ide", "registry.example.org/ide:latest", "registry.example.org/../ide", "x:99999/ide"):
        with pytest.raises(RuntimePolicyError):
            AgentRuntimePolicy("/usr/bin/docker", old.image_references, "sm-workspace", managed_image_repository=value)


def test_managed_named_volume_refuses_geometry_change_before_attach(tmp_path):
    from types import SimpleNamespace
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeGeometry, ManagedVolumeLayout
    from workspace_runtime_agent.volumes import WorkspaceVolumeController, VolumeFenceError
    from workspace_runtime_contracts import parse_runtime_spec
    from .test_agent_volumes import FakeManagedVolumeBackend
    layout = ManagedVolumeLayout.from_data_root(tmp_path / "runtime")
    backend = FakeManagedVolumeBackend(layout)
    backend.uses_docker_named_volumes = True
    old = ManagedVolumeGeometry(20 * 1024**3, 500000)
    backend.read_record = lambda _workspace: SimpleNamespace(geometry=old)
    controller = WorkspaceVolumeController(layout=layout, managed_backend=backend)
    value = runtime_spec_payload()
    value["volume"]["bytes_logical_limit"] = 10 * 1024**3
    value["plugin_environment"]["SM_WORKSPACE_ENVIRONMENT_MANAGED"] = "1"
    spec = parse_runtime_spec(value)
    with pytest.raises(VolumeFenceError, match="does not support an enforceable capacity change"):
        controller._fence_and_mount(spec, 7)
    assert backend.attach_calls == []
