from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
from unittest.mock import call

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "code-server"


def _loader(name):
    spec = importlib.util.spec_from_file_location(name, DEPLOY / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("release", "manager"), [("ID=wolfi", "apk"), ('ID="ubuntu"', "apt")])
def test_only_supported_runtime_package_managers(tmp_path, release, manager):
    path = tmp_path / "os-release"
    path.write_text("NAME=Runtime\n" + release + "\n")
    assert _loader("install_environment").system_package_manager(path) == manager
    path.write_text("ID=debian\n")
    with pytest.raises(ValueError, match="Unsupported workspace"):
        _loader("install_environment").system_package_manager(path)


def test_ubuntu_package_install_preserves_pins_and_scope(tmp_path, monkeypatch):
    from unittest.mock import Mock
    module = _loader("install_environment")
    monitor = Mock()
    monkeypatch.setattr(module, "system_package_manager", lambda: "apt")
    monkeypatch.setattr(module.subprocess, "run", monitor)
    cache = tmp_path / "lists"
    cache.mkdir()
    (cache / "index").write_text("index")
    (cache / "partial").mkdir()
    outside = tmp_path / "other-data"
    outside.write_text("preserve")
    (cache / "symlink").symlink_to(outside)
    module.install_system_packages([], cache)
    monitor.assert_not_called()
    module.install_system_packages(["libffi8=3.4.6-1build1", "libstdc++6=1:14.2.0-4ubuntu2~24.04", "curl"], cache)
    args = [c.args[0] for c in monitor.call_args_list]
    assert args == [
        ["apt-get", "-o", "APT::Update::Error-Mode=any", "update"],
        ["apt-get", "install", "-y", "--no-install-recommends", "--no-remove", "--", "libffi8=3.4.6-1build1", "libstdc++6=1:14.2.0-4ubuntu2~24.04", "curl"],
        ["apt-get", "clean"],
    ]
    assert all(c.kwargs["check"] and c.kwargs["env"]["DEBIAN_FRONTEND"] == "noninteractive"
               for c in monitor.call_args_list)
    assert not (cache / "index").exists()
    assert (cache / "partial").is_dir()
    assert (cache / "symlink").is_symlink() and outside.read_text() == "preserve"


def test_wolfi_system_package_install_and_inventory_unchanged(monkeypatch):
    from unittest.mock import Mock
    module = _loader("install_environment")
    monitor = Mock()
    monkeypatch.setattr(module, "system_package_manager", lambda: "apk")
    monkeypatch.setattr(module.subprocess, "run", monitor)
    module.install_system_packages(["git=2.56.1-r4"])
    assert monitor.call_args == call(["apk", "add", "--no-cache", "git=2.56.1-r4"], check=True)
    inventory = Mock(return_value=["git-2.56.1-r4"])
    monkeypatch.setattr(module, "command_lines", inventory)
    assert module.system_package_inventory() == ["git-2.56.1-r4"]
    inventory.assert_called_once_with(["apk", "info", "-v"])


def test_ubuntu_inventory_includes_standalone_python_and_git_lfs(monkeypatch):
    module = _loader("install_environment")
    monkeypatch.setattr(module, "system_package_manager", lambda: "apt")
    args = []
    def command(command):
        args.append(command)
        return ["record"]
    monkeypatch.setattr(module, "command_lines", command)
    assert module.system_package_inventory() == ["record", "record", "record"]
    assert args[0][:2] == ["dpkg-query", "-W"]
    assert args[1] == ["git-lfs", "version"]
    assert args[2] == [module.sys.executable, "--version"]


def test_runtime_ubuntu_is_explicit_native_candidate():
    source = (DEPLOY / "Dockerfile").read_text()
    assert "ARG CODE_SERVER_RUNTIME_FLAVOR=wolfi" in source
    assert "ARG CODE_SERVER_UBUNTU_BASE_IMAGE=ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09" in source
    assert "ARG CODE_SERVER_UBUNTU_PYTHON_IMAGE=python:3.13.18-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7" in source
    ubuntu = source.split("FROM ${CODE_SERVER_UBUNTU_BASE_IMAGE} AS runtime-ubuntu", 1)[1].split("FROM runtime-${CODE_SERVER_RUNTIME_FLAVOR}", 1)[0]
    assert "COPY --from=ubuntu-python /usr/local /usr/local" in ubuntu
    assert "COPY --from=ubuntu-git-lfs /usr/bin/git-lfs /usr/local/bin/git-lfs" in ubuntu
    assert "apt-get update" in ubuntu and "apt-get upgrade" in ubuntu
    assert "--allow-unauthenticated" not in ubuntu
    assert 'git-lfs version | grep -F' in ubuntu and 'ldd /usr/local/bin/git-lfs' in ubuntu
    assert "git-lfs=3.8.1-r5" in source
    assert "/usr/bin/python3.13" in ubuntu and "sys.version_info[:3] == (3,13,18)" in ubuntu
    assert "if grep -F 'not found'" in ubuntu
    assert "1000:1000" in ubuntu and "65532" in ubuntu
    assert 'chmod a-s' in ubuntu and 'test -z' in ubuntu
    assert "ubuntu:24.04" in source and "FROM runtime-${CODE_SERVER_RUNTIME_FLAVOR}" in source
    common = source.split("FROM runtime-${CODE_SERVER_RUNTIME_FLAVOR}", 1)[1]
    assert "security-runtime-preflight.mjs" in common
    assert common.rfind("USER coder") > common.rfind("USER root")
    assert 'ENTRYPOINT ["/opt/tenon/bin/code-server-entrypoint"]' in common


def test_pypi_wheel_variant_when_verified_input_is_available(tmp_path):
    source = os.environ.get("TENON_TEST_PYPI_WHEEL")
    if not source:
        pytest.skip("set TENON_TEST_PYPI_WHEEL to the exact publisher-attested wheel")
    module = _loader("harden_pip_wheel")
    import hashlib
    import zipfile
    original = Path(source)
    assert hashlib.sha256(original.read_bytes()).hexdigest() == module.PYPI_SHA
    modified = tmp_path / "pip-26.3.1-py3-none-any.whl"
    module.patch(original, modified)
    with zipfile.ZipFile(modified) as wheel:
        names = set(wheel.namelist())
        assert module.LEGACY not in names
        assert not any(name.startswith(module.VENDORED + "/") for name in names)
        assert module.PREFIX + "TENON-PATCH-SETUPTOOLS-LICENSE.txt" in names
        assert module.PYPI_SHA in wheel.read(module.PREFIX + "TENON-PATCH.txt").decode()


@pytest.mark.parametrize("atom", ["curl-", "curl+", "--allow-unauthenticated", "curl:arm64", "curl/noble", "curl=1:2:3", "curl=1:-unsafe", "curl=1:2-", "curl=1:2+", "curl=1:2=3", "curl=", "curl=1:2\n", "a*", "a?", "a b", "curl=1:" + "2"*127])
def test_ubuntu_package_manager_rejects_action_or_non_atom_before_apt(monkeypatch, atom):
    from unittest.mock import Mock
    module = _loader("install_environment")
    monitor = Mock()
    monkeypatch.setattr(module, "system_package_manager", lambda: "apt")
    monkeypatch.setattr(module.subprocess, "run", monitor)
    with pytest.raises(ValueError, match="Invalid Ubuntu package"):
        module.install_system_packages([atom])
    monitor.assert_not_called()
