"""Runtime Agent 部署前置检查测试：具名卷能力门、金丝雀校验与镜像不可变性。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import importlib.util
import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root
DIGEST = "sha256:" + "a" * 64
IMAGE_DIGEST = "sha256:" + "b" * 64


def _load_preflight_module():
    """按文件路径加载 deploy 目录下的 preflight.py 模块。

    Returns:
        已执行的 workspace_runtime_deployment_preflight 模块对象。

    Raises:
        RuntimeError: 模块规格或加载器不可用时。
    """
    module_name = "workspace_runtime_deployment_preflight"
    module_path = PLUGIN_ROOT / "deploy/workspace-runtime-agent/preflight.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load Runtime Agent preflight module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


PREFLIGHT = _load_preflight_module()


def _host_capabilities(**overrides) -> dict[str, object]:
    """构造一份满足具名卷模式要求的宿主能力字典。

    Args:
        **overrides: 需要覆盖默认字段的键值。

    Returns:
        含平台、cgroup 版本与控制器、Docker 与文件系统信息的能力字典。
    """
    capabilities: dict[str, object] = {
        "platform": "linux",
        "cgroup_version": 2,
        "cgroup_controllers": ["cpu", "io", "memory", "pids"],
        "docker_os_type": "linux",
        "docker_cgroup_version": "2",
        "workspace_filesystem": "ext4",
        "workspace_mount_options": ["rw"],
    }
    capabilities.update(overrides)
    return capabilities


def _managed_volume_canary(**overrides) -> dict[str, object]:
    """构造一份全部通过的金丝雀检测结果。

    Args:
        **overrides: 需要覆盖默认字段的键值。

    Returns:
        含标签校验、布局初始化、跨容器持久化等结论的结果字典。
    """
    result: dict[str, object] = {
        "schema_version": 2,
        "maintenance_id": "123e4567-e89b-12d3-a456-426614174099",
        "format_version": "managed-volume.v1",
        "label_verified": True,
        "workspace_layout_initialized": True,
        "cross_container_persistence": True,
        "usage_measured": True,
        "remount": True,
        "crash_recovery": True,
        "cleanup_verified": True,
    }
    result.update(overrides)
    return result


def _write(path: Path, value: str, mode: int = 0o600) -> None:
    """写入文本内容并把文件权限设为指定模式。

    Args:
        path: 目标文件路径。
        value: 写入的文本内容。
        mode: 文件权限模式，默认仅属主可读写。
    """
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)


def _fixture(
    tmp_path: Path,
    *,
    security_mode: str = "trusted_single_tenant",
) -> tuple[Path, Path]:
    """铺出注册材料、镜像目录、数据根与部署 env 文件。

    Args:
        tmp_path: pytest 临时目录。
        security_mode: 部署 env 中声明的安全模式。

    Returns:
        ``(部署 env 路径, 注册目录路径)`` 二元组。
    """
    enrollment = tmp_path / "enrollment"
    enrollment.mkdir(mode=0o700)
    _write(enrollment / "ca.pem", "test-ca\n", 0o644)
    _write(enrollment / "agent.pem", "test-agent-cert\n", 0o644)
    _write(enrollment / "agent.key", "test-agent-key\n", 0o600)
    _write(
        enrollment / "workspace-runtime.env",
        "\n".join(
            (
                "WORKSPACE_RUNTIME_HOST_ID=123e4567-e89b-12d3-a456-426614174070",
                "WORKSPACE_RUNTIME_HOST_INSTANCE_ID=123e4567-e89b-12d3-a456-426614174071",
                f"WORKSPACE_RUNTIME_AGENT_DIGEST={DIGEST}",
                "WORKSPACE_GATEWAY_SERVER_NAME=runtime-gateway.internal",
                "WORKSPACE_GATEWAY_HOST=panel.example.com",
                "WORKSPACE_GATEWAY_CERTIFICATE_SHA256=" + "c" * 64,
                "WORKSPACE_GATEWAY_CONTROL_PORT=8443",
                f"WORKSPACE_RUNTIME_CA_FILE={enrollment / 'ca.pem'}",
                f"WORKSPACE_AGENT_CERTIFICATE_FILE={enrollment / 'agent.pem'}",
                f"WORKSPACE_AGENT_PRIVATE_KEY_FILE={enrollment / 'agent.key'}",
            )
        )
        + "\n",
    )
    catalog = tmp_path / "image-catalog.json"
    _write(
        catalog,
        json.dumps(
            {
                "schema_version": 1,
                "images": [
                    {
                        "digest": IMAGE_DIGEST,
                        "reference": f"registry.example.com/code-server@{IMAGE_DIGEST}",
                    }
                ],
            }
        ),
        0o644,
    )
    (tmp_path / "runtime-data").mkdir(mode=0o700)
    deployment = tmp_path / "runtime-agent.env"
    _write(
        deployment,
        "\n".join(
            (
                f"WORKSPACE_RUNTIME_AGENT_IMAGE=registry.example.com/runtime-agent@{DIGEST}",
                f"WORKSPACE_RUNTIME_ENROLLMENT_DIR={enrollment}",
                f"WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE={catalog}",
                f"WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH={tmp_path / 'runtime-data'}",
                "WORKSPACE_RUNTIME_IPC_VOLUME_NAME=tenon_workspace_runtime_ipc",
                f"WORKSPACE_RUNTIME_SECURITY_MODE={security_mode}",
            )
        )
        + "\n",
    )
    return deployment, enrollment


def test_runtime_agent_preflight_accepts_only_digest_bound_enrollment(tmp_path):
    """验证前置检查通过时回传摘要绑定的载荷，且注册目录保持 0700。"""
    deployment, enrollment = _fixture(tmp_path)
    payload = PREFLIGHT.preflight(
        deployment,
        probe_host=lambda _data_root: _host_capabilities(),
        probe_managed_volume=lambda _data_root, _image: _managed_volume_canary(),
    )

    assert payload == {
        "agent_digest": DIGEST,
        "gateway_host": "panel.example.com",
        "gateway_port": 8443,
        "host_capabilities": _host_capabilities(),
        "managed_volume_canary": _managed_volume_canary(),
        "host_id": "123e4567-e89b-12d3-a456-426614174070",
        "security_mode": "trusted_single_tenant",
    }
    assert stat.S_IMODE(enrollment.stat().st_mode) == 0o700


def test_runtime_agent_preflight_rejects_unsafe_ipc_volume_name(tmp_path):
    """验证 IPC 卷名含路径穿越片段时被拒绝。"""
    deployment, _enrollment = _fixture(tmp_path)
    deployment.write_text(
        deployment.read_text(encoding="utf-8").replace(
            "WORKSPACE_RUNTIME_IPC_VOLUME_NAME=tenon_workspace_runtime_ipc",
            "WORKSPACE_RUNTIME_IPC_VOLUME_NAME=../runtime-ipc",
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="IPC volume name"):
        PREFLIGHT.preflight(
            deployment,
            probe_host=lambda _data_root: _host_capabilities(),
            probe_managed_volume=lambda _data_root, _image: _managed_volume_canary(),
        )


def test_named_volume_runtime_agent_preflight_requires_linux_cgroup_v2_not_xfs_quota(
    tmp_path,
):
    """验证具名卷模式要求 Linux 与 cgroup v2（含 pids 控制器），并拒绝 Docker 侧 cgroup v1。"""
    deployment, _enrollment = _fixture(tmp_path)

    for capabilities, message in (
        (_host_capabilities(platform="darwin"), "Linux"),
        (_host_capabilities(cgroup_version=1), "cgroup v2"),
        (
            _host_capabilities(cgroup_controllers=["cpu", "io", "memory"]),
            "cgroup controller: pids",
        ),
        (_host_capabilities(docker_cgroup_version="1"), "Docker cgroup v2"),
    ):
        try:
            PREFLIGHT.preflight(
                deployment,
                probe_host=lambda _data_root, value=capabilities: value,
                probe_managed_volume=(
                    lambda _data_root, _image: _managed_volume_canary()
                ),
            )
        except ValueError as error:
            assert message in str(error)
        else:
            raise AssertionError(f"preflight accepted unsafe capabilities: {capabilities}")


def test_named_volume_runtime_agent_preflight_rejects_hostile_multi_tenant(
    tmp_path,
):
    """验证具名卷模式拒绝敌多租安全模式，且在探测之前就拒绝。"""
    deployment, _enrollment = _fixture(
        tmp_path,
        security_mode="hostile_multi_tenant",
    )

    probes: list[str] = []
    try:
        PREFLIGHT.preflight(
            deployment,
            probe_host=lambda _data_root: probes.append("host") or _host_capabilities(),
            probe_managed_volume=lambda _data_root, _image: (
                probes.append("volume") or _managed_volume_canary()
            ),
        )
    except ValueError as error:
        assert "named volume" in str(error)
        assert "hostile_multi_tenant" in str(error)
    else:
        raise AssertionError("named-volume preflight accepted hostile_multi_tenant")
    assert probes == []


def test_runtime_agent_preflight_accepts_common_local_filesystem_names(
    tmp_path,
):
    """验证常见本地文件系统名（ext4/btrfs/xfs/f2fs）均被接受并原样回传。"""
    deployment, _enrollment = _fixture(tmp_path)
    for filesystem in ("ext4", "btrfs", "xfs", "f2fs"):
        capabilities = _host_capabilities(workspace_filesystem=filesystem)
        result = PREFLIGHT.preflight(
            deployment,
            probe_host=lambda _data_root, value=capabilities: value,
            probe_managed_volume=(
                lambda _data_root, _image: _managed_volume_canary()
            ),
        )
        assert result["host_capabilities"]["workspace_filesystem"] == filesystem


def test_runtime_agent_preflight_rejects_incomplete_or_failed_volume_canary(tmp_path):
    """验证金丝雀结论为失败或缺项时前置检查被拒绝。"""
    deployment, _enrollment = _fixture(tmp_path)
    for canary in (
        _managed_volume_canary(label_verified=False),
        {
            key: value
            for key, value in _managed_volume_canary().items()
            if key != "remount"
        },
    ):
        try:
            PREFLIGHT.preflight(
                deployment,
                probe_host=lambda _data_root: _host_capabilities(),
                probe_managed_volume=lambda _data_root, _image, value=canary: value,
            )
        except ValueError as error:
            assert "canary" in str(error)
        else:
            raise AssertionError("preflight accepted an incomplete volume canary")


def test_runtime_agent_host_probe_rejects_non_linux_before_mount_or_docker(
    tmp_path,
    monkeypatch,
):
    """验证非 Linux 宿主在挂载与 Docker 探测之前就快速失败。"""
    monkeypatch.setattr(PREFLIGHT.sys, "platform", "darwin")

    try:
        PREFLIGHT._probe_host_capabilities(tmp_path)
    except ValueError as error:
        assert "requires a Linux Host" in str(error)
    else:
        raise AssertionError("preflight probed a non-Linux Host")


def test_runtime_agent_preflight_rejects_mutable_or_mismatched_agent_image(tmp_path):
    """验证 CLI 入口拒绝可变标签与与注册材料不一致的 Agent 镜像，退出码为 2。"""
    deployment, _enrollment = _fixture(tmp_path)
    original = deployment.read_text(encoding="utf-8")

    for image, message in (
        ("registry.example.com/runtime-agent:latest", "immutable sha256 digest"),
        (
            "registry.example.com/runtime-agent@sha256:" + "d" * 64,
            "differs from enrollment",
        ),
    ):
        deployment.write_text(
            re.sub(
                r"^WORKSPACE_RUNTIME_AGENT_IMAGE=.*$",
                f"WORKSPACE_RUNTIME_AGENT_IMAGE={image}",
                original,
                flags=re.MULTILINE,
            ),
            encoding="utf-8",
        )
        deployment.chmod(0o600)
        result = subprocess.run(
            [
                sys.executable,
                str(PLUGIN_ROOT / "deploy/workspace-runtime-agent/preflight.py"),
                "--deployment-env",
                str(deployment),
            ],
            cwd=PLUGIN_ROOT,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 2
        assert message in result.stderr


def test_remote_runtime_agent_compose_renders_with_enrolled_host_files(tmp_path):
    """验证 docker compose 能用已注册的宿主材料成功渲染部署编排。"""
    deployment, _enrollment = _fixture(tmp_path)
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(deployment),
            "-f",
            str(PLUGIN_ROOT / "deploy/workspace-runtime-agent/docker-compose.yml"),
            "config",
            "--quiet",
        ],
        cwd=PLUGIN_ROOT,
        text=True,
        capture_output=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
