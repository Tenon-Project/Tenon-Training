"""Executable checks for the private, hard-quota-backed tool scratch policy."""

from __future__ import annotations

import functools
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from src.tests.plugin_modules import REPOSITORY_ROOT


DEPLOY = REPOSITORY_ROOT / "src/plugins/training/training-workspace/deploy/code-server"
ENTRYPOINT = DEPLOY / "entrypoint.sh"


def _setup_script() -> str:
    source = ENTRYPOINT.read_text(encoding="utf-8")
    start = source.index("configure_workspace_tool_storage() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    return "set -eu\nworkspace_home=$HOME\n" + source[start:end] + "\nconfigure_workspace_tool_storage\n"


def _configured_home(home: Path, **overrides: str) -> dict[str, str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    env.update(overrides)
    result = subprocess.run(
        ["sh", "-c", _setup_script() + "exec python3 -I -c 'import os,json;print(json.dumps(dict(os.environ)))'"],
        env=env, check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def test_workspace_tool_storage_defaults_are_private_and_persist_under_hard_quota_volume(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = _configured_home(
        home, PIP_CACHE_DIR="/var/cache/tenon-build/pip",
        UV_CACHE_DIR="/var/cache/tenon-build/uv",
    )
    root = home / ".tenon-tools"
    expected = {
        "TMPDIR": root / "tmp",
        "TMP": root / "tmp",
        "TEMP": root / "tmp",
        "PIP_CACHE_DIR": root / "pip",
        "UV_CACHE_DIR": root / "uv",
    }
    for key, path in expected.items():
        assert Path(env[key]) == path
        assert path.is_dir() and not path.is_symlink()
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert env["PATH"].split(os.pathsep)[-1] == str(home / ".local/bin")
    existing = root / "tmp" / "existing-user-data"
    existing.write_text("preserve")
    second = _configured_home(home, PATH=env["PATH"])
    assert existing.read_text() == "preserve"
    assert second["PATH"].split(os.pathsep).count(str(home / ".local/bin")) == 1


def test_workspace_tool_storage_never_replaces_an_explicit_custom_location(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    explicit = {
        "TMPDIR": str(tmp_path / "custom-tmp"),
        "TMP": str(tmp_path / "custom-tmp2"),
        "TEMP": str(tmp_path / "custom-tmp3"),
        "PIP_CACHE_DIR": str(tmp_path / "custom-pip"),
        "UV_CACHE_DIR": str(tmp_path / "custom-uv"),
        "NPM_CONFIG_CACHE": "/var/cache/tenon-build/npm",
        "GOCACHE": "/var/cache/tenon-build/go-build",
    }
    env = _configured_home(home, **explicit)
    for key, value in explicit.items():
        assert env[key] == value


@pytest.mark.parametrize("name", ["TMP", "TEMP"])
def test_explicit_legacy_temp_override_remains_authoritative(tmp_path, name):
    home = tmp_path / "home"
    home.mkdir()
    explicit = str(tmp_path / "legacy-temp")
    env = _configured_home(home, **{name: explicit})
    assert env["TMPDIR"] == explicit
    assert env[name] == explicit


@pytest.mark.parametrize("target", [".tenon-tools", ".tenon-tools/tmp", ".tenon-tools/pip"])
def test_workspace_tool_storage_rejects_symlink_without_touching_target(tmp_path, target):
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir(mode=0o755)
    marker = outside / "untouched"
    marker.write_text("sentinel")
    candidate = home / target
    candidate.parent.mkdir(mode=0o700, exist_ok=True)
    candidate.symlink_to(outside, target_is_directory=True)
    with pytest.raises(subprocess.CalledProcessError):
        _configured_home(home)
    assert marker.read_text() == "sentinel"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert set(outside.iterdir()) == {marker}


def _write_large_wheel(folder: Path) -> Path:
    wheel = folder / "tenon_storage_probe-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("tenon_storage_probe/__init__.py", "version = 1\n")
        archive.writestr("tenon_storage_probe/payload.bin", b"x" * (2 * 1024**2 + 1024))
        archive.writestr(
            "tenon_storage_probe-1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: tenon-storage-probe\nVersion: 1.0\n",
        )
        archive.writestr(
            "tenon_storage_probe-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr("tenon_storage_probe-1.0.dist-info/RECORD", "")
    return wheel


def test_large_http_wheel_installs_under_user_home_using_quota_backed_temp(tmp_path):
    pytest.importorskip("pip")
    home = tmp_path / "home"
    home.mkdir()
    wheel = _write_large_wheel(tmp_path)
    assert wheel.stat().st_size > 2 * 1024**2

    env = _configured_home(
        home, PIP_CACHE_DIR="/var/cache/tenon-build/pip",
        UV_CACHE_DIR="/var/cache/tenon-build/uv",
    )
    # No external package fetching, index lookup or persistent user data.
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_INDEX="1", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTHONUSERBASE"] = str(home / ".local")
    # A UV or system Python may enforce PEP 668. Use a disposable interpreter
    # environment that permits the ordinary --user install without touching
    # the externally managed Python or relaxing the operating system policy.
    interpreter_env = tmp_path / "interpreter"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", str(interpreter_env)], check=True, capture_output=True, timeout=30)
    base_python = str(interpreter_env / "bin/python")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=tmp_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/{wheel.name}"
        result = subprocess.run(
            # The test runner supplies pip; the disposable interpreter performs
            # the actual user installation with the isolated HOME and TMPDIR.
            [sys.executable, "-m", "pip", "--python", base_python, "install", "--user", "--no-deps", url],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "Successfully installed tenon-storage-probe-1.0" in result.stdout
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    [payload] = (home / ".local").glob("lib/python*/site-packages/tenon_storage_probe/payload.bin")
    assert payload.stat().st_size == 2 * 1024**2 + 1024
    assert subprocess.check_output(
        [base_python, "-c", "import tempfile; print(tempfile.gettempdir())"], env=env, text=True,
    ).strip() == str(home / ".tenon-tools/tmp")


def test_platform_credentials_and_pip_config_remain_nonpersistent_after_tmp_bind():
    source = ENTRYPOINT.read_text(encoding="utf-8")
    assert 'pip_defaults=$(mktemp -d "$runtime_dir/tenon-pip.XXXXXXXX")' in source
    assert 'pip_defaults=$(mktemp -d /tmp/' not in source
    assert '/run/secrets/workspace-pip-netrc' in source
    assert 'Workspace /tmp bind lost its required mount restrictions' in source
    assert 'Workspace /tmp bind identity or ownership differs' in source


def test_entrypoint_configures_storage_in_both_normal_and_preview_before_user_startup():
    source = ENTRYPOINT.read_text(encoding="utf-8")
    for branch in source.split('if [ -f /opt/tenon/environment/startup.sh ]; then')[:-1]:
        assert "configure_workspace_tool_storage\n" in branch



def test_linux_one_mib_system_tmpfs_rejects_old_pip_path_and_accepts_workspace_tool_storage():
    """Use only an already-cached image, no production mount or registry pull."""
    executable = shutil.which("docker")
    image = os.environ.get("WORKSPACE_RUNTIME_CODE_SERVER_TEST_IMAGE", "python:3.11-slim")
    if not executable:
        pytest.skip("Docker CLI unavailable")
    try:
        cached = subprocess.run(
            [executable, "image", "inspect", image],
            capture_output=True, timeout=15,
        )
    except subprocess.TimeoutExpired:
        pytest.skip("Docker daemon unavailable")
    if cached.returncode:
        pytest.skip("cached Python/code-server image or Docker daemon unavailable")

    # A quota-like larger writable HOME and exactly 1 MiB for both system
    # temporary files and old memory cache. The same user, mounts and wheel
    # are reused before and after configuring defaults.
    shell = r"""
set -eu
unset TMPDIR TMP TEMP PIP_NO_CACHE_DIR
export PIP_CACHE_DIR=/var/cache/tenon-build/pip
export UV_CACHE_DIR=/var/cache/tenon-build/uv
export PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1
export PYTHONUSERBASE="$HOME/.local" NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
mkdir "$HOME/fixture"
python3 - "$HOME/fixture" <<'PY_WHEEL'
from pathlib import Path
import sys, zipfile
folder = Path(sys.argv[1])
assert (__import__("os").statvfs("/tmp").f_blocks * __import__("os").statvfs("/tmp").f_frsize) == 1024**2
wheel = folder / "tenon_storage_probe-1.0-py3-none-any.whl"
with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_STORED) as archive:
    archive.writestr("tenon_storage_probe/__init__.py", "version=1\n")
    archive.writestr("tenon_storage_probe/payload.bin", b"x" * (2 * 1024**2 + 1024))
    archive.writestr("tenon_storage_probe-1.0.dist-info/METADATA",
        "Metadata-Version: 2.1\nName: tenon-storage-probe\nVersion: 1.0\n")
    archive.writestr("tenon_storage_probe-1.0.dist-info/WHEEL",
        "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
    archive.writestr("tenon_storage_probe-1.0.dist-info/RECORD", "")
PY_WHEEL
python3 -m http.server 8765 --bind 127.0.0.1 --directory "$HOME/fixture" > "$HOME/http.log" 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT
python3 - <<'PY_READY'
import time, urllib.request
for _ in range(50):
    try:
        urllib.request.urlopen("http://127.0.0.1:8765/", timeout=.2).close()
        break
    except OSError:
        time.sleep(.1)
else:
    raise SystemExit("fixture server failed to start")
PY_READY
url=http://127.0.0.1:8765/tenon_storage_probe-1.0-py3-none-any.whl
if python3 -m pip install --user --no-deps "$url" > "$HOME/old-pip.log" 2>&1; then
    echo "old storage unexpectedly accepted oversized wheel"
    exit 1
fi
grep -F "No space left on device" "$HOME/old-pip.log"
""" + _setup_script() + r"""
python3 -m pip install --user --no-deps "$url" > "$HOME/new-pip.log" 2>&1 || {
    tail -20 "$HOME/new-pip.log" >&2
    exit 1
}
grep -F "Successfully installed tenon-storage-probe-1.0" "$HOME/new-pip.log"
python3 - <<'PY_PROOF'
import os, tempfile
from pathlib import Path
root = Path(os.environ["HOME"]) / ".tenon-tools"
assert Path(tempfile.gettempdir()) == root / "tmp"
assert Path(os.environ["PIP_CACHE_DIR"]) == root / "pip"
from tenon_storage_probe import __file__
assert Path(__file__).with_name("payload.bin").stat().st_size == 2 * 1024**2 + 1024
assert os.statvfs("/tmp").f_blocks * os.statvfs("/tmp").f_frsize == 1024**2
PY_PROOF
"""
    result = subprocess.run(
        [
            executable, "run", "--rm", "--pull=never", "--network=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=1000:1000", "--memory=256m", "--pids-limit=64",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=1m",
            "--tmpfs", "/var/cache/tenon-build:rw,noexec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=1m",
            "--tmpfs", "/workspace/home:rw,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=32m",
            "--env", "HOME=/workspace/home", "--workdir", "/workspace/home",
            "--entrypoint", "/bin/sh", image, "-ec", shell,
        ],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
