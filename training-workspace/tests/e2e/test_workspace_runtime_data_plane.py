from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for, plugin_paths

import base64
import http.client
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import pytest
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from e2e.browser_tls import (
    _require_loopback_browser_host,
    _resolve_browser_https_certificate,
)
from e2e.panel_login import encrypted_login_body


pytestmark = pytest.mark.skipif(
    os.environ.get("WORKSPACE_RUNTIME_DATA_PLANE_E2E") != "1",
    reason="set WORKSPACE_RUNTIME_DATA_PLANE_E2E=1 for the real Runtime data plane",
)

ROOT = REPOSITORY_ROOT
RUNTIME_PYTHON_ROOT = plugin_paths_for(__file__).root / "python"
# 契约模块归属宿主 core（src/apps/core/runtime_control），不在插件目录内；
HOST_CONTRACTS_FILE = (
    ROOT / "src" / "apps" / "core" / "runtime_control" / "contracts.py"
)
GATEWAY_IMAGE = os.environ.get(
    "WORKSPACE_RUNTIME_GATEWAY_E2E_IMAGE",
    "tenon/workspace-runtime-gateway:e2e-current",
)
CODE_SERVER_IMAGE = os.environ.get(
    "SM_CODE_SERVER_E2E_IMAGE",
    "tenon-code-server:e2e-current",
)
AGENT_IMAGE = os.environ.get(
    "WORKSPACE_RUNTIME_AGENT_E2E_IMAGE",
    "tenon/workspace-runtime-agent:e2e-current",
)
NGINX_IMAGE = os.environ.get(
    "WORKSPACE_RUNTIME_NGINX_E2E_IMAGE",
    "nginx@sha256:54f2a904c251d5a34adf545a72d32515a15e08418dae0266e23be2e18c66fefa",
)
PANEL_IMAGE = os.environ.get(
    "WORKSPACE_PANEL_E2E_IMAGE",
    "tenon-django:workspace-e2e-current",
)
GITEA_IMAGE = os.environ.get(
    "WORKSPACE_GITEA_E2E_IMAGE",
    "gitea/gitea:1.26.4",
)
REDIS_IMAGE = os.environ.get(
    "WORKSPACE_REDIS_E2E_IMAGE",
    "redis:7-alpine",
)
POSTGRES_IMAGE = os.environ.get(
    "WORKSPACE_GITEA_POSTGRES_E2E_IMAGE",
    "postgres:13-alpine",
)
S3_IMAGE = os.environ.get(
    "WORKSPACE_GITEA_S3_E2E_IMAGE",
    "rustfs/rustfs:1.0.4@sha256:ed9210d6411d77ffceb70d94b964a3cb7d225983368bc25bebe01e995293dcc2",
)
S3_MC_IMAGE = os.environ.get(
    "WORKSPACE_GITEA_S3_MC_E2E_IMAGE",
    "rustfs/rc:v0.1.37@sha256:7e93fd410a8fe51514f89373e093392c92095b98dc6140335fcfe956810c4c80",
)
_PORTABLE_RUNTIME_DATA_ROOT_PREFIX = "sm-"
_IPC_SOCKET_SAFE_LIMIT = 100
_WORKSPACE_PUBLIC_URL_STYLE = "base_path"
_WORKSPACE_PUBLIC_BASE_PATH = "/panel/plugins/training"
_GITEA_PUBLIC_BASE_PATH = "/plugins/training"
_E2E_DIAGNOSTIC_FILE_NAME = "workspace-runtime-e2e-diagnostics.log"
_E2E_DIAGNOSTIC_NOTE_LIMIT = 2_000


def _portable_runtime_data_root() -> Path:
    """Allocate a short, private root for the real macOS Docker Desktop Agent.

    The Agent intentionally refuses AF_UNIX paths over 100 bytes. pytest's
    macOS temporary directory alone can exceed that limit, so use one private
    data root under /tmp while retaining the production contract of a single
    Agent data root. The test removes this exact directory in its finally
    block.
    """

    runtime_root = Path(
        tempfile.mkdtemp(prefix=_PORTABLE_RUNTIME_DATA_ROOT_PREFIX, dir="/tmp")
    )
    maximum_socket = (
        runtime_root
        / "control"
        / "ipc"
        / ("0" * 36)
        / ("9" * 19)
        / "control.sock"
    )
    if len(os.fsencode(maximum_socket)) <= _IPC_SOCKET_SAFE_LIMIT:
        return runtime_root
    shutil.rmtree(runtime_root, ignore_errors=True)
    raise RuntimeError("portable Runtime data root exceeds the IPC socket limit")


def _write_e2e_diagnostics(
    path: Path,
    sections: tuple[tuple[str, str], ...],
) -> Path:
    report = "\n\n".join(
        f"===== {title} =====\n{content}" for title, content in sections
    )
    path.write_text(report, encoding="utf-8")
    return path


def _diagnostic_note(title: str, content: str) -> str:
    return f"{title}:\n{content[-_E2E_DIAGNOSTIC_NOTE_LIMIT:]}"


def _submit_workspace_stop_with_single_cas_retry(
    read_running_workspace: Callable[[], dict[str, object]],
    submit_stop: Callable[[int, int], tuple[int, dict[str, object]]],
) -> tuple[dict[str, object], int]:
    """Submit stop once, then retry only one observed Workspace CAS conflict."""

    for attempt in range(2):
        workspace = read_running_workspace()
        version = int(workspace.get("version") or 0)
        if version < 1:
            raise RuntimeError(f"Workspace stop version is invalid: {workspace}")
        status, payload = submit_stop(version, attempt)
        if status == 202:
            return workspace, attempt
        if (
            attempt == 0
            and status == 409
            and payload.get("code") == "training_workspace.conflict"
        ):
            continue
        raise RuntimeError(f"Workspace stop failed: {status} {payload}")
    raise RuntimeError("Workspace stop exhausted its single CAS refresh retry")


def _submit_workspace_start_with_single_cas_retry(
    read_stopped_workspace: Callable[[], dict[str, object]],
    submit_start: Callable[[int, int], tuple[int, dict[str, object]]],
) -> tuple[dict[str, object], int]:
    """Submit start once, then retry only one observed Workspace CAS conflict."""

    for attempt in range(2):
        workspace = read_stopped_workspace()
        version = int(workspace.get("version") or 0)
        if version < 1:
            raise RuntimeError(f"Workspace start version is invalid: {workspace}")
        status, payload = submit_start(version, attempt)
        if status == 202:
            return workspace, attempt
        if (
            attempt == 0
            and status == 409
            and payload.get("code") == "training_workspace.conflict"
        ):
            continue
        raise RuntimeError(f"Workspace start failed: {status} {payload}")
    raise RuntimeError("Workspace start exhausted its single CAS refresh retry")


def _resolve_data_plane_modes(
    environment: dict[str, str] | os._Environ[str],
) -> tuple[bool, bool, bool, bool]:
    use_panel_create_start = (
        environment.get("WORKSPACE_RUNTIME_CREATE_START_E2E") == "1"
    )
    use_codex_browser = environment.get("WORKSPACE_RUNTIME_CODEX_BROWSER_E2E") == "1"
    use_failure_recovery = (
        environment.get("WORKSPACE_RUNTIME_FAILURE_RECOVERY_E2E") == "1"
    )
    use_stopped_inventory = (
        environment.get("WORKSPACE_RUNTIME_STOPPED_INVENTORY_E2E") == "1"
    )
    use_preview = environment.get("WORKSPACE_RUNTIME_PREVIEW_E2E") == "1"
    if sum((use_codex_browser, use_failure_recovery, use_stopped_inventory, use_preview)) > 1:
        raise ValueError(
            "Codex browser, failure-recovery and stopped-inventory modes "
            "cannot be combined"
        )
    if use_codex_browser and not use_panel_create_start:
        raise ValueError("Codex browser E2E requires the full Panel create/start path")
    if use_panel_create_start and not (use_codex_browser or use_stopped_inventory or use_preview):
        raise ValueError("full Panel UI E2E requires the Codex in-app Browser")
    return (
        use_panel_create_start or use_failure_recovery or use_stopped_inventory or use_preview,
        use_codex_browser,
        use_failure_recovery,
        use_stopped_inventory,
    )


def _resolve_agent_execution_mode(
    environment: dict[str, str] | os._Environ[str],
) -> str:
    """Select the disposable E2E Agent entrypoint without weakening defaults.

    Docker Desktop requires the portable shim for the browser acceptance path.
    A separate opt-in mode starts the immutable image through the production
    ``workspace_runtime_agent.main`` module so image wiring can be exercised
    without the shim's monkeypatches.  It remains a Docker Desktop compatibility
    check, not a substitute for a Linux Runtime Host acceptance run.
    """

    mode = str(
        environment.get("WORKSPACE_RUNTIME_AGENT_E2E_MODE", "portable")
    ).strip()
    if mode not in {"portable", "production"}:
        raise ValueError(
            "WORKSPACE_RUNTIME_AGENT_E2E_MODE must be portable or production"
        )
    return mode


def _resolve_scm_provider_id(
    environment: dict[str, str] | os._Environ[str],
) -> str:
    provider_id = str(
        environment.get("WORKSPACE_RUNTIME_SCM_PROVIDER_ID") or ""
    ).strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", provider_id):
        raise ValueError("full Panel Workspace E2E requires a valid SCM Provider ID")
    return provider_id


def _repository_binding_probe_command(*, scm_provider_id: str, project_id: str) -> str:
    return f"""
import json
import django

django.setup()

from src.apps.plugin.core.manager import plugin_manager
from src.plugin_sdk.data import DataFilter, DataQuery

adapter = plugin_manager.load_plugin({scm_provider_id!r})
repository = adapter._sdk_context.data.repository
page = repository("GiteaRepositoryBinding").list(DataQuery(
    filters=(DataFilter("project_id", "eq", {project_id!r}),),
    page_size=20,
))
rows = []
for record in page.records:
    row = {{"id": str(record.key.id), "version": int(record.version)}}
    row.update(dict(record.fields))
    rows.append(row)
print(json.dumps(rows, ensure_ascii=False, default=str))
""".strip()


def _workspace_stop_probe_command(*, workspace_id: str, operation_id: str, first: int, last: int) -> str:
    """读取本次停止操作和已接收计量，不输出凭据及运行参数。"""
    return f"""
import json
import django
django.setup()
from src.apps.plugin.core.manager import plugin_manager
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey
adapter = plugin_manager.load_plugin("training-workspace")
repository = adapter._sdk_context.data.repository
page = repository("WorkspaceStorageUsage").list(DataQuery(
    filters=(DataFilter("workspace_id", "eq", {workspace_id!r}),
             DataFilter("generation", "gte", {first}), DataFilter("generation", "lte", {last})),
    ordering=(DataSort("generation"),), page_size=500,
))
operation = repository("WorkspaceOperation").get(key=RecordKey({operation_id!r}))
reservations = repository("WorkspaceReservation").list(DataQuery(
    filters=(DataFilter("workspace_id", "eq", {workspace_id!r}),), page_size=2))
bindings = repository("WorkspaceRuntimeBinding").list(DataQuery(
    filters=(DataFilter("workspace_id", "eq", {workspace_id!r}),), page_size=2))
print(json.dumps({{
    "usage": {{"total": page.total, "generations": [row.fields["generation"] for row in page.records]}},
    "operation": None if operation is None else {{"id": str(operation.key.id), **{{key: operation.fields[key] for key in (
        "workspace_id", "kind", "state", "expected_workspace_version", "result_json", "error_code")}}}},
    "stop_fence_claimed": isinstance(operation.fields.get("request_json"), dict) and "stop_fence" in operation.fields["request_json"] if operation else False,
    "reservation_states": [row.fields["state"] for row in reservations.records],
    "reservation_count": reservations.total,
    "binding_states": [{{key: row.fields[key] for key in ("runtime_state", "lease_id", "runtime_operation_id")}} for row in bindings.records],
    "binding_count": bindings.total,
}}, default=str))
""".strip()


def _workspace_deletion_probe_command(*, workspace_id: str, operation_id: str) -> str:
    """Read the actual isolated SQLite terminal receipt without mutating state."""
    return f"""
import os,sqlite3,json
c=sqlite3.connect('file:'+os.environ['SM_E2E_SQLITE_PATH']+'?mode=ro',uri=True)
w={workspace_id!r}.replace('-',''); o={operation_id!r}.replace('-','')
workspace=c.execute("SELECT state FROM plugin_training_workspace_workspace WHERE replace(id,'-','')=?",(w,)).fetchone()
operation=c.execute("SELECT state,error_code FROM plugin_training_workspace_workspace_operation WHERE replace(id,'-','')=?",(o,)).fetchone()
alloc=c.execute("SELECT count(*) FROM plugin_training_core_storage_allocation WHERE replace(workspace_id,'-','')=? AND state='active'",(w,)).fetchone()[0]
usage=c.execute("SELECT logical_bytes,physical_bytes,charged_logical_bytes,allocation_id FROM plugin_training_core_storage_usage_current WHERE replace(workspace_id,'-','')=?",(w,)).fetchone()
print(json.dumps(dict(workspace=workspace, operation=operation, active_allocations=alloc, usage=usage)))
""".strip()


def _count_workspace_usage_records(usage: object, *, first: int, last: int) -> int:
    """按实际接受的计量行计数，允许本地测量代数跳号。"""
    generations = usage.get('generations') if isinstance(usage, dict) else None
    total = usage.get('total') if isinstance(usage, dict) else None
    if (type(total) is not int or type(generations) is not list
        or total != len(generations) or total > 500
        or any(type(item) is not int or not first <= item <= last for item in generations)
        or len(set(generations)) != total or (last >= first and last not in generations)
        or (last < first and total != 0)):
        raise RuntimeError('Workspace storage usage records differ')
    return total


def _assert_stop_receipt(payload: object, *, workspace_id: str, project_id: str,
                         operation_id: str, expected_version: int) -> None:
    """核对停止请求的原子受理快照和并发版本。"""
    data = payload.get('data') if type(payload) is dict else None
    workspace = data.get('workspace') if type(data) is dict else None
    operation = data.get('operation') if type(data) is dict else None
    if (type(payload) is not dict or payload.get('status') != 1
        or type(workspace) is not dict or type(operation) is not dict
        or (workspace.get('id'), workspace.get('project_id'), workspace.get('state'), workspace.get('desired_state'))
            != (workspace_id, project_id, 'stopping', 'stopped')
        or type(workspace.get('version')) is not int or workspace['version'] != expected_version + 1
        or (operation.get('id'), operation.get('workspace_id'), operation.get('kind'), operation.get('state'))
            != (operation_id, workspace_id, 'stop', 'pending')
        or type(operation.get('expected_workspace_version')) is not int
        or operation['expected_workspace_version'] != expected_version):
        raise RuntimeError('Workspace stop receipt differs')


def _assert_stop_persisted(facts: object, *, workspace_id: str, operation_id: str, expected_version: int) -> None:
    """核对本次操作终态及释放后的 Runtime 事实。"""
    operation = facts.get('operation') if type(facts) is dict else None
    result = operation.get('result_json') if type(operation) is dict else None
    if (type(facts) is not dict or type(operation) is not dict
        or (operation.get('id'), operation.get('workspace_id'), operation.get('kind'), operation.get('state'))
            != (operation_id, workspace_id, 'stop', 'succeeded')
        or type(operation.get('expected_workspace_version')) is not int
        or operation['expected_workspace_version'] != expected_version
        or operation.get('error_code') != '' or type(result) is not dict
        or result.get('runtime_absent') is not True or type(result.get('forced_with_unsaved_risk')) is not bool
        or type(facts.get('reservation_count')) is not int or facts['reservation_count'] != 1
        or facts.get('reservation_states') != ['released']
        or type(facts.get('binding_count')) is not int or facts['binding_count'] != 1 or facts.get('binding_states') != [
            {'runtime_state': 'released', 'lease_id': None, 'runtime_operation_id': None}]):
        raise RuntimeError('Workspace stop persisted facts differ')


def _resolve_browser_endpoint(
    environment: dict[str, str] | os._Environ[str],
    *,
    use_codex_browser: bool,
    suffix: str,
) -> tuple[str, str]:
    if not use_codex_browser:
        return "https", f"workspace-{suffix}.example.test"

    scheme = (
        str(environment.get("WORKSPACE_RUNTIME_BROWSER_SCHEME") or "https")
        .strip()
        .lower()
    )
    if scheme not in {"http", "https"}:
        raise ValueError("Codex browser E2E scheme must be http or https")

    configured_host = str(
        environment.get("WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST") or ""
    ).strip()
    if scheme == "https" and not configured_host:
        raise ValueError("Codex browser HTTPS E2E requires a trusted public host")
    # ``*.localhost`` 由浏览器解析到 loopback。便携 Agent 会在测试专用
    # 运行时中把这个精确临时主机名映射到已标记 egress 网络内的 Nginx 私有
    # 地址，避免 Workspace 容器把浏览器使用的 localhost 误解为自身 loopback。
    public_host = configured_host or (
        "localhost"
        if _WORKSPACE_PUBLIC_URL_STYLE == "base_path"
        else f"workspace-{suffix}.localhost"
    )
    _require_loopback_browser_host(public_host)
    return scheme, public_host


def _resolve_workspace_browser_base_host(
    environment: dict[str, str] | os._Environ[str],
    *,
    use_codex_browser: bool,
    suffix: str,
) -> str:
    configured_host = str(
        environment.get("WORKSPACE_RUNTIME_BROWSER_WORKSPACE_BASE_HOST") or ""
    ).strip()
    base_host = configured_host or (
        "localhost"
        if use_codex_browser and _WORKSPACE_PUBLIC_URL_STYLE == "base_path"
        else (
            f"workspaces-{suffix}.localhost"
            if use_codex_browser
            else f"workspaces-{suffix}.example.test"
        )
    )
    if use_codex_browser:
        _require_loopback_browser_host(base_host)
    return base_host


def _docker(*args: str, check: bool = True, timeout: int = 120) -> str:
    completed = subprocess.run(
        ("docker", *args),
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if check and completed.returncode != 0:
        def diagnostic(value: str) -> str:
            if len(value) <= 12_000:
                return value
            return (
                value[:6_000]
                + "\n... output truncated; showing final 6000 characters ...\n"
                + value[-6_000:]
            )

        raise RuntimeError(
            f"docker {' '.join(args)} failed\n"
            f"stdout:\n{diagnostic(completed.stdout)}\n"
            f"stderr:\n{diagnostic(completed.stderr)}"
        )
    return completed.stdout.strip()


def _docker_succeeds(*args: str, timeout: int = 120) -> bool:
    completed = subprocess.run(
        ("docker", *args),
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=timeout,
    )
    return completed.returncode == 0


def _docker_logs(container: str, *, tail: int = 200, since: str | None = None) -> str:
    """有界读取指定容器日志，可限定当前启动时间。"""
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container)
        or type(tail) is not int
        or not 1 <= tail <= 1000
        or since is not None and (
            type(since) is not str
            or re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z', since) is None
        )
    ):
        raise ValueError("Docker log request is invalid")
    arguments = ("docker", "logs", "--tail", str(tail))
    if since is not None:
        arguments += ("--since", since)
    completed = subprocess.run(
        (*arguments, container),
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )
    if completed.returncode != 0:
        return ""
    return (completed.stdout + completed.stderr)[-256 * 1024 :]


def _container_boot_is_ready(container: str, marker: str) -> bool:
    """只接受当前容器启动之后产生的就绪日志。"""

    raw = _docker('inspect', container, '--format', '{{json .State}}', check=False)
    try:
        state = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(state, dict) or state.get('Running') is not True:
        return False
    started_at = state.get('StartedAt')
    if not isinstance(started_at, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z', started_at) is None:
        return False
    return marker in _docker_logs(container, since=started_at)


def _docker_network_exists(network_name: str) -> bool:
    return (
        network_name
        in _docker(
            "network",
            "ls",
            "--format",
            "{{.Name}}",
        ).splitlines()
    )


def _remove_test_workspace_volumes(workspace_id: str) -> None:
    """只删除当前 E2E 工作区创建的、带完整受管标签的 Docker 卷。"""
    normalized_workspace_id = str(uuid.UUID(workspace_id))
    if normalized_workspace_id != workspace_id:
        raise ValueError("Workspace volume cleanup requires a canonical workspace id")
    for volume_name in _docker(
        "volume",
        "ls",
        "-q",
        "--filter",
        f"label=sm.workspace.id={workspace_id}",
        "--filter",
        "label=sm.workspace.managed=true",
        check=False,
    ).splitlines():
        inspected = json.loads(_docker("volume", "inspect", volume_name, check=False) or "[]")
        if not isinstance(inspected, list) or len(inspected) != 1:
            continue
        volume = inspected[0]
        if not isinstance(volume, dict) or volume.get("Name") != volume_name:
            continue
        labels = volume.get("Labels")
        if not isinstance(labels, dict):
            continue
        if (
            labels.get("sm.workspace.id") != workspace_id
            or labels.get("sm.workspace.managed") != "true"
        ):
            continue
        _docker("volume", "rm", volume_name, check=False)


def _write_e2e_secret(directory: Path, name: str, value: str) -> Path:
    if not re.fullmatch(r"[a-z0-9_]{1,63}", name):
        raise ValueError("E2E secret name is invalid")
    if not value or not value.isascii() or "\n" in value or "\r" in value:
        raise ValueError("E2E secret value is invalid")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / name
    path.write_text(value + "\n", encoding="ascii")
    path.chmod(0o600)
    return path


def _build_panel_browser_static(output_dir: Path) -> None:
    """Build the real Panel SPA at the public origin root.

    Panel is the host application's default service and owns ``/``. Gitea is
    the pluggable service and owns the separately matched ``/gitea`` path, so
    the browser test must use the same root-based bundle as production.
    """

    if output_dir.exists():
        raise RuntimeError("Panel browser static output directory already exists")
    completed = subprocess.run(
        (
            "npm",
            "run",
            "build",
            "--",
            "--outDir",
            str(output_dir),
        ),
        cwd=ROOT / "web_develop",
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "real Panel browser bundle build failed\n"
            f"stdout:\n{completed.stdout[-8000:]}\n"
            f"stderr:\n{completed.stderr[-8000:]}"
        )
    index = output_dir / "index.html"
    assets = output_dir / "assets"
    if not index.is_file() or not assets.is_dir():
        raise RuntimeError("real Panel browser bundle output is incomplete")


def _immutable_image_reference(image: str) -> str:
    raw = _docker("image", "inspect", "--format", "{{json .RepoDigests}}", image)
    try:
        references = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("Runtime Agent image digest metadata is invalid") from error
    if not isinstance(references, list):
        raise RuntimeError("Runtime Agent image has no immutable digest")
    valid = []
    for reference in references:
        if not isinstance(reference, str) or reference.count("@") != 1:
            continue
        digest = reference.rsplit("@", 1)[1]
        if (
            digest.startswith("sha256:")
            and len(digest) == 71
            and all(character in "0123456789abcdef" for character in digest[7:])
        ):
            valid.append(reference)
    if not valid or len({reference.rsplit("@", 1)[1] for reference in valid}) != 1:
        raise RuntimeError("Runtime Agent image must have one immutable digest")
    return sorted(valid)[0]


def _require_code_server_e2e_image_contract(image_value: object) -> None:
    """Fail before a long E2E run if its signed runtime image cannot boot code-server."""
    if not isinstance(image_value, dict):
        raise RuntimeError("E2E code-server image contract invalid: inspect payload")
    config = image_value.get("Config")
    if not isinstance(config, dict):
        raise RuntimeError("E2E code-server image contract invalid: Config")
    if config.get("Entrypoint") != ["/opt/tenon/bin/code-server-entrypoint"]:
        raise RuntimeError("E2E code-server image contract invalid: entrypoint")
    command = config.get("Cmd")
    if command not in (None, []):
        raise RuntimeError("E2E code-server image contract invalid: command")
    if config.get("User") != "coder":
        raise RuntimeError("E2E code-server image contract invalid: user")
    healthcheck = config.get("Healthcheck")
    health_test = healthcheck.get("Test") if isinstance(healthcheck, dict) else None
    if (
        not isinstance(health_test, list)
        or "http://127.0.0.1:8080/healthz" not in " ".join(
            item for item in health_test if isinstance(item, str)
        )
    ):
        raise RuntimeError("E2E code-server image contract invalid: healthcheck")


def _require_ingress_relay_source(image_reference: str) -> None:
    """拒绝用内嵌旧数据桥的镜像验收当前源码。"""
    expected = hashlib.sha256((RUNTIME_PYTHON_ROOT / 'workspace_runtime_agent' / 'egress_proxy.py').read_bytes()).hexdigest()
    actual = _docker('run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'python3', image_reference,
        '-c', 'import hashlib;print(hashlib.sha256(open("/opt/tenon/bin/workspace-egress-proxy","rb").read()).hexdigest())')
    if actual.strip() != expected:
        raise RuntimeError('E2E code-server image contains a different ingress relay; rebuild the image from the current workspace')


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class _FatalWaitError(RuntimeError):
    """Stop polling when the system has reached an explicit terminal failure."""


def _wait_until(predicate, *, timeout: float, label: str) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except _FatalWaitError:
            raise
        except Exception as error:  # pragma: no cover - diagnostic retention
            last_error = error
        time.sleep(0.25)
    detail = f": {last_error}" if last_error else ""
    raise TimeoutError(f"timed out waiting for {label}{detail}")


def _panel_cache_probe_command() -> str:
    return (
        "import django; django.setup(); "
        "from django.core.cache import cache; "
        "key='workspace-runtime-e2e-cache-probe'; "
        "cache.set(key, 'ready', timeout=5); "
        "assert cache.get(key) == 'ready'; "
        "print('ready')"
    )


def _wait_for_panel_cache_backend(panel: str, *, label: str) -> None:
    probe = _panel_cache_probe_command()

    def panel_cache_ready() -> bool:
        output = _docker("exec", panel, "python", "-c", probe, check=False)
        return output.splitlines()[-1:] == ["ready"]

    _wait_until(panel_cache_ready, timeout=60, label=label)


def _http_text(port: int, path: str) -> tuple[int, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read(2 * 1024 * 1024).decode(
            "utf-8", errors="replace"
        )
    finally:
        connection.close()


def _diagnostic_http_text(port: int, path: str) -> tuple[int, str]:
    """收集失败上下文时绝不能覆盖正在处理的原始异常。"""
    try:
        return _http_text(port, path)
    except OSError as error:
        return 0, f"unavailable: {type(error).__name__}: {error}"


def _public_connection(
    port: int,
    *,
    scheme: str,
    timeout: float,
) -> http.client.HTTPConnection:
    if scheme == "http":
        return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    if scheme == "https":
        return http.client.HTTPSConnection(
            "127.0.0.1",
            port,
            timeout=timeout,
            context=ssl._create_unverified_context(),
        )
    raise ValueError("public entrypoint scheme must be http or https")


def _public_status(port: int, path: str, *, host: str, scheme: str) -> int:
    connection = _public_connection(port, scheme=scheme, timeout=3)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def _public_json(
    port: int,
    path: str,
    *,
    host: str,
    scheme: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object], dict[str, str]]:
    connection = _public_connection(port, scheme=scheme, timeout=15)
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request_headers = {
        "Host": host,
        "Accept": "application/json",
        **(headers or {}),
    }
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        request_headers["Content-Length"] = str(len(payload))
    try:
        connection.request(
            method,
            path,
            body=payload,
            headers=request_headers,
        )
        response = connection.getresponse()
        raw = response.read(2 * 1024 * 1024)
        response_headers = {
            str(key).lower(): str(value) for key, value in response.getheaders()
        }
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            head = raw[:500].decode("utf-8", "replace")
            tail = raw[-6000:].decode("utf-8", "replace")
            raise RuntimeError(
                f"non-JSON response for {path}: status={response.status} "
                f"content_type={response_headers.get('content-type', '')!r} "
                f"body_head={head!r} body_tail={tail!r}"
            ) from error
        if not isinstance(parsed, dict):
            raise RuntimeError(f"JSON response for {path} was not an object")
        return (
            response.status,
            parsed,
            response_headers,
        )
    finally:
        connection.close()


def _ide_redirect_within_scope(path: str, prefix: str) -> bool:
    """拒绝路径解码歧义，防止将会话Cookie转发到目录范围之外。"""
    current = path
    for _ in range(4):
        if (
            not current.startswith('/') or current.startswith('//')
            or '\\' in current
            or any(ord(character) < 32 or ord(character) == 127 for character in current)
            or re.search(r'%(?:2f|5c)', current, re.IGNORECASE)
        ):
            return False
        try:
            decoded = unquote(current, errors='strict')
        except UnicodeError:
            return False
        if any(part in {'.', '..'} for part in decoded.split('/')):
            return False
        if decoded == current:
            break
        current = decoded
    else:
        return False
    return prefix == '/' or current == prefix or current.startswith(prefix + '/')


def _exchange_ticket_and_fetch_ide(
    *,
    public_port: int,
    public_scheme: str,
    panel_origin: str,
    workspace_origin: str,
    workspace_id: str,
    project_id: str,
    workspace_url_style: str,
    workspace_base_path: str,
    ticket: str,
    exchange_path: str,
    ide_path: str,
) -> str:
    exchange = urlsplit(exchange_path)
    ide = urlsplit(ide_path)
    expected_origin = f"{exchange.scheme}://{exchange.netloc}"
    if workspace_url_style == "subdomain":
        expected_exchange_path = "/_session"
        expected_ide_path = "/"
        valid_host = bool(
            exchange.hostname
            and exchange.hostname.startswith(f"ws-{workspace_id.replace('-', '')}.")
        )
    else:
        expected_prefix = (
            f"{workspace_base_path}/{project_id}/workspaces/{workspace_id}/code-server"
        )
        expected_exchange_path = f"{expected_prefix}/_session"
        expected_ide_path = expected_prefix
        valid_host = exchange.netloc == urlsplit(workspace_origin).netloc
    if (
        exchange.scheme != public_scheme
        or ide.scheme != public_scheme
        or expected_origin != workspace_origin
        or f"{ide.scheme}://{ide.netloc}" != workspace_origin
        or exchange.path != expected_exchange_path
        or ide.path != expected_ide_path
        or exchange.query
        or ide.query
        or exchange.fragment
        or ide.fragment
        or not valid_host
    ):
        raise RuntimeError("Panel returned an invalid Workspace public endpoint")
    exchange_body = json.dumps({"ticket": ticket}).encode("utf-8")
    connection = _public_connection(
        public_port,
        scheme=public_scheme,
        timeout=30,
    )
    try:
        connection.request(
            "POST",
            exchange.path,
            body=exchange_body,
            headers={
                "Host": exchange.netloc,
                "Origin": panel_origin,
                "Content-Type": "application/json",
                "Content-Length": str(len(exchange_body)),
            },
        )
        response = connection.getresponse()
        response.read(64 * 1024)
        if response.status != 303:
            raise RuntimeError(f"Workspace ticket exchange returned HTTP {response.status}")
        redirect = urlsplit(urljoin(exchange_path, response.getheader('Location') or ''))
        expected_redirect_path = expected_ide_path if expected_ide_path == '/' else expected_ide_path + '/'
        if (
            f'{redirect.scheme}://{redirect.netloc}' != workspace_origin
            or redirect.path != expected_redirect_path
            or redirect.query or redirect.fragment
        ):
            raise RuntimeError('Workspace session redirect differs from its scoped IDE entry')
        cookie = SimpleCookie()
        cookie.load(response.getheader("Set-Cookie") or "")
        if "sm_workspace_session" not in cookie:
            raise RuntimeError("Workspace ticket exchange omitted the session cookie")
        session = cookie["sm_workspace_session"].value
    finally:
        connection.close()

    current_path = redirect.path
    for _ in range(5):
        connection = _public_connection(
            public_port,
            scheme=public_scheme,
            timeout=60,
        )
        try:
            connection.request(
                "GET",
                current_path,
                headers={
                    "Host": ide.netloc,
                    "Origin": workspace_origin,
                    "Cookie": f"sm_workspace_session={session}",
                },
            )
            response = connection.getresponse()
            body = response.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
            if response.status == 200:
                if "<!DOCTYPE html>" not in body:
                    raise RuntimeError("Workspace IDE response was not HTML")
                return body
            if response.status not in {301, 302, 303, 307, 308}:
                raise RuntimeError(f"Workspace IDE returned {response.status}")
            location = response.getheader("Location") or ""
            parsed = urlsplit(urljoin(f"{workspace_origin}{current_path}", location))
            if f"{parsed.scheme}://{parsed.netloc}" != workspace_origin:
                raise RuntimeError("Workspace IDE redirect escaped its independent domain")
            if not _ide_redirect_within_scope(parsed.path, expected_ide_path):
                raise RuntimeError('Workspace IDE redirect escaped its scoped entry')
            current_path = parsed.path
            if parsed.query:
                current_path += f"?{parsed.query}"
            if not current_path.startswith("/") or current_path.startswith("//"):
                raise RuntimeError("Workspace IDE redirect escaped the root route")
        finally:
            connection.close()
    raise RuntimeError("Workspace IDE exceeded the redirect limit")


def _http_json_value(
    port: int,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object] | list[object]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request_headers = {"Accept": "application/json", **(headers or {})}
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        request_headers["Content-Length"] = str(len(payload))
    try:
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        raw = response.read(2 * 1024 * 1024)
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(parsed, (dict, list)):
            raise RuntimeError(f"JSON response for {path} was not an object or array")
        return response.status, parsed
    finally:
        connection.close()


def _http_json(
    port: int,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    status, parsed = _http_json_value(
        port,
        path,
        method=method,
        body=body,
        headers=headers,
    )
    if not isinstance(parsed, dict):
        raise RuntimeError(f"JSON response for {path} was not an object")
    return status, parsed


def _runtime_payload(
    *,
    workspace_id: str,
    project_id: str,
    host_id: str,
    placement_id: str,
    lease_id: str,
    image_digest: str,
) -> dict[str, object]:
    from .runtime_test_support import runtime_spec_payload

    now = int(time.time())
    spec = runtime_spec_payload(
        workspace_id=workspace_id,
        owner_user_id=501,
        project_id=project_id,
        image_digest=image_digest,
        resources={
            "cpu_millicores": 2000,
            "cpu_weight": 100,
            "memory_high_bytes": 1536 * 1024**2,
            "memory_max_bytes": 2 * 1024**3,
            "memory_swap_max_bytes": 0,
            "pids_max": 256,
            "nofile_max": 4096,
            "max_runtime_seconds": 3600,
        },
        volume={
            "volume_ref": f"workspace-volume://{workspace_id}",
            "storage_mode": "node_local",
            "bytes_logical_limit": 4 * 1024**3,
            "inodes_logical_limit": 100_000,
            "single_file_bytes": 1024**3,
            "tmpfs_bytes": 256 * 1024**2,
            "uid": os.getuid(),
            "gid": os.getgid(),
        },
        network={
            "egress_bps": 20 * 1024**2,
            "max_connections": 64,
            "dns_policy": "allowlist",
            "allowed_hosts": ["panel.example.test"],
            "allowed_ports": [443],
        },
        secret_files=[
            {
                "secret_ref": "workspace-secret://workspace-capability",
                "mount_path": "/run/secrets/workspace-capability",
                "mode": 0o400,
            },
            {
                "secret_ref": "workspace-secret://workspace-inference-capability",
                "mount_path": "/run/secrets/workspace-inference-capability",
                "mode": 0o400,
            },
            {
                "secret_ref": "workspace-secret://workspace-git-key",
                "mount_path": "/run/secrets/workspace-git/id_ed25519",
                "mode": 0o400,
            },
            {
                "secret_ref": "workspace-secret://workspace-git-known-hosts",
                "mount_path": "/run/secrets/workspace-git/known_hosts",
                "mode": 0o400,
            },
        ],
        environment={
            "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "2100",
            # 直连 Gateway 的镜像级数据面测试不绑定真实 Gitea 仓库，Git
            # bootstrap 会安全跳过；但 code-server 正式入口仍会校验作者身份。
            # 保持与插件服务实际下发的受控 noreply 形式一致，避免用空环境
            # 让 Runtime 在健康检查前退出。
            "SM_WORKSPACE_GIT_AUTHOR_NAME": "Tenon User 501",
            "SM_WORKSPACE_GIT_AUTHOR_EMAIL": "user-501@users.noreply.localhost",
        },
        container_port=8080,
        base_path="/",
    )
    canonical = json.dumps(
        spec,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    import hashlib

    return {
        "request_id": str(uuid.uuid4()),
        "idempotency_key": f"runtime-e2e-start:{workspace_id}",
        "lease": {
            "lease_id": lease_id,
            "workspace_id": workspace_id,
            "placement_id": placement_id,
            "placement_version": 1,
            "host_id": host_id,
            "runtime_id": f"runtime-e2e-{workspace_id[:8]}",
            "holder_gateway_id": "gateway-e2e",
            "fencing_epoch": 1,
            "state": "acquiring",
            "issued_at": now,
            "renewed_at": now,
            "expires_at": now + 180,
            "config_version": 1,
        },
        "spec": spec,
        "spec_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def test_real_gateway_agent_code_server_ticket_data_plane(tmp_path):
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
    )
    from src.apps.core.runtime_control.gateway_client import GatewayManagementClient
    from src.apps.core.runtime_control.gateway_tickets import GatewayTicketIssuer
    from .browser_handoff import BrowserHandoff, stopped_browser_requests_observed

    docker_executable = shutil.which("docker")
    try:
        (
            use_panel_create_start,
            use_codex_browser,
            use_failure_recovery,
            use_stopped_inventory,
        ) = _resolve_data_plane_modes(os.environ)
        agent_execution_mode = _resolve_agent_execution_mode(os.environ)
    except ValueError as error:
        pytest.fail(str(error))
    image_only_value = str(
        os.environ.get("WORKSPACE_RUNTIME_IMAGE_ONLY_E2E") or ""
    ).strip()
    if image_only_value not in {"", "0", "1"}:
        pytest.fail("WORKSPACE_RUNTIME_IMAGE_ONLY_E2E must be 0 or 1")
    use_image_only = image_only_value == "1"
    use_preview = os.environ.get("WORKSPACE_RUNTIME_PREVIEW_E2E") == "1"
    try:
        scm_provider_id = (
            _resolve_scm_provider_id(os.environ) if use_panel_create_start else ""
        )
    except ValueError as error:
        pytest.fail(str(error))
    browser_handoff_dir_value = str(
        os.environ.get("WORKSPACE_RUNTIME_BROWSER_HANDOFF_DIR") or ""
    ).strip()
    browser_handoff_dir = (
        Path(browser_handoff_dir_value) if browser_handoff_dir_value else None
    )
    if use_codex_browser:
        if browser_handoff_dir is None or not browser_handoff_dir.is_dir():
            pytest.fail("Codex browser handoff directory is unavailable")

    browser_handoff = BrowserHandoff(browser_handoff_dir) if use_codex_browser else None

    def wait_for_codex_browser(
        phase: str,
        payload: dict[str, object],
        completed: Callable[[], bool],
    ) -> None:
        if browser_handoff_dir is None:
            raise RuntimeError("Codex browser handoff directory is unavailable")
        if browser_handoff is None:
            raise RuntimeError("Codex browser handoff is unavailable")
        browser_handoff.publish(phase, payload)
        try:
            # IDE 阶段由真实浏览器依次完成 IDE 入口、模型可见性、BYOK 保存、
            # 工作区凭据来源切换和 Git 提交/推送。它比只完成 SSO 跳转的
            # gitea/stopped 阶段长得多；600 秒会在正常的人机交互尚未完成时
            # 销毁临时 Panel，随后 UI 只能报 Network Error。延长预算不改变
            # 完成条件，仍必须由本地提交、Gitea 提交和会话来源共同证明。
            timeout = 1_200 if phase == "ide" else 600
            _wait_until(
                completed,
                timeout=timeout,
                label=f"Codex browser phase {phase} real-state completion",
            )
        finally:
            browser_handoff.close_phase()

    if docker_executable is None or _docker("info", check=False) == "":
        pytest.skip("Docker daemon is unavailable")
    _docker("image", "inspect", GATEWAY_IMAGE)
    _docker("image", "inspect", NGINX_IMAGE)
    _docker("image", "inspect", PANEL_IMAGE)
    if use_panel_create_start:
        _docker("image", "inspect", GITEA_IMAGE)
        _docker("image", "inspect", REDIS_IMAGE)
        _docker("image", "inspect", POSTGRES_IMAGE)
        _docker("image", "inspect", S3_IMAGE)
        _docker("image", "inspect", S3_MC_IMAGE)
        _docker(
            "run",
            "--rm",
            PANEL_IMAGE,
            "python",
            "-c",
            "import psycopg2",
        )
    image_value = json.loads(_docker("image", "inspect", CODE_SERVER_IMAGE))[0]
    _require_code_server_e2e_image_contract(image_value)
    _require_ingress_relay_source(CODE_SERVER_IMAGE)
    repo_digests = image_value.get("RepoDigests") or []
    image_digests = {
        reference.rsplit("@", 1)[1]
        for reference in repo_digests
        if isinstance(reference, str)
        and reference.count("@") == 1
        and reference.rsplit("@", 1)[1].startswith("sha256:")
    }
    if len(image_digests) != 1:
        pytest.skip("code-server E2E image has no unique immutable RepoDigest")
    image_digest = next(iter(image_digests))

    suffix = uuid.uuid4().hex[:12]
    image_alias = f"localhost/sm-code-server-{suffix}:e2e"
    image_reference = f"localhost/sm-code-server-{suffix}@{image_digest}"
    network = f"sm-runtime-dp-{suffix}"
    gateway = f"sm-runtime-gateway-{suffix}"
    nginx = f"sm-runtime-nginx-{suffix}"
    gitea_ssh_proxy = f"sm-runtime-gitea-ssh-{suffix}"
    panel = f"sm-runtime-panel-{suffix}"
    worker = f"sm-runtime-worker-{suffix}"
    scheduler = f"sm-runtime-scheduler-{suffix}"
    gitea = f"sm-runtime-gitea-{suffix}"
    redis = f"sm-runtime-redis-{suffix}"
    postgres = f"sm-runtime-gitea-postgres-{suffix}"
    s3 = f"sm-runtime-gitea-s3-{suffix}"
    gateway_name = f"workspace-runtime-gateway-{suffix}"
    panel_name = f"workspace-panel-{suffix}"
    gateway_state = f"sm-runtime-gateway-state-{suffix}"
    gateway_secrets = f"sm-runtime-gateway-secrets-{suffix}"
    ipc_volume = f"sm-runtime-ipc-{suffix}"
    panel_database_state = f"sm-runtime-panel-db-{suffix}"
    gitea_state = f"sm-runtime-gitea-state-{suffix}"
    gitea_repositories = f"sm-runtime-gitea-repositories-{suffix}"
    data_port = _free_port()
    control_port = _free_port()
    public_port = _free_port()
    gitea_port = _free_port()
    # The production-Agent compatibility slice still needs the same stable
    # externally configured origin that the Gateway accepts in deployment. It
    # does not enable any browser handoff; it only avoids falsely exercising a
    # random-port origin that production correctly rejects.
    use_stable_public_entry = (
        use_codex_browser or agent_execution_mode == "production"
    )
    try:
        public_scheme, public_host = _resolve_browser_endpoint(
            os.environ,
            use_codex_browser=use_stable_public_entry or use_preview,
            suffix=suffix,
        )
    except (RuntimeError, ValueError) as error:
        pytest.fail(str(error))
    try:
        workspace_base_host = _resolve_workspace_browser_base_host(
            os.environ,
            use_codex_browser=use_stable_public_entry or use_preview,
            suffix=suffix,
        )
    except (RuntimeError, ValueError) as error:
        pytest.fail(str(error))
    # Agent 的 host-gateway 映射要求目标主机名带点号，而 training-core 的
    # Git URL 校验拒绝把 https/ssh 指向回环主机。这里使用 RFC 6761 保留的
    # .test 顶级域模拟"管理员配置的托管 Git 域名"：带点、非回环、不会公开
    # 解析，仅通过测试内 host-gateway 映射 + nginx stream 到达本机 Gitea
    # （HTTP/Gitea UI 仍走 localhost:80，不受影响）。
    gitea_ssh_domain = "git.workspace-e2e.test"
    if use_stable_public_entry and not use_preview:
        configured_public_port = str(
            os.environ.get("WORKSPACE_RUNTIME_BROWSER_PUBLIC_PORT") or "80"
        ).strip()
        try:
            public_port = int(configured_public_port)
        except ValueError as error:
            pytest.fail("WORKSPACE_RUNTIME_BROWSER_PUBLIC_PORT must be an integer")
        if public_port not in {80, 443}:
            pytest.fail(
                "Codex browser E2E must use the stable HTTP 80 or HTTPS 443 entrypoint"
            )
    certificate_path: Path | None = None
    nginx_key_path: Path | None = None
    if public_scheme == "https":
        certificate_path, nginx_key_path = _resolve_browser_https_certificate(
            tmp_path,
            public_host,
            use_codex_browser=use_codex_browser,
            additional_hostnames=(
                f"ws-{'0' * 32}.{workspace_base_host}",
            ),
        )
    default_port = 443 if public_scheme == "https" else 80
    public_netloc = (
        public_host if use_preview or public_port == default_port else f"{public_host}:{public_port}"
    )
    public_origin = f"{public_scheme}://{public_netloc}"
    workspace_base_origin = public_origin

    def workspace_origin_for(workspace: str) -> str:
        normalized = str(uuid.UUID(workspace))
        if normalized != workspace:
            raise RuntimeError("Workspace id is invalid for public domain routing")
        if _WORKSPACE_PUBLIC_URL_STYLE == "base_path":
            return workspace_base_origin
        return (
            f"{public_scheme}://ws-{workspace.replace('-', '')}."
            f"{workspace_base_host}:{public_port}"
        )
    workspace_id = None if use_panel_create_start else str(uuid.uuid4())
    inventory_workspace_ids: list[str] = []
    project_id = str(uuid.uuid4())
    pool_id = str(uuid.uuid4())
    host_id = str(uuid.uuid4())
    host_instance_id = str(uuid.uuid4())
    placement_id = str(uuid.uuid4())
    lease_id = str(uuid.uuid4())
    template_id = str(uuid.uuid4())
    agent_image_reference = _immutable_image_reference(AGENT_IMAGE)
    agent_digest = agent_image_reference.rsplit("@", 1)[1]
    secret_dir = tmp_path / "trust"
    runtime_root = _portable_runtime_data_root()
    agent_log = tmp_path / "agent.log"
    nginx_config = tmp_path / "nginx.conf"
    nginx_access_log = tmp_path / "nginx-access.log"
    gitea_ssh_proxy_config = tmp_path / "gitea-ssh-nginx.conf"
    panel_browser_static = tmp_path / "panel"
    panel_data = tmp_path / "panel-data"
    panel_training_core_root = tmp_path / "training-core-plugin"
    gitea_secrets = tmp_path / "gitea-secrets"
    panel_username = f"workspace_e2e_{suffix}"
    panel_password = f"WorkspacePanelE2E@{suffix}"
    started = False
    panel_started = False
    worker_started = False
    scheduler_started = False
    gitea_started = False
    redis_started = False
    postgres_started = False
    s3_started = False
    gitea_ssh_proxy_started = False
    gitea_service_token = ""
    gitea_service_token_id = 0
    panel_access_token = ""
    nginx_egress_ip = ""
    agent_container: str | None = None
    gateway_client = None
    egress_network_preexisting = _docker_network_exists("sm-workspace-egress")

    postgres_admin_password = secrets.token_urlsafe(32)
    gitea_database_password = secrets.token_urlsafe(32)
    s3_root_user = f"smroot{suffix}"
    s3_root_password = secrets.token_urlsafe(32)
    s3_runtime_access_key = f"smrt{suffix}"
    # Exercise a valid secret beginning with a dash so CLI arguments cannot be misparsed.
    s3_runtime_secret_key = "-" + secrets.token_urlsafe(32)
    s3_inventory_access_key = f"sminv{suffix}"
    s3_inventory_secret_key = secrets.token_urlsafe(32)

    try:
        if use_codex_browser:
            _build_panel_browser_static(panel_browser_static)
        nginx_access_log.write_text("", encoding="utf-8")
        _docker("tag", CODE_SERVER_IMAGE, image_alias)
        # Provision trust with the actual Gateway TLS implementation.
        secret_dir.mkdir(mode=0o700)
        bootstrap_file = RUNTIME_PYTHON_ROOT.parent / "bootstrap_secrets.py"
        trust = json.loads(_docker(
            "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "0:0", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=1m",
            "--mount",
            f"type=bind,src={bootstrap_file},dst=/opt/workspace-runtime/plugins/training/training-workspace/bootstrap_secrets.py,readonly",
            "--mount", f"type=bind,src={secret_dir},dst=/trust",
            "--entrypoint", "python3", GATEWAY_IMAGE,
            "/opt/workspace-runtime/plugins/training/training-workspace/bootstrap_secrets.py",
            "--output-dir", "/trust", "--host-id", host_id,
            "--host-instance-id", host_instance_id, "--gateway-server-name", gateway_name,
            "--agent-digest", agent_digest, "--image-digest", image_digest,
            "--image-reference", image_reference, "--ticket-key-id", "runtime-e2e-key",
        ))
        trusted_hosts = json.loads(
            (secret_dir / "trusted-hosts.json").read_text(encoding="utf-8")
        )
        entries = trusted_hosts.get("hosts") if isinstance(trusted_hosts, dict) else None
        if not isinstance(entries, list) or len(entries) != 1:
            raise RuntimeError("E2E trusted Host record is invalid")
        trusted_host = entries[0]
        if (
            not isinstance(trusted_host, dict)
            or trusted_host.get("host_id") != host_id
            or trusted_host.get("host_instance_id") != host_instance_id
            or trusted_host.get("certificate_fingerprint_sha256")
            != trust["WORKSPACE_AGENT_CERTIFICATE_SHA256"]
            or not isinstance(trusted_host.get("certificate_serial"), str)
        ):
            raise RuntimeError("E2E trusted Host identity is invalid")
        agent_certificate_fingerprint = trusted_host[
            "certificate_fingerprint_sha256"
        ]
        agent_certificate_serial = trusted_host["certificate_serial"]
        _docker("network", "create", network)
        if not egress_network_preexisting:
            _docker(
                "network",
                "create",
                "--driver",
                "bridge",
                "--label",
                "sm.workspace.egress_network=true",
                "sm-workspace-egress",
            )
        _docker("volume", "create", gateway_state)
        _docker("volume", "create", gateway_secrets)
        _docker("volume", "create", ipc_volume)
        _docker("volume", "create", panel_database_state)
        if use_panel_create_start:
            _docker("volume", "create", gitea_state)
            _docker("volume", "create", gitea_repositories)
            for secret_name, secret_value in (
                ("gitea_db_password", gitea_database_password),
                ("gitea_minio_access_key", s3_runtime_access_key),
                ("gitea_minio_secret_key", s3_runtime_secret_key),
                ("gitea_inventory_minio_access_key", s3_inventory_access_key),
                ("gitea_inventory_minio_secret_key", s3_inventory_secret_key),
                ("gitea_backup_minio_access_key", f"smbak{suffix}"),
                ("gitea_backup_minio_secret_key", secrets.token_urlsafe(32)),
                ("gitea_restore_minio_access_key", f"smres{suffix}"),
                ("gitea_restore_minio_secret_key", secrets.token_urlsafe(32)),
                ("gitea_lfs_verify_minio_access_key", f"smlfs{suffix}"),
                ("gitea_lfs_verify_minio_secret_key", secrets.token_urlsafe(32)),
                ("gitea_secret_key", secrets.token_urlsafe(48)),
                ("gitea_internal_token", secrets.token_urlsafe(48)),
                # Match the production generator: Gitea validates these as
                # URL-safe encodings of exactly 32 bytes when its CLI loads
                # the file-backed OAuth and LFS secret URIs.
                ("gitea_lfs_jwt_secret", secrets.token_urlsafe(32)),
                ("gitea_oauth2_jwt_secret", secrets.token_urlsafe(32)),
            ):
                _write_e2e_secret(gitea_secrets, secret_name, secret_value)
            _docker(
                "run",
                "-d",
                "--name",
                postgres,
                "--network",
                network,
                "--network-alias",
                "postgres",
                "-e",
                "POSTGRES_USER=Tenon",
                "-e",
                f"POSTGRES_PASSWORD={postgres_admin_password}",
                "-e",
                "POSTGRES_DB=sm_sys_data",
                POSTGRES_IMAGE,
            )
            postgres_started = True
            _wait_until(
                lambda: _docker_succeeds(
                    "exec",
                    postgres,
                    "pg_isready",
                    "-U",
                    "Tenon",
                    "-d",
                    "sm_sys_data",
                ),
                timeout=60,
                label="Gitea PostgreSQL readiness",
            )
            _docker(
                "run",
                "--rm",
                "--network",
                network,
                "--mount",
                (
                    f"type=bind,src={plugin_paths('scm-gitea').root / 'deploy/gitea/init-db.sh'},"
                    "dst=/opt/tenon/gitea/init-db.sh,readonly"
                ),
                "--mount",
                f"type=bind,src={gitea_secrets},dst=/run/secrets,readonly",
                "-e",
                "POSTGRES_HOST=postgres",
                "-e",
                "POSTGRES_PORT=5432",
                "-e",
                "POSTGRES_USER=Tenon",
                "-e",
                f"POSTGRES_PASSWORD={postgres_admin_password}",
                "-e",
                "POSTGRES_DB=sm_sys_data",
                POSTGRES_IMAGE,
                "sh",
                "/opt/tenon/gitea/init-db.sh",
            )
            _docker(
                "run",
                "-d",
                "--name",
                s3,
                "--network",
                network,
                "--network-alias",
                "s3",
                "-e",
                f"RUSTFS_ACCESS_KEY={s3_root_user}",
                "-e",
                f"RUSTFS_SECRET_KEY={s3_root_password}",
                "-e",
                "RUSTFS_VOLUMES=/data",
                "-e",
                "RUSTFS_ADDRESS=0.0.0.0:9000",
                S3_IMAGE,
            )
            s3_started = True
            _docker(
                "run",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "/bin/sh",
                "--mount",
                (
                    f"type=bind,src={plugin_paths('scm-gitea').root / 'deploy/gitea/init-minio.sh'},"
                    "dst=/opt/tenon/gitea/init-minio.sh,readonly"
                ),
                "--mount",
                f"type=bind,src={plugin_paths('scm-gitea').root / 'deploy/gitea'},dst=/policies,readonly",
                "--mount",
                f"type=bind,src={gitea_secrets},dst=/run/secrets,readonly",
                "-e",
                "RUSTFS_URL=http://s3:9000",
                "-e",
                f"RUSTFS_ACCESS_KEY={s3_root_user}",
                "-e",
                f"RUSTFS_SECRET_KEY={s3_root_password}",
                S3_MC_IMAGE,
                "/opt/tenon/gitea/init-minio.sh",
                timeout=180,
            )
            _docker(
                "run",
                "-d",
                "--name",
                redis,
                "--network",
                network,
                "--network-alias",
                "redis",
                REDIS_IMAGE,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            )
            redis_started = True
            _docker(
                "run",
                "-d",
                "--name",
                gitea,
                "--network",
                network,
                "--network-alias",
                "gitea",
                "-p",
                f"127.0.0.1:{gitea_port}:3000",
                "--mount",
                f"type=volume,src={gitea_state},dst=/data",
                "--mount",
                (
                    f"type=volume,src={gitea_repositories},"
                    "dst=/data/git/repositories"
                ),
                "--mount",
                (
                    f"type=bind,src={plugin_paths('scm-gitea').root / 'deploy/gitea/entrypoint.sh'},"
                    "dst=/usr/local/bin/tenon-gitea-entrypoint,readonly"
                ),
                "--mount",
                f"type=bind,src={gitea_secrets},dst=/run/secrets,readonly",
                "--entrypoint",
                "/usr/local/bin/tenon-gitea-entrypoint",
                "-e",
                f"GITEA_DOMAIN={public_host}",
                "-e",
                f"GITEA_ROOT_URL={public_origin}{_GITEA_PUBLIC_BASE_PATH}/",
                "-e",
                f"GITEA_SSH_DOMAIN={gitea_ssh_domain}",
                "-e",
                "GITEA_SSH_PORT=443",
                "-e",
                "GITEA_MINIO_ENDPOINT=s3:9000",
                "-e",
                "GITEA_MINIO_USE_SSL=false",
                "-e",
                "GITEA_MINIO_SERVE_DIRECT=false",
                GITEA_IMAGE,
            )
            gitea_started = True
            _wait_until(
                lambda: _http_json(gitea_port, "/api/healthz")[0] == 200,
                timeout=90,
                label="Gitea API health",
            )
            gitea_ssh_host_key = _docker(
                "exec",
                gitea,
                "sh",
                "-c",
                "cat /data/ssh/ssh_host_ed25519_key.pub",
            )
            host_key_fields = gitea_ssh_host_key.split()
            if (
                len(host_key_fields) < 2
                or host_key_fields[0] != "ssh-ed25519"
                or not re.fullmatch(r"[A-Za-z0-9+/]+=*", host_key_fields[1])
            ):
                raise RuntimeError("Gitea SSH Ed25519 host key is invalid")
            gitea_ssh_known_hosts = (
                f"[{gitea_ssh_domain}]:443 ssh-ed25519 {host_key_fields[1]}\n"
            )
            service_username = "sm-scm-service"
            service_password = f"WorkspaceGiteaE2E@{suffix}"
            _docker(
                "exec",
                "--user",
                "git",
                gitea,
                "gitea",
                "admin",
                "user",
                "create",
                "--username",
                service_username,
                "--email",
                f"{service_username}@users.invalid",
                "--password",
                service_password,
                "--admin",
                "--must-change-password=false",
            )
            basic = base64.b64encode(
                f"{service_username}:{service_password}".encode("utf-8")
            ).decode("ascii")
            token_status, token_payload = _http_json(
                gitea_port,
                f"/api/v1/users/{service_username}/tokens",
                method="POST",
                body={"name": "workspace-e2e-provider", "scopes": ["all"]},
                headers={"Authorization": f"Basic {basic}"},
            )
            if token_status != 201:
                raise RuntimeError(
                    f"Gitea service token creation failed: {token_status} {token_payload}"
                )
            gitea_service_token = str(token_payload.get("sha1") or "")
            gitea_service_token_id = int(token_payload.get("id") or 0)
            if not gitea_service_token or gitea_service_token_id < 1:
                raise RuntimeError("Gitea service token response is invalid")
        seed_module = (
            "workspace_panel_infra_seed"
            if use_panel_create_start
            else "workspace_panel_seed"
        )
        _docker(
            "run",
            "--rm",
            "--user",
            "0:0",
            "--entrypoint",
            "/bin/sh",
            "--mount",
            f"type=bind,src={secret_dir},dst=/source,readonly",
            "--mount",
            f"type=volume,src={gateway_secrets},dst=/target",
            GATEWAY_IMAGE,
            "-ec",
            (
                "cp /source/ca.pem /source/gateway.pem /source/gateway.key "
                "/source/ticket-public-keys.json /source/trusted-hosts.json "
                "/source/control-hmac /target/; "
                "chown -R 65532:65532 /target; chmod 0500 /target; "
                "chmod 0400 /target/*"
            ),
        )
        ingress_secret = (secret_dir / "ingress-proxy-secret").read_text(
            encoding="ascii"
        ).strip()
        gateway_source_mounts: list[str] = []
        if not use_image_only:
            # Source overlays are retained only for local diagnosis of a stale
            # image. Release acceptance must set IMAGE_ONLY=1, which executes
            # the immutable Gateway image exactly as deployed.
            gateway_source_mounts.extend((
                "--mount",
                (
                    f"type=bind,src={RUNTIME_PYTHON_ROOT / 'workspace_runtime_gateway'},"
                    "dst=/opt/workspace-runtime/plugins/training-workspace/python/"
                    "workspace_runtime_gateway,readonly"
                ),
                "--mount",
                (
                    f"type=bind,src={RUNTIME_PYTHON_ROOT / 'workspace_runtime_contracts.py'},"
                    "dst=/opt/workspace-runtime/plugins/training-workspace/python/"
                    "workspace_runtime_contracts.py,readonly"
                ),
                "--mount",
                (
                    f"type=bind,src={HOST_CONTRACTS_FILE},"
                    "dst=/opt/workspace-runtime/src/apps/core/runtime_control/"
                    "contracts.py,readonly"
                ),
            ))
        _docker(
            "run",
            "-d",
            "--name",
            gateway,
            "--network",
            network,
            "--network-alias",
            gateway_name,
            "-p",
            f"127.0.0.1:{data_port}:8080",
            "-p",
            f"127.0.0.1:{control_port}:8443",
            "--mount",
            f"type=volume,src={gateway_state},dst=/var/lib/workspace-gateway",
            "--mount",
            f"type=volume,src={gateway_secrets},dst=/run/secrets,readonly",
            *gateway_source_mounts,
            "-e",
            "WORKSPACE_GATEWAY_DATABASE=/var/lib/workspace-gateway/gateway.sqlite3",
            "-e",
            f"WORKSPACE_GATEWAY_PANEL_ORIGIN={public_origin}",
            "-e",
            f"WORKSPACE_GATEWAY_WORKSPACE_ORIGIN={workspace_base_origin}",
            "-e",
            f"WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE={_WORKSPACE_PUBLIC_URL_STYLE}",
            "-e",
            f"WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH={_WORKSPACE_PUBLIC_BASE_PATH}",
            "-e",
            "WORKSPACE_RUNTIME_CA_FILE=/run/secrets/ca.pem",
            "-e",
            "WORKSPACE_GATEWAY_CERTIFICATE_FILE=/run/secrets/gateway.pem",
            "-e",
            "WORKSPACE_GATEWAY_PRIVATE_KEY_FILE=/run/secrets/gateway.key",
            "-e",
            "WORKSPACE_TICKET_PUBLIC_KEYS_FILE=/run/secrets/ticket-public-keys.json",
            "-e",
            "WORKSPACE_TRUSTED_HOSTS_FILE=/run/secrets/trusted-hosts.json",
            "-e",
            "WORKSPACE_GATEWAY_MANAGEMENT_SECRET_FILE=/run/secrets/control-hmac",
            "-e",
            (
                "WORKSPACE_PANEL_RUNTIME_EVENT_URL="
                f"http://{panel_name}:8000/_internal/runtime/events"
            ),
            GATEWAY_IMAGE,
        )
        time.sleep(0.5)
        gateway_process_state = _docker(
            "inspect",
            gateway,
            "--format",
            "{{json .State}}",
        )
        if json.loads(gateway_process_state).get("Running") is not True:
            raise RuntimeError(
                f"Gateway exited during startup: {gateway_process_state}"
            )
        _wait_until(
            lambda: _http_text(data_port, "/healthz")[0] == 200,
            timeout=15,
            label="Gateway health",
        )

        if public_scheme == "https":
            public_listeners = f"""
        listen 443 ssl;
        {f'listen {public_port} ssl;' if public_port != 443 else ''}
        ssl_certificate /run/e2e/nginx.pem;
        ssl_certificate_key /run/e2e/nginx.key;"""
            nginx_container_port = 443
        else:
            public_listeners = f"""
        listen 80;
        {f'listen {public_port};' if public_port != 80 else ''}"""
            nginx_container_port = 80
        panel_static_locations = ""
        if use_codex_browser:
            panel_static_locations = """
        location = /index.html {
            root /www/static;
            try_files /index.html =404;
            add_header Cache-Control "no-cache, no-store, must-revalidate" always;
        }
        location ^~ /assets/ {
            root /www/static;
            try_files $uri =404;
            add_header Cache-Control "public, max-age=31536000, immutable" always;
        }
"""
        ssh_stream_block = ""
        if public_scheme == "http":
            # HTTP 模式由公开 Nginx 兼任 Gitea SSH 流入口。HTTPS 模式则由
            # 下方的内网 SSH 代理使用同一固定 443，避免把 TLS 与 SSH
            # 混在同一个监听器。
            ssh_stream_block = """
stream {
    server {
        listen 443;
        proxy_pass gitea:22;
        proxy_connect_timeout 5s;
        proxy_timeout 1h;
        proxy_socket_keepalive on;
    }
}
"""
        nginx_config.write_text(
            f"""
events {{}}
http {{
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    access_log /dev/stdout combined;
    access_log /var/log/nginx/e2e-access.log combined;
    map $http_upgrade $connection_upgrade {{
        default upgrade;
        '' close;
    }}
    server {{
{public_listeners}
        server_name {public_host};
        location = /e2e-ready {{
            add_header Content-Type text/plain;
            return 200 'ready';
        }}
        location /api/ {{
            resolver 127.0.0.11 valid=1s ipv6=off;
            set $panel_backend {panel_name}:8000;
            proxy_pass http://$panel_backend;
            proxy_http_version 1.1;
            proxy_set_header X-Runtime-Ingress-Workspace-Origin "{workspace_base_origin}";
            proxy_set_header X-Runtime-Ingress-Workspace-Url-Style "{_WORKSPACE_PUBLIC_URL_STYLE}";
            proxy_set_header X-Runtime-Ingress-Workspace-Base-Path "{_WORKSPACE_PUBLIC_BASE_PATH}";
            proxy_set_header X-SM-Trusted-Ingress-Token "{ingress_secret}";
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_request_buffering off;
            proxy_buffering off;
            client_max_body_size 1m;
        }}
{panel_static_locations}
        location ~ "^{_WORKSPACE_PUBLIC_BASE_PATH}/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}/workspaces/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}/code-server(?:/|$)" {{
            set $workspace_gateway {gateway_name}:8080;
            proxy_pass http://$workspace_gateway;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            client_max_body_size 0;
        }}
        location = {_GITEA_PUBLIC_BASE_PATH}/_panel_sso {{
            rewrite ^ /api/plugins/{scm_provider_id}/sso/exchange break;
            proxy_pass http://{panel_name}:8000;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto $scheme;
            client_max_body_size 8k;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/_panel_sso$" {{
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/_panel_sso$" /api/plugins/{scm_provider_id}/sso/exchange break;
            proxy_pass http://{panel_name}:8000;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto $scheme;
            client_max_body_size 8k;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/(?:assets/|img/|css/|js/|fonts/|favicon\\.ico$)" {{
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header X-WEBAUTH-USER "";
            proxy_set_header X-WEBAUTH-EMAIL "";
            proxy_buffering on;
            proxy_read_timeout 60s;
            client_max_body_size 10m;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/(?:api/|[^/]+/[^/]+\\.git/|login/oauth/|user/login(?:/|$))" {{
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Authorization $http_authorization;
            proxy_set_header X-WEBAUTH-USER "";
            proxy_set_header X-WEBAUTH-EMAIL "";
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            client_max_body_size 0;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea(?:/|$)" {{
            set $gitea_sso_next_uri $uri;
            error_page 401 = @panel_gitea_sso_launcher;
            auth_request /_panel_gitea_path_auth;
            auth_request_set $gitea_path_sso_user $upstream_http_x_webauth_user;
            auth_request_set $gitea_path_sso_email $upstream_http_x_webauth_email;
            auth_request_set $gitea_path_sso_cookie $upstream_http_set_cookie;
            add_header Set-Cookie $gitea_path_sso_cookie always;
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}(?:/[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}})?/gitea/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header X-WEBAUTH-USER $gitea_path_sso_user;
            proxy_set_header X-WEBAUTH-EMAIL $gitea_path_sso_email;
            proxy_set_header X-WEBAUTH-FULLNAME "";
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}/(?:assets/|img/|css/|js/|fonts/|favicon\\.ico$)" {{
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header X-WEBAUTH-USER "";
            proxy_set_header X-WEBAUTH-EMAIL "";
            proxy_buffering on;
            proxy_read_timeout 60s;
            client_max_body_size 10m;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}/(?:api/|[^/]+/[^/]+\\.git/|login/oauth/|user/login(?:/|$))" {{
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Authorization $http_authorization;
            proxy_set_header X-WEBAUTH-USER "";
            proxy_set_header X-WEBAUTH-EMAIL "";
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            client_max_body_size 0;
        }}
        location ~ "^{_GITEA_PUBLIC_BASE_PATH}(?:/|$)" {{
            set $gitea_sso_next_uri $uri;
            error_page 401 = @panel_gitea_sso_launcher;
            auth_request /_panel_gitea_path_auth;
            auth_request_set $gitea_root_sso_user $upstream_http_x_webauth_user;
            auth_request_set $gitea_root_sso_email $upstream_http_x_webauth_email;
            auth_request_set $gitea_root_sso_cookie $upstream_http_set_cookie;
            add_header Set-Cookie $gitea_root_sso_cookie always;
            rewrite "^{_GITEA_PUBLIC_BASE_PATH}/?(.*)$" /$1 break;
            proxy_pass http://gitea:3000;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header X-WEBAUTH-USER $gitea_root_sso_user;
            proxy_set_header X-WEBAUTH-EMAIL $gitea_root_sso_email;
            proxy_set_header X-WEBAUTH-FULLNAME "";
        }}
        # 与生产 Nginx 一致：Panel 使用 Bearer JWT，而 Gitea Web UI 只接收
        # HttpOnly SSO Cookie。首次访问项目 Gitea 路径时回退同源 Launcher，
        # 由其自动换取一次性 ticket 并返回原路径，用户不需要确认授权。
        location @panel_gitea_sso_launcher {{
            return 302 /plugins/scm-gitea?next=$gitea_sso_next_uri;
        }}
        location = /_panel_gitea_path_auth {{
            internal;
            proxy_pass http://{panel_name}:8000/api/plugins/{scm_provider_id}/sso/auth;
            proxy_pass_request_body off;
            proxy_set_header Content-Length "";
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Cookie $http_cookie;
        }}
        location = / {{
            root /www/static;
            try_files /index.html =404;
        }}
        location / {{
            root /www/static;
            try_files $uri $uri/ /index.html;
        }}
    }}
    server {{
{public_listeners}
        server_name "~^ws-[0-9a-f]{{32}}\\.{re.escape(workspace_base_host)}$";
        location / {{
            proxy_pass http://{gateway_name}:8080;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_set_header Host $http_host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_request_buffering off;
            proxy_buffering off;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            client_max_body_size 0;
        }}
    }}
}}
{ssh_stream_block}
""".strip()
            + "\n",
            encoding="utf-8",
        )
        nginx_arguments = [
            "run",
            "-d",
            "--name",
            nginx,
            "--network",
            network,
            "-p",
            f"127.0.0.1:{public_port}:{nginx_container_port}",
            "--mount",
            f"type=bind,src={nginx_config},dst=/etc/nginx/nginx.conf,readonly",
            "--mount",
            f"type=bind,src={nginx_access_log},dst=/var/log/nginx/e2e-access.log",
        ]
        if public_scheme == "http" and not use_preview:
            nginx_arguments.extend(
                (
                    "-p",
                    "127.0.0.1:443:443",
                )
            )
        if use_codex_browser:
            nginx_arguments.extend(
                (
                    "--add-host",
                    "host.docker.internal:host-gateway",
                    "--mount",
                        (
                            f"type=bind,src={panel_browser_static},"
                            "dst=/www/static,readonly"
                        ),
                )
            )
        if public_scheme == "https":
            if certificate_path is None or nginx_key_path is None:
                raise RuntimeError("HTTPS entrypoint TLS material is unavailable")
            nginx_arguments.extend(
                (
                    "--mount",
                    (
                        f"type=bind,src={certificate_path},"
                        "dst=/run/e2e/nginx.pem,readonly"
                    ),
                    "--mount",
                    (f"type=bind,src={nginx_key_path},dst=/run/e2e/nginx.key,readonly"),
                )
            )
        nginx_arguments.append(NGINX_IMAGE)
        _docker(*nginx_arguments)
        ssh_egress_target = nginx
        if public_scheme == "https":
            gitea_ssh_proxy_config.write_text(
                """
events {}
stream {
    server {
        listen 443;
        proxy_pass gitea:22;
        proxy_connect_timeout 5s;
        proxy_timeout 1h;
        proxy_socket_keepalive on;
    }
}
""".strip()
                + "\n",
                encoding="utf-8",
            )
            _docker(
                "run",
                "-d",
                "--name",
                gitea_ssh_proxy,
                "--network",
                network,
                "--mount",
                (
                    f"type=bind,src={gitea_ssh_proxy_config},"
                    "dst=/etc/nginx/nginx.conf,readonly"
                ),
                NGINX_IMAGE,
            )
            gitea_ssh_proxy_started = True
            _wait_until(
                lambda: _docker(
                    "inspect",
                    "--format",
                    "{{.State.Running}}",
                    gitea_ssh_proxy,
                    check=False,
                )
                == "true",
                timeout=15,
                label="HTTPS Gitea SSH proxy readiness",
            )
            ssh_egress_target = gitea_ssh_proxy
        if public_scheme == "https":
            # 浏览器 HTTPS 入口仍需参与受信任入站 IP 校验；Git SSH 则绑定
            # 到独立的内网代理，两者绝不共用同一个 TCP 监听器。
            _docker(
                "network",
                "connect",
                "--alias",
                public_host,
                "sm-workspace-egress",
                nginx,
            )
            _docker(
                "network",
                "connect",
                "--alias",
                gitea_ssh_domain,
                "sm-workspace-egress",
                ssh_egress_target,
            )
        else:
            # HTTP 模式下公开 Nginx 同时承载面板和 Git SSH 入口。
            _docker(
                "network",
                "connect",
                "--alias",
                public_host,
                "--alias",
                gitea_ssh_domain,
                "sm-workspace-egress",
                nginx,
            )
        nginx_egress_raw = _docker(
            "inspect",
            "--format",
            '{{with index .NetworkSettings.Networks "sm-workspace-egress"}}{{.IPAddress}}{{end}}',
            nginx,
        ).strip()
        try:
            nginx_egress_address = ipaddress.ip_address(nginx_egress_raw)
        except ValueError as error:
            raise RuntimeError("Nginx E2E ingress address is invalid") from error
        if (
            nginx_egress_address.version != 4
            or not nginx_egress_address.is_private
            or nginx_egress_address.is_loopback
            or nginx_egress_address.is_link_local
            or nginx_egress_address.is_multicast
            or nginx_egress_address.is_unspecified
        ):
            raise RuntimeError("Nginx E2E ingress address is unsafe")
        nginx_egress_ip = str(nginx_egress_address)
        _wait_until(
            lambda: (
                _public_status(
                    public_port,
                    "/e2e-ready",
                    host=public_netloc,
                    scheme=public_scheme,
                )
                == 200
            ),
            timeout=15,
            label="Nginx public entrypoint",
        )

        panel_data.mkdir()
        shutil.copytree(
            plugin_paths("training-core").root,
            panel_training_core_root,
            ignore=shutil.ignore_patterns("venv", "data", "logs", "__pycache__", "*.pyc"),
        )
        training_core_venv_cache_value = str(
            os.environ.get("WORKSPACE_RUNTIME_TRAINING_CORE_VENV_CACHE") or ""
        ).strip()
        cached_venv_ready = False
        if training_core_venv_cache_value:
            training_core_venv_cache = Path(training_core_venv_cache_value)
            if not (training_core_venv_cache / "pyvenv.cfg").is_file():
                raise RuntimeError("training-core E2E venv cache is invalid")
            shutil.copytree(
                training_core_venv_cache,
                panel_data / "plugin-venvs" / "training-core",
                symlinks=True,
            )
            cached_venv_ready = _docker_succeeds(
                "run",
                "--rm",
                "--mount",
                (
                    f"type=bind,src={panel_data},dst=/app/data,readonly"
                ),
                PANEL_IMAGE,
                "sh",
                "-ec",
                (
                    "/app/data/plugin-venvs/training-core/bin/python -m pip --version"
                ),
            )
            if not cached_venv_ready:
                shutil.rmtree(panel_data / "plugin-venvs" / "training-core")
                print(
                    "training-core E2E venv cache is incompatible with the Panel image; "
                    "creating a fresh container venv"
                )
        if cached_venv_ready:
            # The isolated Panel's built-in auth adapter also has an installed
            # dependency cache when supplied by the local fixture preparation.
            auth_cache = training_core_venv_cache.parent / "2fa-totp"
            if (auth_cache / "pyvenv.cfg").is_file():
                shutil.copytree(auth_cache, panel_data / "plugin-venvs" / "2fa-totp", symlinks=True)
        if not cached_venv_ready:
            _docker(
                "run",
                "--rm",
                "--mount",
                f"type=bind,src={ROOT},dst=/app",
                "--mount",
                (
                    f"type=bind,src={panel_training_core_root},"
                    "dst=/app/src/plugins/training/training-core"
                ),
                "--mount",
                f"type=bind,src={panel_data},dst=/app/data",
                "-e", "DJANGO_SETTINGS_MODULE=Tenon.settings",
                "-e", "DEBUG=True",
                "-e", "SKIP_READY_DB_ACCESS=1",
                "-e", "PLUGIN_VENV_ROOT=/app/data/plugin-venvs",
                PANEL_IMAGE,
                "python",
                "-c",
                (
                    "from src.apps.plugin.core.venv_manager import plugin_venv_manager as v; "
                    "p='/app/src/plugins/training/training-core'; "
                    "ok,msg=v.create_venv(p); "
                    "assert ok, msg; "
                    "ok,msg=v.install_requirements(p); "
                    "assert ok, msg"
                ),
                timeout=600,
            )

        # Agent 必须以容器运行：其自身 HOSTNAME 即 Docker 容器 ID，Docker
        # daemon 数据根也通过 inspect 自身挂载来反推宿主路径。默认 portable
        # 模式仅服务 macOS 浏览器验收；production 模式则直接执行镜像内正式
        # Agent 入口，不导入或替换任何生产 adapter。
        agent_data_mount = "/srv/tenon/portable-agent-data"
        agent_enrollment_dir = tmp_path / "agent-enrollment"
        agent_enrollment_dir.mkdir(mode=0o700, exist_ok=True)
        portable_tests_e2e_root = (
            plugin_paths_for(__file__).tests / "e2e"
        )
        agent_environment = {
            "PYTHONPATH": (
                "/opt/e2e:/opt/workspace-runtime/plugins/training-workspace/python"
                if use_image_only and agent_execution_mode == "portable"
                else "/opt/workspace-runtime/plugins/training-workspace/python"
                if use_image_only
                else "/opt/e2e:/opt/runtime-src"
                if agent_execution_mode == "portable"
                else "/opt/runtime-src"
            ),
            "WORKSPACE_RUNTIME_DOCKER_EXECUTABLE": "/usr/bin/docker",
            "WORKSPACE_RUNTIME_SECURITY_MODE": "trusted_single_tenant",
            "WORKSPACE_RUNTIME_UPSTREAM_HOST": "host.docker.internal",
            # HTTP 模式下 Gitea SSH 使用宿主机端口；HTTPS 模式下 Git 由独立
            # 内网代理提供同一固定 443，不能再把域名重写到宿主机。
            "WORKSPACE_RUNTIME_LOCAL_GIT_HOST_GATEWAY_HOST": (
                gitea_ssh_domain if public_scheme == "http" else ""
            ),
            "WORKSPACE_GATEWAY_HOST": gateway_name,
            "WORKSPACE_GATEWAY_CONTROL_PORT": "8443",
            "WORKSPACE_GATEWAY_SERVER_NAME": gateway_name,
            "WORKSPACE_GATEWAY_CERTIFICATE_SHA256": trust[
                "WORKSPACE_GATEWAY_CERTIFICATE_SHA256"
            ],
            "WORKSPACE_RUNTIME_HOST_ID": host_id,
            "WORKSPACE_RUNTIME_HOST_INSTANCE_ID": host_instance_id,
            "WORKSPACE_RUNTIME_AGENT_DIGEST": agent_digest,
            "WORKSPACE_RUNTIME_AGENT_IMAGE": agent_image_reference,
            "WORKSPACE_RUNTIME_DATA_ROOT": agent_data_mount,
            "WORKSPACE_RUNTIME_IPC_VOLUME_NAME": ipc_volume,
            "WORKSPACE_RUNTIME_AGENT_READY_FILE": "/run/enrollment/agent-ready",
            "WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE": (
                "/run/e2e-secrets/image-catalog.json"
            ),
            "WORKSPACE_RUNTIME_CA_FILE": "/run/e2e-secrets/ca.pem",
            "WORKSPACE_AGENT_CERTIFICATE_FILE": "/run/e2e-secrets/agent.pem",
            "WORKSPACE_AGENT_PRIVATE_KEY_FILE": "/run/e2e-secrets/agent.key",
        }
        if agent_execution_mode == "portable":
            agent_environment.update({
                "WORKSPACE_RUNTIME_PORTABLE_E2E": "1",
                "WORKSPACE_RUNTIME_PORTABLE_FORCE_STOP_WITHOUT_IPC": "1",
                "WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP": nginx_egress_ip,
            })
        def tunnel_accepted() -> bool:
            status, metrics = _http_text(data_port, "/metrics")
            return (
                status == 200
                and f'host="{host_id}"' in metrics
                and 'result="accepted"' in metrics
            )

        def start_agent_tunnel() -> None:
            nonlocal agent_container
            if agent_container is not None:
                return
            agent_container = (
                f"sm-workspace-e2e-portable-agent-{suffix}"
                if agent_execution_mode == "portable"
                else f"sm-workspace-e2e-production-agent-{suffix}"
            )
            # Agent 的首次心跳和卷用量回调都依赖 Panel 的持久化投影。
            # 先完成 Panel 种子与 Daphne 就绪，才能让直连与控制面路径共享
            # 同一条真实启动顺序，而不是在初始化期制造不可重放的回调失败。
            _docker("rm", "-f", agent_container, check=False)
            environment_arguments: list[str] = []
            for environment_key, environment_value in agent_environment.items():
                environment_arguments.extend(
                    ("-e", f"{environment_key}={environment_value}")
                )
            agent_source_mounts: list[str] = []
            if not use_image_only:
                agent_source_mounts.extend((
                    "--mount",
                    (
                        f"type=bind,src={RUNTIME_PYTHON_ROOT},"
                        "dst=/opt/runtime-src,readonly"
                    ),
                    "--mount",
                    (
                        f"type=bind,src={HOST_CONTRACTS_FILE},"
                        "dst=/opt/workspace-runtime/src/apps/core/runtime_control/"
                        "contracts.py,readonly"
                    ),
                ))
            agent_runtime_mounts: list[str] = []
            agent_command = (
                ("python", "-m", "workspace_runtime_portable_agent")
                if agent_execution_mode == "portable"
                else ("python", "-m", "workspace_runtime_agent.main")
            )
            # All real Agent modes execute the same fail-closed namespace
            # startup gate. These existing control-plane privileges are for
            # the disposable Agent only, never for a workspace container.
            agent_runtime_mounts.extend((
                "--pid=host",
                "--cgroupns=host",
                "--mount",
                "type=bind,src=/sys/fs/cgroup,dst=/sys/fs/cgroup",
            ))
            _docker(
                "run",
                "-d",
                "--name",
                agent_container,
                "--network",
                network,
                "--add-host",
                "host.docker.internal:host-gateway",
                "--mount",
                "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
                "--mount",
                (
                    f"type=bind,src={runtime_root},"
                    f"dst={agent_data_mount}"
                ),
                # Agent 的 IPC socket 必须落在 Docker-managed volume 上：
                # Docker Desktop 的 macOS bind mount 对 Unix socket 的
                # chmod/chown 会报 EINVAL（virtiofs）。
                "--mount",
                (
                    f"type=volume,src={ipc_volume},"
                    "dst=/run/workspace-runtime-agent/ipc"
                ),
                "--mount",
                f"type=bind,src={secret_dir},dst=/run/e2e-secrets,readonly",
                "--mount",
                f"type=bind,src={agent_enrollment_dir},dst=/run/enrollment",
                *(
                    (
                        "--mount",
                        (
                            f"type=bind,src={portable_tests_e2e_root},"
                            "dst=/opt/e2e,readonly"
                        ),
                    )
                    if agent_execution_mode == "portable"
                    else ()
                ),
                *agent_source_mounts,
                *agent_runtime_mounts,
                *environment_arguments,
                AGENT_IMAGE,
                *agent_command,
            )
            _docker(
                "network",
                "connect",
                "sm-workspace-egress",
                agent_container,
                check=False,
            )
            _wait_until(
                tunnel_accepted,
                timeout=60,
                label="authenticated Agent tunnel",
            )

        control_secret = (secret_dir / "control-hmac").read_bytes().strip()
        gateway_client = GatewayManagementClient(
            base_url=f"http://127.0.0.1:{data_port}",
            secret=control_secret,
        )
        command = None
        direct_start_request = None
        if not use_panel_create_start:
            payload = _runtime_payload(
                workspace_id=workspace_id,
                project_id=project_id,
                host_id=host_id,
                placement_id=placement_id,
                lease_id=lease_id,
                image_digest=image_digest,
            )
            command = parse_runtime_start_command(payload)
            route = {
                "schema_version": 1,
                "route_id": str(uuid.uuid4()),
                # Gateway route publication is a core Runtime contract.  Keep
                # the Workspace domain name at the plugin boundary only.
                "resource_id": workspace_id,
                "host_id": host_id,
                "host_instance_id": host_instance_id,
                "lease_id": lease_id,
                "fencing_epoch": 1,
                "placement_id": placement_id,
                "placement_version": 1,
                "route_version": 1,
                "spec_sha256": command.spec_sha256,
                "endpoint_ref": f"runtime-endpoint://{host_id}/{workspace_id}",
                "transport": "reverse_tunnel",
                "idempotency_key": f"runtime-e2e-route:{workspace_id}",
            }
            # 卷用量在 Agent 启动阶段就会回调 Panel；因此不能在 Panel 的
            # 事件端点种子和 Daphne 就绪前发送直连 Gateway start。
            direct_start_request = {
                "command": {
                    "request_id": command.request_id,
                    "idempotency_key": command.idempotency_key,
                    "lease": command.lease.to_dict(),
                    "spec": command.spec.to_dict(),
                    "spec_sha256": command.spec_sha256,
                },
                "route": route,
                "secret_values_base64": {
                    "plugin-secret://training-workspace/workspace-capability": base64.b64encode(
                        os.urandom(48)
                    ).decode("ascii"),
                    "plugin-secret://training-workspace/workspace-inference-capability": base64.b64encode(
                        # The production image always requires the scoped
                        # capability file.  This direct E2E has no enabled
                        # provider catalog, so it exercises the ordinary
                        # no-model startup branch without exposing an API key.
                        b"a" * 43
                    ).decode("ascii"),
                    "plugin-secret://training-workspace/workspace-git-key": base64.b64encode(
                        b"unused-direct-e2e-private-key\n"
                    ).decode("ascii"),
                    "plugin-secret://training-workspace/workspace-git-known-hosts": base64.b64encode(
                        (
                            b"git.example.test ssh-ed25519 "
                            b"AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
                        )
                    ).decode("ascii"),
                },
                "observability": {
                    "startup_phases": [
                        {"phase": "placement", "duration_seconds": 0.0},
                        {"phase": "lease", "duration_seconds": 0.0},
                    ],
                    "cache": [],
                    "panel_elapsed_seconds": 0.0,
                },
            }

        panel_environment = (
            "-e",
            "DJANGO_SETTINGS_MODULE=workspace_panel_settings",
            "-e",
            ("PYTHONPATH=/app/src/plugins/training/training-workspace/tests/e2e:/app"),
            "-e",
            "DEBUG=True",
            "-e",
            "WORKSPACE_RUNTIME_PORTABLE_E2E=1",
            "-e",
            "SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP=1",
            "-e",
            "TENON_FORCE_SQLITE=True",
            "-e",
            "SM_E2E_SQLITE_PATH=/runtime-db/panel.sqlite3",
            "-e",
            "SKIP_READY_DB_ACCESS=1",
            "-e",
            "TENON_WORKER_MODE=disabled",
            "-e",
            "DJANGO_SECRET_KEY=workspace-panel-browser-e2e-django-secret",
            "-e",
            "JWT_SECRET_KEY=workspace-panel-browser-e2e-jwt-secret",
            "-e",
            "PLUGIN_SECRET_MASTER_KEY=MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
            "-e",
            "RUNTIME_TICKET_KEY_ID=runtime-e2e-key",
            "-e",
            "RUNTIME_TICKET_PRIVATE_KEY_FILE=/run/secrets/runtime_ticket_private_key",
            "-e",
            "TRUSTED_INGRESS_SECRET_FILE=/run/secrets/trusted_ingress_secret",
            "-e",
            f"SM_E2E_PROJECT_ID={project_id}",
            "-e",
            f"SM_E2E_POOL_ID={pool_id}",
            "-e",
            f"SM_E2E_HOST_ID={host_id}",
            "-e",
            f"SM_E2E_HOST_INSTANCE_ID={host_instance_id}",
            "-e",
            "SM_E2E_USER_ID=501",
            "-e",
            f"SM_E2E_USERNAME={panel_username}",
            "-e",
            f"SM_E2E_PASSWORD={panel_password}",
            "-e",
            f"SM_E2E_IMAGE_DIGEST={image_digest}",
            "-e",
            f"SM_E2E_AGENT_DIGEST={agent_digest}",
            "-e",
            "SM_E2E_AGENT_CERTIFICATE_SHA256=" + agent_certificate_fingerprint,
            "-e",
            "SM_E2E_AGENT_CERTIFICATE_SERIAL=" + agent_certificate_serial,
            "-e",
            f"SM_E2E_RUNTIME_UID={os.getuid()}",
            "-e",
            f"SM_E2E_RUNTIME_GID={os.getgid()}",
            "-e",
            "SM_E2E_PANEL_CA_FILE=/run/e2e/panel-ca.pem",
        )
        if use_panel_create_start:
            scm_provider_settings = {
                "public_url": public_origin,
                "panel_public_url": public_origin,
                "public_url_style": "base_path",
                "public_base_path": _GITEA_PUBLIC_BASE_PATH,
                "oauth_callback_url": (
                    f"{public_origin}/api/plugins/{scm_provider_id}/oauth/callback"
                ),
                "webhook_callback_url": (
                    f"{public_origin}/api/plugins/{scm_provider_id}/webhooks/repository"
                ),
                "ssh_domain": gitea_ssh_domain,
                "ssh_known_hosts": gitea_ssh_known_hosts,
            }
            panel_environment += (
                "-e",
                "REDIS_URL=redis://redis:6379/0",
                "-e",
                f"RUNTIME_GATEWAY_CONTROL_URL=http://{gateway_name}:8080",
                "-e",
                "RUNTIME_CONTROL_SECRET_FILE=/run/secrets/runtime_control_hmac",
                "-e",
                f"SM_E2E_TEMPLATE_ID={template_id}",
                "-e",
                f"SM_E2E_PANEL_ORIGIN={public_origin}",
                "-e",
                f"SM_E2E_WORKSPACE_PUBLIC_ORIGIN={workspace_base_origin}",
                "-e",
                f"WORKSPACE_GATEWAY_WORKSPACE_ORIGIN={workspace_base_origin}",
                "-e",
                f"WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE={_WORKSPACE_PUBLIC_URL_STYLE}",
                "-e",
                f"WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH={_WORKSPACE_PUBLIC_BASE_PATH}",
                "-e",
                f"SM_E2E_PANEL_HOST={public_host}",
                "-e",
                f"SM_E2E_PANEL_PORT={default_port if use_preview else public_port}",
                "-e",
                f"SM_E2E_PREVIEW_ONLY={1 if use_preview else 0}",
                "-e",
                f"SM_E2E_PREVIEW_EXPECT_REFUSAL={1 if use_preview and agent_execution_mode == 'portable' else 0}",
                "-e",
                f"SM_E2E_RUNTIME_ARCH={image_value['Architecture'] if use_preview else 'x86_64'}",
                "-e",
                f"SM_E2E_GITEA_SERVICE_TOKEN={gitea_service_token}",
                "-e",
                f"SM_E2E_GITEA_SERVICE_TOKEN_ID={gitea_service_token_id}",
                "-e",
                f"SM_E2E_SCM_PROVIDER_ID={scm_provider_id}",
                "-e",
                "SM_E2E_SCM_PROVIDER_SETTINGS_JSON="
                + json.dumps(scm_provider_settings, separators=(",", ":")),
            )
        else:
            if command is None:
                raise RuntimeError("direct Runtime command was not prepared")
            panel_environment += (
                "-e",
                f"SM_E2E_WORKSPACE_ID={workspace_id}",
                "-e",
                f"SM_E2E_PLACEMENT_ID={placement_id}",
                "-e",
                f"SM_E2E_LEASE_ID={lease_id}",
                "-e",
                f"SM_E2E_SPEC_SHA256={command.spec_sha256}",
            )
        panel_ca_path = (
            certificate_path if certificate_path is not None else secret_dir / "ca.pem"
        )
        panel_mounts = (
            "--mount",
            f"type=bind,src={ROOT},dst=/app",
            "--mount",
            f"type=volume,src={panel_database_state},dst=/runtime-db",
            "--mount",
            f"type=bind,src={panel_data},dst=/app/data",
            "--mount",
            (
                f"type=bind,src={panel_training_core_root},"
                "dst=/app/src/plugins/training/training-core"
            ),
            "--mount",
            (
                f"type=bind,src={secret_dir / 'ticket-private-key.pem'},"
                "dst=/run/secrets/runtime_ticket_private_key,readonly"
            ),
            "--mount",
            (
                f"type=bind,src={secret_dir / 'control-hmac'},"
                "dst=/run/secrets/runtime_control_hmac,readonly"
            ),
            "--mount",
            (
                f"type=bind,src={secret_dir / 'ingress-proxy-secret'},"
                "dst=/run/secrets/trusted_ingress_secret,readonly"
            ),
            "--mount",
            (f"type=bind,src={panel_ca_path},dst=/run/e2e/panel-ca.pem,readonly"),
        )
        # This test must now rehearse the same explicit host grant cutover as
        # the coordinated release. The operator-supplied file is for this
        # disposable database only; neither fixture nor plugin invents grants.
        policy_path = Path(os.environ["TENON_E2E_HOST_POLICY_FILE"]).resolve(strict=True)
        policy_sha = os.environ["TENON_E2E_HOST_POLICY_SHA256"]
        release_sha = os.environ["TENON_E2E_HOST_POLICY_RELEASE_SHA256"]
        installation_id = os.environ["TENON_E2E_HOST_POLICY_INSTALLATION_ID"]
        policy_raw = policy_path.read_bytes()
        assert hashlib.sha256(policy_raw).hexdigest() == policy_sha
        policy_doc = json.loads(policy_raw)
        assert policy_doc["release_sha256"] == release_sha
        assert policy_doc["installation_id"] == installation_id
        assert policy_path.stat().st_mode & 0o022 == 0
        panel_mounts += (
            "--mount", f"type=bind,src={policy_path},dst=/run/e2e/host-policy.json,readonly",
        )
        _docker(
            "run", "--rm", "--network", network, *panel_mounts, *panel_environment,
            "--entrypoint", "python", PANEL_IMAGE, "manage.py", "migrate", "--noinput",
            timeout=600,
        )
        _docker(
            "run", "--rm", "--network", network, *panel_mounts, *panel_environment,
            "--entrypoint", "python", PANEL_IMAGE, "manage.py", "install_host_grant_policy",
            "--apply", "--policy-file", "/run/e2e/host-policy.json",
            "--expected-policy-sha256", policy_sha, "--expected-release-sha256", release_sha,
            timeout=120,
        )
        panel_environment += (
            "-e", "TENON_HOST_GRANT_POLICY_REQUIRED=1",
            "-e", f"TENON_HOST_GRANT_POLICY_INSTALLATION_ID={installation_id}",
            "-e", f"TENON_HOST_GRANT_POLICY_SHA256={policy_sha}",
            "-e", f"TENON_HOST_GRANT_POLICY_RELEASE_SHA256={release_sha}",
        )
        _docker(
            "run",
            "--rm",
            "--network",
            network,
            *panel_mounts,
            *panel_environment,
            PANEL_IMAGE,
            "sh",
            "/app/scripts/docker-entrypoint.sh",
            "python",
            "-m",
            seed_module,
            timeout=600,
        )
        _docker(
            "run",
            "-d",
            "--name",
            panel,
            "--network",
            network,
            "--network-alias",
            panel_name,
            *panel_mounts,
            *panel_environment,
            PANEL_IMAGE,
            "daphne",
            "-b",
            "0.0.0.0",
            "-p",
            "8000",
            "Tenon.asgi:application",
        )
        panel_started = True
        # Nginx is intentionally started before Panel so the public listener is
        # available during the rest of the fixture setup.  Re-resolve the
        # variable upstream after Panel joins the Docker network; otherwise the
        # Docker Desktop resolver can retain the pre-creation address and turn
        # a healthy Panel into a public 502.
        _docker("exec", nginx, "nginx", "-s", "reload")
        _wait_until(
            lambda: (
                _public_status(
                    public_port,
                    "/api/auth/status",
                    host=public_netloc,
                    scheme=public_scheme,
                )
                in {200, 401, 403}
            ),
            timeout=180,
            label="Panel HTTP through Nginx",
        )
        _wait_for_panel_cache_backend(
            panel,
            label="Panel cache backend readiness",
        )

        def refresh_public_panel_ingress(*, label: str) -> None:
            """验证经稳定入口的 Panel 已恢复，无副作用地等待动态 DNS 收敛。

            Redis 恢复和浏览器交接都不会替换 Panel 容器；重启 Nginx 既不会改善
            `$panel_backend` 的 `valid=1s` 动态解析，还会短暂摘掉用户正在使用的
            稳定 80/443 入口并放大 WebSocket 重连。只有 Panel 实例实际替换时，才
            应显式重载入口代理。
            """
            _wait_until(
                lambda: (
                    _public_status(
                        public_port,
                        "/api/auth/status",
                        host=public_netloc,
                        scheme=public_scheme,
                    )
                    in {200, 401, 403}
                ),
                timeout=180,
                label=label,
            )

        start_agent_tunnel()
        if not use_panel_create_start:
            if direct_start_request is None or workspace_id is None:
                raise RuntimeError("direct Runtime start request is unavailable")
            gateway_client.start(direct_start_request)
            started = True
            runtime_container = _docker(
                "ps",
                "-q",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
                "--filter",
                "label=sm.workspace.managed=true",
            )
            assert len(runtime_container.splitlines()) == 1
            assert (
                _docker(
                    "inspect", runtime_container, "--format", "{{.State.Health.Status}}"
                )
                == "healthy"
            )
            _docker(
                "exec",
                runtime_container,
                "sh",
                "-ec",
                "printf '%s\\n' '# Gateway Runtime Browser E2E' "
                "> /workspace/project/README.md",
            )
        if use_panel_create_start:
            expected_settings = {
                f"plugin.{scm_provider_id}.{key}": value
                for key, value in scm_provider_settings.items()
            }
            settings_keys = list(expected_settings)
            settings_output = _docker(
                "exec",
                panel,
                "python",
                "-c",
                (
                    "import django,json; django.setup(); "
                    "from src.apps.setting.models import Settings; "
                    f"keys={settings_keys!r}; "
                    "print(json.dumps(dict(Settings.objects.filter("
                    "key__in=keys).values_list('key','value'))))"
                ),
            )
            settings_dump = json.loads(settings_output.splitlines()[-1])
            if settings_dump != expected_settings:
                raise RuntimeError(
                    f"Panel SCM Provider settings differ: {settings_dump}"
                )

        if use_panel_create_start:
            _docker(
                "run",
                "-d",
                "--name",
                worker,
                "--network",
                network,
                *panel_mounts,
                *panel_environment,
                PANEL_IMAGE,
                "python",
                "manage.py",
                "run_worker",
                "--queue",
                "default,plugin-scheduler,workspace-renewals,workspace-previews",
                "--poll-timeout",
                "1",
            )
            worker_started = True

            def worker_is_running() -> bool:
                state = _docker(
                    "inspect",
                    worker,
                    "--format",
                    "{{.State.Running}}",
                    check=False,
                )
                return state == "true"

            def worker_is_ready() -> bool:
                """等待当前Worker进程实际开始消费。"""
                return all(_container_boot_is_ready(worker, f"Worker started on queue: {queue}")
                           for queue in ("default", "plugin-scheduler", "workspace-renewals", "workspace-previews"))

            _wait_until(
                worker_is_running,
                timeout=60,
                label="standalone Workspace worker",
            )
            _wait_until(
                worker_is_ready,
                timeout=180,
                label="standalone Workspace worker readiness",
            )

        if use_panel_create_start:
            key_status, key_payload, _key_headers = _public_json(
                public_port,
                "/api/auth/public-key",
                host=public_netloc,
                scheme=public_scheme,
            )
            key_data = key_payload.get("data")
            if key_status != 200 or key_payload.get("status") != 1 or not isinstance(key_data, dict):
                raise RuntimeError(f"Panel login key unavailable: HTTP {key_status}")
            if not isinstance(key_data.get("public_key"), str):
                raise RuntimeError("Panel login key response is invalid")
            login_status, login_payload, _login_headers = _public_json(
                public_port,
                "/api/auth/login",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body=encrypted_login_body(panel_username, panel_password, key_data),
            )
            login_data = login_payload.get("data")
            if login_status != 200 or login_payload.get("status") != 1 or not isinstance(login_data, dict):
                raise RuntimeError(f"Panel login failed: HTTP {login_status}")
            panel_access_token = str(login_data.get("access") or "")
            if len(panel_access_token.split(".")) != 3:
                raise RuntimeError("Panel login did not return an access JWT")
            authorization = {"Authorization": f"Bearer {panel_access_token}"}
            if use_preview:
                # This API-only fixture uses the actual local image, metadata
                # seeded as trusted *test* artifact, and real host/gateway/agent.
                from .preview_acceptance import accept_preview
                accept_preview(
                    panel=panel, worker=worker, public_port=public_port,
                    public_netloc=public_netloc, public_scheme=public_scheme,
                    data_port=data_port, template_id=template_id,
                    authorization=authorization, docker=_docker,
                    public_json=_public_json, wait_until=_wait_until,
                    cleanup_ids=inventory_workspace_ids, image_digest=image_digest,
                    expect_hard_refusal=agent_execution_mode == "portable",
                )
                return
            api_prefix = f"/api/plugins/training-workspace/projects/{project_id}"
            inference_api_prefix = "/api/plugins/training-workspace/inference"
            # 由管理员通过真实 Panel API 配置公司的统一模型目录与平台密钥
            # 池。运行时只能获得指向同网络 Broker 的短期 capability，不能
            # 获得任何平台或用户 API Key。
            provider_spec = {
                "name": f"enterprise-openai-{suffix}",
                "protocol": "openai_chat",
                "base_url": "https://api.openai.com/v1",
                "egress_policy": "enterprise-openai",
                "timeout_seconds": 30,
                "max_concurrency": 4,
                "max_request_bytes": 4 * 1024 * 1024,
                "max_response_bytes": 8 * 1024 * 1024,
                "max_stream_seconds": 900,
                "models": ["gpt-4.1-mini"],
            }
            provider_status, provider_payload, _provider_headers = _public_json(
                public_port,
                f"{inference_api_prefix}/providers",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body={
                    "provider": provider_spec,
                    "idempotency_key": f"enterprise-provider-{suffix}",
                },
                headers=authorization,
            )
            provider_data = provider_payload.get("data")
            if provider_status != 201 or not isinstance(provider_data, dict):
                raise RuntimeError(
                    f"administrator inference provider creation failed: {provider_status} {provider_payload}"
                )
            inference_provider_id = str(provider_data.get("id") or "")
            provider_version = provider_data.get("version")
            if (
                str(uuid.UUID(inference_provider_id)) != inference_provider_id
                or type(provider_version) is not int
                or provider_version < 1
            ):
                raise RuntimeError("administrator inference provider response is invalid")
            active_status, active_payload, _active_headers = _public_json(
                public_port,
                f"{inference_api_prefix}/providers/{inference_provider_id}",
                host=public_netloc,
                scheme=public_scheme,
                method="PUT",
                body={
                    "provider": provider_spec,
                    "state": "active",
                    "expected_version": provider_version,
                },
                headers=authorization,
            )
            active_data = active_payload.get("data")
            if (
                active_status != 200
                or not isinstance(active_data, dict)
                or active_data.get("state") != "active"
            ):
                raise RuntimeError(
                    f"administrator inference provider activation failed: {active_status} {active_payload}"
                )
            credential_status, credential_payload, _credential_headers = _public_json(
                public_port,
                f"{inference_api_prefix}/platform-credentials",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body={
                    "provider_id": inference_provider_id,
                    "api_key": f"e2e-platform-{suffix}",
                    "idempotency_key": f"enterprise-platform-key-{suffix}",
                },
                headers=authorization,
            )
            credential_data = credential_payload.get("data")
            if (
                credential_status != 201
                or not isinstance(credential_data, dict)
                or "secret_ref" in credential_data
            ):
                raise RuntimeError(
                    f"administrator platform credential creation failed: {credential_status} {credential_payload}"
                )
            platform_credential_id = str(credential_data.get("id") or "")
            if str(uuid.UUID(platform_credential_id)) != platform_credential_id:
                raise RuntimeError("administrator platform credential response is invalid")
            pool_status, pool_payload, _pool_headers = _public_json(
                public_port,
                f"{inference_api_prefix}/pool-members",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body={
                    "provider_id": inference_provider_id,
                    "credential_id": platform_credential_id,
                    "priority": 0,
                    "max_concurrency": 4,
                    "rpm_limit": 120,
                    "tpm_limit": 100000,
                    "idempotency_key": f"enterprise-platform-pool-{suffix}",
                },
                headers=authorization,
            )
            if pool_status != 201 or not isinstance(pool_payload.get("data"), dict):
                raise RuntimeError(
                    f"administrator platform credential pool creation failed: {pool_status} {pool_payload}"
                )
            pools_status, pools_payload, _pool_headers = _public_json(
                public_port,
                f"{api_prefix}/runtime-pools",
                host=public_netloc,
                scheme=public_scheme,
                headers=authorization,
            )
            pools_data = pools_payload.get("data")
            pools = pools_data.get("items") if isinstance(pools_data, dict) else None
            if (
                pools_status != 200
                or not isinstance(pools, list)
                or not any(
                    str(item.get("id")) == pool_id
                    for item in pools
                    if isinstance(item, dict)
                )
            ):
                raise RuntimeError(
                    f"Runtime Pool catalog differs: {pools_status} {pools_payload}"
                )

            # The per-project template route was retired when environment policy
            # became global. Verify the exact trusted legacy image through the
            # supported administrator environment API instead.
            templates_status, templates_payload, _template_headers = _public_json(
                public_port,
                "/api/plugins/training-workspace/admin/environment/draft",
                host=public_netloc,
                scheme=public_scheme,
                headers=authorization,
            )
            templates_data = templates_payload.get("data")
            migration = templates_data.get("legacy_migration") if isinstance(templates_data, dict) else None
            candidates = migration.get("candidates") if isinstance(migration, dict) else None
            if (
                templates_status != 200
                or not isinstance(candidates, list)
                or not any(
                    item.get("artifact_id") == template_id and item.get("image_digest") == image_digest
                    for choice in candidates if isinstance(choice, dict)
                    for item in choice.get("artifacts", []) if isinstance(item, dict)
                )
            ):
                raise RuntimeError(
                    "Runtime environment catalog differs: "
                    f"{templates_status} {templates_payload}"
                )

            _docker("stop", redis)
            rejected_status, rejected_payload, _rejected_headers = _public_json(
                public_port,
                f"{api_prefix}/workspaces",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body={
                    "name": "redis-outage-create",
                    "runtime_pool_id": pool_id,
                    "repository_name": f"redis-outage-{suffix}",
                    "idempotency_key": f"redis-outage-create-{suffix}",
                },
                headers=authorization,
            )
            if rejected_status not in {409, 503} or rejected_payload.get("status") != 0:
                raise RuntimeError(
                    f"Workspace create did not fail closed during Redis outage: "
                    f"{rejected_status} {rejected_payload}"
                )
            _docker("start", redis)
            _wait_until(
                lambda: (
                    _docker("exec", redis, "redis-cli", "ping", check=False) == "PONG"
                ),
                timeout=30,
                label="Redis recovery before Workspace create",
            )
            _wait_for_panel_cache_backend(
                panel,
                label="Panel cache backend after Redis recovery",
            )

            _docker(
                "run", "-d", "--name", scheduler, "--network", network,
                *panel_mounts, *panel_environment, PANEL_IMAGE,
                "python", "manage.py", "run_scheduler",
            )
            scheduler_started = True

            def scheduler_is_ready() -> bool:
                return _container_boot_is_ready(scheduler, "[SchedulerPortAdapter] 调度器已持单实例锁启动")

            _wait_until(scheduler_is_ready, timeout=180, label="standalone Workspace scheduler readiness")

            # The fixture seeds the project directly, so it does not emit the
            # normal project-created outbox event. Queue the actual production
            # backfill worker once rather than waiting its five-minute interval.
            _docker("exec", panel, "python", "-c", (
                "import django; django.setup(); "
                "from src.apps.workers.task_queue import TaskQueue; "
                "TaskQueue.enqueue('plugin-scheduler', 'training_core.managed_repository_backfill', {})"
            ))
            selected_repository_id = ""

            def project_repository_is_ready() -> bool:
                """等待项目自动开通仓库并完成成员同步。"""
                nonlocal selected_repository_id
                status, payload, _headers = _public_json(
                    public_port,
                    f"/api/plugins/training-core/code-repositories?project_id={project_id}",
                    host=public_netloc,
                    scheme=public_scheme,
                    headers=authorization,
                )
                data = payload.get("data")
                repositories = data.get("list") if isinstance(data, dict) else None
                if status != 200 or payload.get("status") != 1 or not isinstance(repositories, list):
                    raise _FatalWaitError(f"Project repository status failed: HTTP {status}")
                if not repositories:
                    return False
                if len(repositories) != 1 or repositories[0].get("project_id") != project_id:
                    raise _FatalWaitError("Project repository scope is invalid")
                repository = repositories[0]
                if repository.get("status") != "active":
                    return False
                selected_repository_id = str(uuid.UUID(repository["id"]))
                return True

            _wait_until(project_repository_is_ready, timeout=480, label="project repository and membership provisioning")
            create_status, create_payload, _create_headers = _public_json(
                public_port,
                f"{api_prefix}/editor",
                host=public_netloc,
                scheme=public_scheme,
                method="POST",
                body={"repository_id": selected_repository_id},
                headers=authorization,
            )
            create_data = create_payload.get("data")
            created_workspace = (
                create_data.get("workspace") if isinstance(create_data, dict) else None
            )
            if create_status != 201 or not isinstance(created_workspace, dict):
                raise RuntimeError(
                    f"Workspace create failed: {create_status} {create_payload}"
                )
            # Fresh private-editor creation binds the full immutable repository
            # and lineage generation, not the legacy owner-only name.
            repository_component = base64.urlsafe_b64encode(uuid.UUID(selected_repository_id).bytes).decode("ascii").rstrip("=")
            first_generation = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"training-workspace/private-editor/v2/{project_id}/501/{selected_repository_id}/initial",
            )
            generation_component = base64.urlsafe_b64encode(first_generation.bytes).decode("ascii").rstrip("=")
            expected_workspace_name = f"private-editor-501-v2-{repository_component}-{generation_component}"
            if created_workspace.get("name") != expected_workspace_name:
                raise RuntimeError("Private editor identity differs from the current user, repository or lineage")
            workspace_id = str(created_workspace.get("id") or "")
            if str(uuid.UUID(workspace_id)) != workspace_id:
                raise RuntimeError("Workspace create returned a non-canonical id")
            if use_stopped_inventory:
                inventory_workspace_ids.append(workspace_id)
            workspace_path = f"{api_prefix}/workspaces/{workspace_id}"
            latest_workspace: dict[str, object] = dict(created_workspace)
            created_version = int(created_workspace.get("version") or 0)
            if created_version < 1:
                raise RuntimeError(
                    f"created Workspace version is invalid: {created_workspace}"
                )

            def workspace_id_reaches(
                candidate_workspace_id: str,
                latest: dict[str, object],
                target: str,
            ) -> bool:
                if not worker_is_running():
                    raise RuntimeError("standalone Workspace worker exited")
                status, payload, _headers = _public_json(
                    public_port,
                    f"{api_prefix}/workspaces/{candidate_workspace_id}",
                    host=public_netloc,
                    scheme=public_scheme,
                    headers=authorization,
                )
                data = payload.get("data")
                if status != 200 or not isinstance(data, dict):
                    raise RuntimeError(f"Workspace detail failed: {status} {payload}")
                latest.clear()
                latest.update(data)
                if data.get("state") == "failed":
                    failure_detail: dict[str, object] = {"workspace": data}
                    try:
                        operations_status, operations_payload, _operations_headers = _public_json(
                            public_port,
                            f"{workspace_path}/operations?limit=20",
                            host=public_netloc,
                            scheme=public_scheme,
                            headers=authorization,
                        )
                        failure_detail["operations_status"] = operations_status
                        failure_detail["operations"] = operations_payload.get("data")
                    except Exception as error:  # pragma: no cover - diagnostic retention
                        failure_detail["operations_error"] = (
                            f"{type(error).__name__}: {error}"
                        )
                    raise _FatalWaitError(
                        f"Workspace entered failed state while waiting for {target}: "
                        f"{failure_detail}"
                    )
                return data.get("state") == target

            def workspace_reaches(target: str) -> bool:
                return workspace_id_reaches(
                    workspace_id,
                    latest_workspace,
                    target,
                )

            _wait_until(
                lambda: workspace_reaches("stopped"),
                timeout=180,
                label="Workspace repository provisioning",
            )
            provisioned_version = int(latest_workspace.get("version") or 0)
            if provisioned_version != created_version + 1:
                raise RuntimeError(
                    f"provisioned Workspace version differs: {latest_workspace}"
                )

            repository_binding_probe = _repository_binding_probe_command(
                scm_provider_id=scm_provider_id,
                project_id=project_id,
            )
            repository_binding_probe_result = ""

            def repository_binding_is_ready() -> bool:
                nonlocal repository_binding_probe_result
                repository_binding_probe_result = _docker(
                    "exec",
                    panel,
                    "python",
                    "-c",
                    repository_binding_probe,
                    check=False,
                )
                lines = repository_binding_probe_result.splitlines()
                if not lines:
                    return False
                try:
                    bindings = json.loads(lines[-1])
                except json.JSONDecodeError:
                    return False
                return isinstance(bindings, list) and bool(bindings)

            try:
                _wait_until(
                    repository_binding_is_ready,
                    timeout=60,
                    label="Workspace repository binding persistence",
                )
            except TimeoutError as error:
                raise TimeoutError(
                    "Workspace repository binding did not persist: "
                    f"{repository_binding_probe_result!r}"
                ) from error

            redis_outage_requests = (
                (
                    "resize",
                    f"{workspace_path}/resize",
                    {
                        "expected_version": provisioned_version,
                        "idempotency_key": f"redis-outage-resize-{suffix}",
                        "disk_bytes": int(latest_workspace["disk_quota_bytes"]) + 1024**3,
                        "disk_inodes": 262_144,
                        "reason": "r39 redis outage",
                    },
                ),
                (
                    "start",
                    f"{workspace_path}/start",
                    {
                        "expected_version": provisioned_version,
                        "operation_id": str(uuid.uuid4()),
                        "idempotency_key": f"redis-outage-start-{suffix}",
                    },
                ),
            )
            _docker("stop", redis)
            for action, path, body in redis_outage_requests:
                rejected_status, rejected_payload, _rejected_headers = _public_json(
                    public_port,
                    path,
                    host=public_netloc,
                    scheme=public_scheme,
                    method="POST",
                    body=body,
                    headers=authorization,
                )
                if (
                    rejected_status not in {409, 503}
                    or rejected_payload.get("status") != 0
                ):
                    raise RuntimeError(
                        f"Workspace {action} did not fail closed during Redis outage: "
                        f"{rejected_status} {rejected_payload}"
                    )
            _docker("start", redis)
            _wait_until(
                lambda: (
                    _docker("exec", redis, "redis-cli", "ping", check=False)
                    == "PONG"
                ),
                timeout=30,
                label="Redis recovery after Workspace mutation rejection",
            )
            _wait_for_panel_cache_backend(
                panel,
                label="Panel cache backend after Redis mutation recovery",
            )
            refresh_public_panel_ingress(
                label="Panel HTTP through refreshed Nginx after Redis recovery",
            )
            if not workspace_reaches("stopped"):
                raise RuntimeError("Workspace state was lost during Redis outage")
            if int(latest_workspace.get("version") or 0) != provisioned_version:
                raise RuntimeError(
                    "Redis outage mutated rejected Workspace request: "
                    f"{latest_workspace}"
                )

            _docker("restart", scheduler)
            _wait_until(
                scheduler_is_ready,
                timeout=180,
                label="standalone Workspace scheduler readiness",
            )

            if use_stopped_inventory:
                for index in range(2, 11):
                    if index in {5, 9}:
                        # A repository create performs several Gitea API calls. Keep the
                        # real E2E inside the plugin host's fixed 30 calls / 10s egress
                        # window instead of weakening or bypassing that security limit.
                        time.sleep(11)
                    inventory_status, inventory_payload, _inventory_headers = (
                        _public_json(
                            public_port,
                            f"{api_prefix}/workspaces",
                            host=public_netloc,
                            scheme=public_scheme,
                            method="POST",
                            body={
                                "name": f"stopped-inventory-{index:02d}",
                                "runtime_pool_id": pool_id,
                                "repository_name": (
                                    f"workspace-inventory-{suffix}-{index:02d}"
                                ),
                                "idempotency_key": (
                                    f"workspace-inventory-create-{suffix}-{index:02d}"
                                ),
                            },
                            headers=authorization,
                        )
                    )
                    inventory_data = inventory_payload.get("data")
                    inventory_workspace = (
                        inventory_data.get("workspace")
                        if isinstance(inventory_data, dict)
                        else None
                    )
                    if inventory_status != 201 or not isinstance(
                        inventory_workspace,
                        dict,
                    ):
                        raise RuntimeError(
                            "stopped inventory Workspace create failed: "
                            f"{inventory_status} {inventory_payload}"
                        )
                    inventory_workspace_id = str(inventory_workspace.get("id") or "")
                    if str(uuid.UUID(inventory_workspace_id)) != inventory_workspace_id:
                        raise RuntimeError(
                            "stopped inventory create returned a non-canonical id"
                        )
                    inventory_workspace_ids.append(inventory_workspace_id)
                    latest_inventory_workspace = dict(inventory_workspace)
                    inventory_created_version = int(
                        inventory_workspace.get("version") or 0
                    )
                    if inventory_created_version < 1:
                        raise RuntimeError(
                            "stopped inventory create returned an invalid version: "
                            f"{inventory_workspace}"
                        )
                    _wait_until(
                        lambda candidate=inventory_workspace_id, latest=latest_inventory_workspace: (
                            workspace_id_reaches(candidate, latest, "stopped")
                        ),
                        timeout=180,
                        label=f"stopped inventory Workspace {index} provisioning",
                    )
                    if int(
                        latest_inventory_workspace.get("version") or 0
                    ) != inventory_created_version + 1:
                        raise RuntimeError(
                            "stopped inventory Workspace version differs: "
                            f"{latest_inventory_workspace}"
                        )

                overflow_status, overflow_payload, _overflow_headers = _public_json(
                    public_port,
                    f"{api_prefix}/workspaces",
                    host=public_netloc,
                    scheme=public_scheme,
                    method="POST",
                    body={
                        "name": "stopped-inventory-overflow",
                        "runtime_pool_id": pool_id,
                        "repository_name": f"workspace-inventory-{suffix}-overflow",
                        "idempotency_key": f"workspace-inventory-overflow-{suffix}",
                    },
                    headers=authorization,
                )
                if (
                    overflow_status != 409
                    or overflow_payload.get("code") != "training_workspace.conflict"
                ):
                    raise RuntimeError(
                        "eleventh retained Workspace was not rejected: "
                        f"{overflow_status} {overflow_payload}"
                    )
                for candidate_workspace_id in inventory_workspace_ids:
                    if _docker(
                        "ps",
                        "-aq",
                        "--filter",
                        f"label=sm.workspace.id={candidate_workspace_id}",
                    ):
                        raise RuntimeError(
                            "stopped Workspace unexpectedly owns a Runtime container: "
                            f"{candidate_workspace_id}"
                        )

            if use_codex_browser:
                gitea_url = f"{public_origin}{_GITEA_PUBLIC_BASE_PATH}/{project_id}/gitea"
                project_path = f"{_GITEA_PUBLIC_BASE_PATH}/{project_id}/gitea"

                def gitea_sso_exchange_seen() -> bool:
                    nginx_logs = _docker_logs(nginx)
                    # 基于路径的 Gitea 入口可以经过两条等价的无感 SSO
                    # 路径：旧入口会访问 ``/_panel_sso``，而当前同源 Launcher
                    # 直接请求插件的 ticket exchange。两者都必须同时伴随本
                    # 项目的 Gitea 请求；绝不能把仅仅打开登录页视为通过。
                    exchange_paths = (
                        "/_panel_sso",
                        f"/api/plugins/{scm_provider_id}/sso/exchange",
                    )
                    return project_path in nginx_logs and any(
                        path in nginx_logs for path in exchange_paths
                    )

                wait_for_codex_browser(
                    "gitea",
                        {
                            "origin": public_origin,
                            "gitea_url": gitea_url,
                            "workspace_id": workspace_id,
                            "project_id": project_id,
                            # This context file is created with mode 0600 inside
                            # the explicit local browser handoff directory.  The
                            # Panel account is generated per E2E run, so without
                            # these credentials a real browser cannot reach the
                            # Gitea SSO endpoint and this phase only times out.
                            "panel_username": panel_username,
                            "panel_password": panel_password,
                            "browser_task": (
                                "通过 gitea_url 打开 Gitea；若跳转到 Panel 登录页，"
                                "使用 panel_username/panel_password 真实登录，随后"
                                "继续到 Gitea。不要在 Gitea 手动确认 OAuth 授权。"
                            ),
                        },
                        gitea_sso_exchange_seen,
                    )

            # The browser Gitea SSO phase and normal storage-control work can
            # overlap with this direct start request.  Read immediately before
            # the mutation and recover exactly one observed optimistic-lock
            # conflict with a fresh operation/idempotency key.  This does not
            # hide a persistent conflict: a second 409 remains an E2E failure.
            def read_stopped_workspace() -> dict[str, object]:
                _wait_until(
                    lambda: workspace_reaches("stopped"),
                    timeout=30,
                    label="refresh Workspace version after browser Gitea SSO",
                )
                return dict(latest_workspace)

            def submit_start(version: int, attempt: int) -> tuple[int, dict[str, object]]:
                status, payload, _start_headers = _public_json(
                    public_port,
                    f"{workspace_path}/start",
                    host=public_netloc,
                    scheme=public_scheme,
                    method="POST",
                    body={
                        "expected_version": version,
                        "operation_id": str(uuid.uuid4()),
                        "idempotency_key": f"workspace-start-{suffix}-{attempt + 1}",
                    },
                    headers=authorization,
                )
                return status, payload

            start_workspace, start_attempt = _submit_workspace_start_with_single_cas_retry(
                read_stopped_workspace,
                submit_start,
            )
            start_version = int(start_workspace.get("version") or 0)
            if use_stopped_inventory:
                second_workspace_id = inventory_workspace_ids[1]
                second_workspace: dict[str, object] = {}
                if not workspace_id_reaches(
                    second_workspace_id,
                    second_workspace,
                    "stopped",
                ):
                    raise RuntimeError(
                        "second inventory Workspace is not stopped before start"
                    )
                second_workspace_version = int(
                    second_workspace.get("version") or 0
                )
                if second_workspace_version < 1:
                    raise RuntimeError(
                        "second inventory Workspace version is invalid"
                    )
                second_start_status, second_start_payload, _second_start_headers = (
                    _public_json(
                        public_port,
                        f"{api_prefix}/workspaces/{second_workspace_id}/start",
                        host=public_netloc,
                        scheme=public_scheme,
                        method="POST",
                        body={
                            "expected_version": second_workspace_version,
                            "operation_id": str(uuid.uuid4()),
                            "idempotency_key": (
                                f"workspace-inventory-start-{suffix}-02"
                            ),
                        },
                        headers=authorization,
                    )
                )
                if (
                    second_start_status != 409
                    or second_start_payload.get("code") != "training_workspace.conflict"
                ):
                    raise RuntimeError(
                        "second concurrent Workspace start was not rejected: "
                        f"{second_start_status} {second_start_payload}"
                    )
            _wait_until(
                lambda: workspace_reaches("running"),
                timeout=180,
                label="Workspace Runtime API start",
            )
            # A successful new Runtime performs one lease-bound, append-only volume
            # measurement before it reports the container start.  The measurement is
            # deliberately a Workspace CAS update (see test_v3_runtime_events), so
            # the lifecycle transitions plus that measured fact advance the exposed
            # version four times.  Keep the exact assertion and prove that the extra
            # version is the expected storage fact rather than silently accepting an
            # unrelated concurrent mutation.
            if int(latest_workspace.get("version") or 0) != start_version + 4:
                raise RuntimeError(
                    f"running Workspace version differs: {latest_workspace}"
                )
            if (
                latest_workspace.get("storage_usage_generation") != 1
                or latest_workspace.get("storage_status") != "within_limit"
                or not isinstance(latest_workspace.get("storage_measured_at"), str)
            ):
                raise RuntimeError(
                    "running Workspace is missing its initial storage measurement: "
                    f"{latest_workspace}"
                )
            started = True

            def runtime_is_healthy() -> bool:
                containers = _docker(
                    "ps",
                    "-q",
                    "--filter",
                    f"label=sm.workspace.id={workspace_id}",
                    "--filter",
                    "label=sm.workspace.managed=true",
                ).splitlines()
                if len(containers) != 1:
                    return False
                return (
                    _docker(
                        "inspect",
                        containers[0],
                        "--format",
                        "{{.State.Health.Status}}",
                    )
                    == "healthy"
                )

            _wait_until(
                runtime_is_healthy,
                timeout=60,
                label="API-started code-server health",
            )
            runtime_container_ids = _docker(
                "ps",
                "-q",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
                "--filter",
                "label=sm.workspace.managed=true",
            ).splitlines()
            if len(runtime_container_ids) != 1:
                raise RuntimeError("healthy Workspace Runtime container is not unique")
            runtime_container = runtime_container_ids[0]
            for label, expected_name, expected_port in (
                ("sm.workspace.inference_broker=true", "inference Broker", 8181),
                ("sm.workspace.inference_egress_proxy=true", "inference egress proxy", 3128),
            ):
                sidecars = _docker(
                    "ps",
                    "-q",
                    "--filter",
                    f"label=sm.workspace.id={workspace_id}",
                    "--filter",
                    f"label={label}",
                ).splitlines()
                if len(sidecars) != 1:
                    raise RuntimeError(
                        f"Workspace {expected_name} sidecar is not running exactly once: {sidecars}"
                    )
                sidecar = sidecars[0]
                inherited_healthcheck = _docker(
                    "inspect",
                    sidecar,
                    "--format",
                    "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                )
                if inherited_healthcheck != "none":
                    raise RuntimeError(
                        f"Workspace {expected_name} inherited an invalid Runtime health check: "
                        f"{inherited_healthcheck}"
                    )
                sidecar_listen = _docker(
                    "exec",
                    sidecar,
                    "python3",
                    "-c",
                    (
                        "import socket; "
                        f"connection=socket.create_connection(('127.0.0.1',{expected_port}),2); "
                        "connection.close()"
                    ),
                    check=False,
                )
                if sidecar_listen != "":
                    raise RuntimeError(
                        f"Workspace {expected_name} does not listen on its bounded port"
                    )
            managed_model_configuration = _docker(
                "exec",
                runtime_container,
                "python3",
                "-c",
                (
                    "import pathlib; "
                    "path=pathlib.Path('/workspace/code-server/user-data/User/chatLanguageModels.json'); "
                    "print(path.read_text(encoding='utf-8') if path.exists() else '')"
                ),
            )
            if (
                '"name":"Tenon Workspace"' not in managed_model_configuration
                or '"vendor":"customendpoint"' not in managed_model_configuration
                or '"toolCalling":true' not in managed_model_configuration
                or "workspace-inference-capability" in managed_model_configuration
            ):
                raise RuntimeError(
                    "Workspace code-server Custom Endpoint configuration is invalid"
                )

            def runtime_binding_snapshot() -> tuple[int, str]:
                if workspace_id is None:
                    raise RuntimeError("Workspace id is unavailable for renewal verification")
                probe = (
                    "import json,re,sqlite3; "
                    "workspace_id=" + repr(workspace_id) + "; "
                    "workspace_database_id=workspace_id.replace('-', ''); "
                    "connection=sqlite3.connect('/runtime-db/panel.sqlite3'); "
                    "suffix='plugin_training_workspace_workspace_runtime_binding'; "
                    "tables=[name for (name,) in connection.execute("
                    "\"SELECT name FROM sqlite_master WHERE type='table'\") "
                    "if name == suffix or name.endswith('_' + suffix)]; "
                    "assert len(tables) == 1 and re.fullmatch(r'[A-Za-z0-9_]+', tables[0]), tables; "
                    "table=tables[0]; "
                    "row=connection.execute("
                    "'SELECT sync_version,runtime_state FROM \"' + table + '\" "
                    "WHERE workspace_id = ?', (workspace_database_id,)).fetchone(); "
                    "diagnostic=({'binding_table':table,'binding_rows':connection.execute("
                    "'SELECT workspace_id,sync_version,runtime_state FROM \"' + table + '\"'"
                    ").fetchall()} if row is None else None); "
                    "print(json.dumps(diagnostic)) if diagnostic is not None else None; "
                    "connection.close(); "
                    "assert row is not None and isinstance(row[0],int) and row[0] >= 1 and "
                    "isinstance(row[1],str); "
                    "print(json.dumps({'sync_version':row[0],'runtime_state':row[1]}))"
                )
                output = _docker("exec", panel, "python", "-c", probe)
                payload = json.loads(output.splitlines()[-1])
                version = payload.get("sync_version")
                state = payload.get("runtime_state")
                if type(version) is not int or version < 1 or not isinstance(state, str):
                    raise RuntimeError("Workspace Runtime binding sync version is invalid")
                return version, state

            def runtime_binding_sync_version() -> int:
                version, state = runtime_binding_snapshot()
                if state not in {"acquiring", "active"}:
                    raise RuntimeError(
                        "Workspace Runtime binding has no renewable lease state: "
                        f"{state}"
                    )
                return version

            if not use_codex_browser:
                _wait_until(
                    lambda: runtime_binding_snapshot()[1] in {"acquiring", "active"},
                    timeout=60,
                    label="Workspace Runtime renewable lease binding",
                )
                initial_binding_sync_version = runtime_binding_sync_version()
                _wait_until(
                    lambda: runtime_binding_sync_version() > initial_binding_sync_version,
                    timeout=90,
                    label="scheduled Workspace Runtime lease renewal",
                )
                _docker("restart", scheduler)
                _wait_until(
                    scheduler_is_ready,
                    timeout=180,
                    label="restarted Workspace scheduler readiness",
                )
                binding_sync_version_after_scheduler_restart = runtime_binding_sync_version()
                _wait_until(
                    lambda: (
                        runtime_binding_sync_version()
                        > binding_sync_version_after_scheduler_restart
                    ),
                    timeout=90,
                    label="scheduled Workspace Runtime lease renewal after scheduler restart",
                )
            if not use_codex_browser:
                project_root = runtime_root / workspace_id / "project"
                project_root.mkdir(parents=True, exist_ok=True)
                (project_root / "README.md").write_text(
                    "# Panel API Workspace Browser E2E\n",
                    encoding="utf-8",
                )
            if use_failure_recovery:
                persistence_marker = project_root / "failure-recovery-marker.txt"
                persistence_marker.write_text(
                    f"workspace={workspace_id}\n",
                    encoding="utf-8",
                )

                def assert_authoritative_ide_reachable(phase: str) -> None:
                    ticket_status, ticket_payload, ticket_headers = _public_json(
                        public_port,
                        f"{api_prefix}/editor/ide-ticket",
                        host=public_netloc,
                        scheme=public_scheme,
                        method="POST",
                        body={"repository_id": selected_repository_id},
                        headers=authorization,
                    )
                    ticket_data = ticket_payload.get("data")
                    if (
                        ticket_status != 200
                        or not isinstance(ticket_data, dict)
                        or ticket_headers.get("cache-control") != "no-store, max-age=0"
                    ):
                        raise RuntimeError(
                            f"Panel IDE ticket failed during {phase}: "
                            f"HTTP {ticket_status}"
                        )
                    try:
                        _exchange_ticket_and_fetch_ide(
                            public_port=public_port,
                            public_scheme=public_scheme,
                            panel_origin=public_origin,
                            workspace_origin=workspace_origin_for(workspace_id),
                            workspace_id=workspace_id,
                            project_id=project_id,
                            workspace_url_style=_WORKSPACE_PUBLIC_URL_STYLE,
                            workspace_base_path=_WORKSPACE_PUBLIC_BASE_PATH,
                            ticket=str(ticket_data.get("ticket") or ""),
                            exchange_path=str(
                                ticket_data.get("session_exchange_url") or ""
                            ),
                            ide_path=str(ticket_data.get("ide_url") or ""),
                        )
                    except RuntimeError as error:
                        raise RuntimeError(
                            f"Workspace IDE failed during {phase}: {error}"
                        ) from error

                def wait_for_authoritative_ide(
                    phase: str,
                    *,
                    timeout: float = 30.0,
                ) -> None:
                    deadline = time.monotonic() + timeout
                    last_error: RuntimeError | None = None
                    while time.monotonic() < deadline:
                        try:
                            assert_authoritative_ide_reachable(phase)
                            return
                        except RuntimeError as error:
                            last_error = error
                            time.sleep(2.0)
                    raise RuntimeError(
                        f"Workspace IDE did not recover during {phase}: {last_error}"
                    ) from last_error

                assert_authoritative_ide_reachable("initial access")

                _docker("restart", redis)
                _wait_until(
                    lambda: (
                        _docker("exec", redis, "redis-cli", "ping", check=False)
                        == "PONG"
                    ),
                    timeout=30,
                    label="Redis recovery",
                )
                _wait_for_panel_cache_backend(
                    panel,
                    label="Panel cache backend after Redis restart",
                )
                if not workspace_reaches("running"):
                    raise RuntimeError("Workspace fact was lost after Redis restart")
                wait_for_authoritative_ide("Redis recovery")

                _docker("restart", gateway)
                _wait_until(
                    lambda: _http_text(data_port, "/healthz")[0] == 200,
                    timeout=30,
                    label="Gateway restart health",
                )
                _wait_until(
                    tunnel_accepted,
                    timeout=45,
                    label="Agent tunnel after Gateway restart",
                )
                _wait_until(
                    runtime_is_healthy,
                    timeout=30,
                    label="Runtime after Gateway restart",
                )
                wait_for_authoritative_ide("Gateway recovery")

                _docker("restart", panel)
                _wait_until(
                    lambda: (
                        _public_status(
                            public_port,
                            "/api/auth/status",
                            host=public_netloc,
                            scheme=public_scheme,
                        )
                        in {200, 401, 403}
                    ),
                    timeout=180,
                    label="Panel restart through Nginx",
                )
                if not workspace_reaches("running"):
                    raise RuntimeError("Workspace fact was lost after Panel restart")
                wait_for_authoritative_ide("Panel recovery")

                runtime_containers = _docker(
                    "ps",
                    "-q",
                    "--filter",
                    f"label=sm.workspace.id={workspace_id}",
                    "--filter",
                    "label=sm.workspace.managed=true",
                ).splitlines()
                if len(runtime_containers) != 1:
                    raise RuntimeError("Runtime cardinality changed before restart")
                _docker("restart", runtime_containers[0])
                _wait_until(
                    runtime_is_healthy,
                    timeout=60,
                    label="code-server container restart",
                )
                if persistence_marker.read_text(encoding="utf-8") != (
                    f"workspace={workspace_id}\n"
                ):
                    raise RuntimeError("Workspace volume changed after Runtime restart")
                wait_for_authoritative_ide("code-server recovery")

        if not use_panel_create_start:
            private_key = load_pem_private_key(
                (secret_dir / "ticket-private-key.pem").read_bytes(), password=None
            )

            def issue_ticket() -> str:
                now = int(time.time())
                return GatewayTicketIssuer("runtime-e2e-key", private_key).issue(
                    {
                        "schema_version": 1,
                        "aud": "resource-gateway",
                        "iat": now,
                        "nbf": now - 1,
                        "exp": now + 59,
                        "ticket_id": str(uuid.uuid4()),
                        "nonce": base64.urlsafe_b64encode(os.urandom(24))
                        .rstrip(b"=")
                        .decode(),
                        # Gateway ticket is a neutral core Runtime contract.
                        # Workspace ownership stays at the plugin boundary;
                        # the signed identifier is the core resource_id.
                        "resource_id": workspace_id,
                        "route_namespace": project_id,
                        "user_id": 501,
                        "lease_id": lease_id,
                        "fencing_epoch": 1,
                        "placement_version": 1,
                        "route_version": 1,
                        "scopes": ["ide.connect"],
                    }
                )

            ticket = issue_ticket()
            workspace_origin = workspace_origin_for(workspace_id)
            workspace_netloc = urlsplit(workspace_origin).netloc
            workspace_path_prefix = (
                f"{_WORKSPACE_PUBLIC_BASE_PATH}/{project_id}/workspaces/"
                f"{workspace_id}/code-server"
            )
            exchange_path = (
                f"{workspace_path_prefix}/_session"
                if _WORKSPACE_PUBLIC_URL_STYLE == "base_path"
                else "/_session"
            )
            ide_path = (
                workspace_path_prefix
                if _WORKSPACE_PUBLIC_URL_STYLE == "base_path"
                else "/"
            )
            connection = http.client.HTTPConnection("127.0.0.1", data_port, timeout=30)
            try:
                exchange_body = json.dumps({"ticket": ticket}).encode()
                connection.request(
                    "POST",
                    exchange_path,
                    body=exchange_body,
                    headers={
                        "Host": workspace_netloc,
                        "Origin": public_origin,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(exchange_body)),
                    },
                )
                exchanged = connection.getresponse()
                exchanged.read()
                assert exchanged.status == 303
                cookie = SimpleCookie()
                cookie.load(exchanged.getheader("Set-Cookie"))
                session = cookie["sm_workspace_session"].value
            finally:
                connection.close()

            body = ""
            for _ in range(5):
                connection = http.client.HTTPConnection(
                    "127.0.0.1", data_port, timeout=60
                )
                try:
                    connection.request(
                        "GET",
                        ide_path,
                        headers={
                            "Host": workspace_netloc,
                            "Origin": workspace_origin,
                            "Cookie": f"sm_workspace_session={session}",
                        },
                    )
                    response = connection.getresponse()
                    body = response.read(4 * 1024 * 1024).decode(
                        "utf-8", errors="replace"
                    )
                    if response.status == 200:
                        break
                    assert response.status in {301, 302, 303, 307, 308}
                    location = response.getheader("Location") or ""
                    parsed_location = urlsplit(
                        urljoin(f"{workspace_origin}{ide_path}", location)
                    )
                    assert (
                        f"{parsed_location.scheme}://{parsed_location.netloc}"
                        == workspace_origin
                    )
                    ide_path = parsed_location.path
                    if parsed_location.query:
                        ide_path += f"?{parsed_location.query}"
                    assert ide_path.startswith("/") and not ide_path.startswith("//")
                finally:
                    connection.close()
            else:
                pytest.fail("code-server exceeded the redirect limit")
            assert "<!DOCTYPE html>" in body

        if workspace_id is None:
            raise RuntimeError("Workspace id is unavailable before browser launch")
        if use_codex_browser:
            repository_owner = f"sm-p-{project_id.replace('-', '')}"
            # The managed repository is derived from the seeded project slug,
            # not the Docker stack's unrelated random suffix.
            repository_name = f"workspace-e2e-{project_id[:8]}"
            browser_commit_message = f"browser-e2e-{suffix}"
            refresh_public_panel_ingress(
                label="Panel HTTP through refreshed Nginx before browser handoff",
            )

            def browser_git_flow_complete() -> bool:
                runtime_container = _docker(
                    "ps",
                    "-q",
                    "--filter",
                    f"label=sm.workspace.id={workspace_id}",
                    "--filter",
                    "label=sm.workspace.managed=true",
                )
                if len(runtime_container.splitlines()) != 1:
                    return False
                local_subject = _docker(
                    "exec",
                    runtime_container,
                    "git",
                    "-C",
                    "/workspace/project",
                    "log",
                    "-1",
                    "--format=%s",
                    check=False,
                )
                if local_subject != browser_commit_message:
                    return False
                local_sha = _docker(
                    "exec",
                    runtime_container,
                    "git",
                    "-C",
                    "/workspace/project",
                    "rev-parse",
                    "HEAD",
                    check=False,
                )
                commit_status, commits_payload = _http_json_value(
                    gitea_port,
                    (
                        f"/api/v1/repos/{repository_owner}/{repository_name}"
                        "/commits?limit=1"
                    ),
                    headers={"Authorization": f"token {gitea_service_token}"},
                )
                git_reached = (
                    commit_status == 200
                    and isinstance(commits_payload, list)
                    and bool(commits_payload)
                    and str(commits_payload[0].get("sha") or "") == local_sha
                )
                if not git_reached:
                    return False

                # The browser task also switches this Workspace to the user's
                # BYOK after saving a key through the real governance page. The
                # direct API read is only the authoritative postcondition: it
                # never receives or compares the key itself.
                # The browser user is allowed to see its own workspace usage,
                # but the E2E account is also the seeded administrator. Read
                # the authoritative admin catalog here so this postcondition
                # does not depend on the separate user-usage permission being
                # present in an older seed database.
                session_status, session_payload, _session_headers = _public_json(
                    public_port,
                    f"{inference_api_prefix}/sessions",
                    host=public_netloc,
                    scheme=public_scheme,
                    headers=authorization,
                )
                session_data = session_payload.get("data")
                session_items = (
                    session_data.get("items")
                    if isinstance(session_data, dict)
                    else None
                )
                return (
                    session_status == 200
                    and isinstance(session_items, list)
                    and any(
                        isinstance(item, dict)
                        and item.get("workspace_id") == workspace_id
                        and item.get("credential_source") == "user"
                        and item.get("model_id") == "gpt-4.1-mini"
                        for item in session_items
                    )
                )

            wait_for_codex_browser(
                "ide",
                {
                    "origin": public_origin,
                    "workspace_origin": workspace_origin_for(workspace_id),
                    "workspace_id": workspace_id,
                    "project_id": project_id,
                    "panel_username": panel_username,
                    "panel_password": panel_password,
                    "panel_ui_url": f"{public_origin}/plugins/training-core/projects/{project_id}?tab=code",
                    "workspace_name": expected_workspace_name,
                    "repository_url": (
                        f"{public_origin}{_GITEA_PUBLIC_BASE_PATH}/{repository_owner}/{repository_name}"
                    ),
                    "managed_model_name": "gpt-4.1-mini",
                    "git_commit_message": browser_commit_message,
                    "browser_task": (
                        "先在 panel_ui_url 登录，再通过工作区页面的真实 IDE 入口进入 "
                        "code-server；确认 Chat 的模型选择器提供 managed_model_name，且不要求 "
                        "GitHub 登录。然后回到 panel_ui_url 的 AI 模型来源，进入 "
                        "/plugins/training-workspace/ai-governance 保存一个仅用于本地 E2E 的个人 "
                        "API Key，再回到工作区选择“我的 BYOK”并保存；页面不得显示保存后的明文。"
                        "最后在集成终端创建 BROWSER_E2E.md，执行 git add、git commit 和 git push；"
                        "提交信息必须等于 git_commit_message。"
                    ),
                },
                browser_git_flow_complete,
            )
            runtime_container = _docker(
                "ps",
                "-q",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
                "--filter",
                "label=sm.workspace.managed=true",
            )
            if len(runtime_container.splitlines()) != 1:
                raise RuntimeError(
                    "code-server Runtime disappeared after browser Git flow"
                )
            local_commit = _docker(
                "exec",
                runtime_container,
                "git",
                "-C",
                "/workspace/project",
                "rev-parse",
                "HEAD",
            )

            def browser_commit_reaches_gitea() -> bool:
                commit_status, commits_payload = _http_json_value(
                    gitea_port,
                    (
                        f"/api/v1/repos/{repository_owner}/{repository_name}"
                        "/commits?limit=1"
                    ),
                    headers={"Authorization": f"token {gitea_service_token}"},
                )
                return (
                    commit_status == 200
                    and isinstance(commits_payload, list)
                    and bool(commits_payload)
                    and str(commits_payload[0].get("sha") or "") == local_commit
                )

            _wait_until(
                browser_commit_reaches_gitea,
                timeout=30,
                label="browser Git push reaches Gitea",
            )
            commit_status, commits_payload = _http_json_value(
                gitea_port,
                f"/api/v1/repos/{repository_owner}/{repository_name}/commits?limit=1",
                headers={"Authorization": f"token {gitea_service_token}"},
            )
            if (
                commit_status != 200
                or not isinstance(commits_payload, list)
                or not commits_payload
                or str(commits_payload[0].get("sha") or "") != local_commit
            ):
                raise RuntimeError(
                    f"browser Git push did not reach Gitea: "
                    f"{commit_status} {commits_payload} local={local_commit}"
                )
        if use_failure_recovery:
            # Exercise the actual editor runtime's scoped SSH credential after
            # the runtime restart; never use the host administrator to push.
            ids = _docker("ps", "-q", "--filter", f"label=sm.workspace.id={workspace_id}",
                          "--filter", "label=sm.workspace.managed=true").splitlines()
            assert len(ids) == 1
            _docker("exec", ids[0], "sh", "-ec", (
                # docker exec does not inherit entrypoint's computed shell env.
                # Reuse the exact generated NSS/config files and stock Git SSH
                # wrapper used by the integrated terminal; no keys are read.
                "export HOME=${SM_WORKSPACE_HOME:-/workspace/home}; "
                "export NSS_WRAPPER_PASSWD=$HOME/.nss/passwd NSS_WRAPPER_GROUP=$HOME/.nss/group; "
                "export GIT_CONFIG_GLOBAL=${SM_CODE_SERVER_CONFIG_DIR:-/workspace/code-server/config}/gitconfig; "
                "export GIT_SSH=/opt/tenon/bin/workspace-git-ssh GIT_SSH_VARIANT=ssh GIT_TERMINAL_PROMPT=0; "
                "test -r $NSS_WRAPPER_PASSWD; test -r $NSS_WRAPPER_GROUP; "
                "cd /workspace/project; printf 'workspace lifecycle E2E\\n' > HANDOFF_E2E.md; "
                "git add HANDOFF_E2E.md; "
                "git -c user.name=WorkspaceE2E -c user.email=workspace-e2e@example.test commit -m workspace-lifecycle-e2e; "
                "git push origin HEAD:refs/heads/main; "
                "test \"$(git rev-parse HEAD)\" = \"$(git ls-remote origin refs/heads/main | cut -f1)\""
            ), timeout=90)
            pushed_sha = _docker("exec", ids[0], "git", "-C", "/workspace/project", "rev-parse", "HEAD")
            remote_url = _docker("exec", ids[0], "git", "-C", "/workspace/project", "remote", "get-url", "origin")
            remote_path = urlsplit(remote_url).path if "://" in remote_url else remote_url.split(":", 1)[-1]
            repo_parts = remote_path.strip("/").removesuffix(".git").split("/")
            if len(repo_parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", x) for x in repo_parts):
                raise RuntimeError("isolated repository remote path differs")
            pushed_repository = "/".join(repo_parts)
            print("REAL_WORKSPACE_GIT_PUSH_VERIFIED", flush=True)
        if use_panel_create_start:
            # The browser IDE flow can issue a scoped credential grant after the
            # first running-state observation.  That is a legitimate Workspace
            # CAS update, so never reuse the earlier, cached response as the
            # optimistic-concurrency version for stop.
            # A Git credential grant and the lease-bound volume measurement may
            # independently advance the Workspace CAS version after the browser
            # flow.  Read immediately before stop and permit one *observed* CAS
            # conflict retry with a fresh operation/idempotency key.  A second
            # conflict is a real instability and must fail the E2E.
            def read_running_workspace() -> dict[str, object]:
                _wait_until(
                    lambda: workspace_reaches("running"),
                    timeout=30,
                    label="refresh Workspace version after browser Git flow",
                )
                return dict(latest_workspace)

            accepted_stop_id = ''

            def submit_stop(version: int, attempt: int) -> tuple[int, dict[str, object]]:
                """提交带独立身份的停止请求并校验受理回执。"""
                nonlocal accepted_stop_id
                operation_id = str(uuid.uuid4())
                status, payload, _stop_headers = _public_json(
                    public_port,
                    f"{workspace_path}/stop",
                    host=public_netloc,
                    scheme=public_scheme,
                    method="POST",
                    body={
                        "expected_version": version,
                        "operation_id": operation_id,
                        "idempotency_key": (
                            f"workspace-stop-{suffix}-{attempt + 1}"
                        ),
                    },
                    headers=authorization,
                )
                if status == 202:
                    _assert_stop_receipt(payload, workspace_id=workspace_id, project_id=project_id,
                        operation_id=operation_id, expected_version=version)
                    accepted_stop_id = operation_id
                return status, payload

            running_workspace, stop_attempt = _submit_workspace_stop_with_single_cas_retry(
                read_running_workspace,
                submit_stop,
            )
            if use_failure_recovery and not use_codex_browser:
                # HTTP-only recovery did not execute a renderer. An ordinary
                # stop must fail closed with the precise save-blocked receipt,
                # not close the authenticated tunnel or fail the workspace.
                def saved_refusal() -> bool:
                    status, payload, _ = _public_json(
                        public_port, f"{workspace_path}/operations?limit=100", host=public_netloc,
                        scheme=public_scheme, headers=authorization)
                    rows = payload.get("data", {}).get("items", [])
                    row = next((r for r in rows if r.get("id") == accepted_stop_id), None)
                    if status != 200 or row is None:
                        return False
                    if row.get("state") == "failed":
                        if row.get("error_code") != "runtime_stop_save_blocked":
                            raise RuntimeError(f"unexpected save refusal: {row.get('error_code')}")
                        return workspace_reaches("running")
                    if row.get("state") == "succeeded":
                        raise RuntimeError("HTTP-only stop bypassed renderer save proof")
                    return False
                _wait_until(saved_refusal, timeout=90, label="live lease safe save refusal after reconnect")
                print("REAL_RECONNECT_SAVE_REFUSAL_VERIFIED", flush=True)
                # Dispose of this deliberately synthetic single workspace only.
                # Use audited host stop, never a raw container kill or fake proof.
                force_probe = f"""
import django, uuid, json
django.setup()
from src.apps.core.runtime_control.admin_views import _gateway_client
from src.apps.core.runtime_control.control_plane import RuntimeControlService
from src.apps.core.runtime_control.models import RuntimeLease
lease = RuntimeLease.objects.select_related('placement').get(resource_id={workspace_id!r}, state='active')
assert str(lease.host_id)=={host_id!r} and lease.placement.owner_plugin_id=='training-workspace'
result=RuntimeControlService(gateway_client=_gateway_client()).stop(owner_plugin_id='training-workspace',request_id=str(uuid.uuid4()),idempotency_key='e2e-dispose:'+{workspace_id!r},resource_id={workspace_id!r},lease_id=str(lease.id),fencing_epoch=lease.fencing_epoch,placement_version=lease.placement_version,grace_seconds=30,reason='admin_forced')
assert result.state=='stopped' and result.forced_with_unsaved_risk
print('DISPOSABLE_TEST_STOP_CONFIRMED')
""".strip()
                assert "DISPOSABLE_TEST_STOP_CONFIRMED" in _docker("exec", panel, "python", "-c", force_probe)
                running_workspace, stop_attempt = _submit_workspace_stop_with_single_cas_retry(read_running_workspace, submit_stop)
            running_version = int(running_workspace.get("version") or 0)
            running_storage_generation = running_workspace.get(
                "storage_usage_generation"
            )
            if (
                type(running_storage_generation) is not int
                or running_storage_generation < 1
            ):
                raise RuntimeError(
                    "running Workspace storage generation is invalid: "
                    f"{running_workspace}"
                )
            _wait_until(
                lambda: workspace_reaches("stopped"),
                timeout=180,
                label="Workspace Runtime API stop",
            )
            operation_status, operation_payload, _operation_headers = _public_json(
                public_port, f"{workspace_path}/operations?limit=100",
                host=public_netloc, scheme=public_scheme, headers=authorization)
            operation_data = operation_payload.get('data')
            operations = operation_data.get('items') if type(operation_data) is dict else None
            if (operation_status != 200 or operation_payload.get('status') != 1 or type(operations) is not list):
                raise RuntimeError('Workspace stopped operation API unavailable')
            completed_stops = [row for row in operations if type(row) is dict and row.get('id') == accepted_stop_id]
            if (len(completed_stops) != 1 or completed_stops[0].get('workspace_id') != workspace_id
                or completed_stops[0].get('kind') != 'stop' or completed_stops[0].get('state') != 'succeeded'
                or completed_stops[0].get('error_code') != ''):
                raise RuntimeError('Workspace stopped operation API differs')
            stopped_storage_generation = latest_workspace.get(
                "storage_usage_generation"
            )
            if (
                type(stopped_storage_generation) is not int
                or stopped_storage_generation < running_storage_generation
            ):
                raise RuntimeError(
                    "stopped Workspace storage generation differs: "
                    f"{latest_workspace}"
                )
            output = _docker('exec', panel, 'python', '-c', _workspace_stop_probe_command(
                workspace_id=workspace_id, operation_id=accepted_stop_id,
                first=running_storage_generation + 1, last=stopped_storage_generation))
            stopped_facts = json.loads(output.splitlines()[-1])
            _assert_stop_persisted(stopped_facts, workspace_id=workspace_id,
                operation_id=accepted_stop_id, expected_version=running_version)
            measurement_version_delta = _count_workspace_usage_records(
                stopped_facts['usage'], first=running_storage_generation + 1, last=stopped_storage_generation)
            # A fenced stop claims the Workspace CAS again when the worker
            # begins, in addition to admission and terminal completion.
            fence_claimed = stopped_facts.get("stop_fence_claimed")
            if type(fence_claimed) is not bool:
                raise RuntimeError("Workspace stop fence claim is unavailable")
            if int(latest_workspace.get("version") or 0) != (
                running_version + 2 + int(fence_claimed) + measurement_version_delta
            ):
                raise RuntimeError(
                    f"stopped Workspace version differs: submitted={running_version}, "
                    f"accepted_measurements={measurement_version_delta}, stopped={latest_workspace.get('version')}"
                )
            if use_failure_recovery:
                # Delete only the disposable workspace, using the real user API.
                # Remote Git content must outlive deletion of private workspace storage.
                delete_id = str(uuid.uuid4())
                delete_status, delete_payload, _ = _public_json(
                    public_port, f"{workspace_path}/delete", host=public_netloc, scheme=public_scheme,
                    method="POST", body={"expected_version": int(latest_workspace["version"]),
                    "operation_id": delete_id, "idempotency_key": f"workspace-e2e-delete-{suffix}"},
                    headers=authorization)
                if delete_status != 202 or delete_payload.get("status") != 1:
                    raise RuntimeError(f"disposable workspace delete was rejected: HTTP {delete_status}")
                deletion_probe = _workspace_deletion_probe_command(workspace_id=workspace_id, operation_id=delete_id)
                def deletion_complete():
                    facts = json.loads(_docker("exec", panel, "python", "-c", deletion_probe).splitlines()[-1])
                    if facts["operation"] and facts["operation"][0] == "failed":
                        raise RuntimeError(f"workspace deletion failed: {facts['operation'][1]}")
                    return (facts["workspace"] == ["deleted"] and facts["operation"] == ["succeeded", ""]
                            and facts["active_allocations"] == 0 and facts["usage"] == [0, 0, 0, None])
                _wait_until(deletion_complete, timeout=120, label="Workspace physical delete and storage accounting release")
                # Gitea's list-commits route is used by the existing browser
                # acceptance too. Read the exact remote main tip independently
                # of the deleted runtime; no fallback to the local repository.
                git_status, git_commits = _http_json_value(gitea_port, f"/api/v1/repos/{pushed_repository}/commits?limit=1&sha=main",
                    headers={"Authorization": f"token {gitea_service_token}"})
                assert (git_status == 200 and isinstance(git_commits, list)
                        and len(git_commits) == 1 and git_commits[0].get("sha") == pushed_sha)
                print("REAL_WORKSPACE_DELETE_QUOTA_RETURN_REMOTE_PRESERVED", flush=True)
            if use_codex_browser:
                panel_ui_path = (
                    "/plugins/training-workspace/projects/"
                    f"{project_id}/workspaces"
                )
                workspace_page_asset_path = (
                    "/api/plugins/training-workspace/static/WorkspaceManager.vue"
                )
                # The surviving Gateway URL resolves to the permission-gated
                # sessions manager for this disposable administrator. Its current
                # list API is the scoped admin catalog, not the retired page API.
                workspace_list_api_path = "/api/plugins/training-workspace/admin/workspaces"
                terminal_page_path = (
                    "/panel/plugins/training/"
                    f"{project_id}/workspaces/{workspace_id}/code-server/"
                    "_tenon/ended"
                )
                # Nginx emits health, SSE and agent traffic continuously.  The
                # container stdout tail is therefore not a stable log cursor: a
                # real browser return can roll its pre-handoff baseline out of a
                # bounded `docker logs --tail` window.  This per-run bind-mounted
                # access log is append-only for the life of the temporary Nginx
                # instance, so its byte offset remains a reliable freshness
                # boundary without weakening the required browser requests.
                panel_logs_before_browser_handoff = nginx_access_log.read_text(
                    encoding="utf-8"
                )

                def browser_returned_to_workspace_panel() -> bool:
                    current_logs = nginx_access_log.read_text(encoding="utf-8")
                    return stopped_browser_requests_observed(
                        panel_logs_before_browser_handoff,
                        current_logs,
                        terminal=terminal_page_path,
                        panel=panel_ui_path,
                        asset=workspace_page_asset_path,
                        listing=workspace_list_api_path,
                    )

                wait_for_codex_browser(
                    "stopped",
                    {
                        "origin": public_origin,
                        "workspace_id": workspace_id,
                        "project_id": project_id,
                        "panel_ui_url": f"{public_origin}{panel_ui_path}",
                        "browser_task": (
                            "保持已打开的 code-server 标签页。工作区停止后，确认页面显示"
                            "“工作区已关闭”及“返回面板”，而不是 VS Code 的重连模态；"
                            "点击“返回面板”并确认回到工作区列表。"
                        ),
                    },
                    browser_returned_to_workspace_panel,
                )
        else:
            stop_command = {
                "request_id": str(uuid.uuid4()),
                "idempotency_key": f"runtime-e2e-stop:{workspace_id}",
                "lease_id": lease_id,
                "workspace_id": workspace_id,
                "placement_version": 1,
                "fencing_epoch": 1,
                "grace_seconds": 0,
                "reason": "user_requested",
            }
            gateway_client.stop(
                {
                    "command": stop_command,
                    "route": {
                        "schema_version": 1,
                        "resource_id": workspace_id,
                        "lease_id": lease_id,
                        "fencing_epoch": 1,
                        "placement_version": 1,
                        "route_version": 1,
                        "reason": "lease_revoked",
                        "idempotency_key": f"runtime-e2e-revoke:{workspace_id}",
                    },
                }
            )
        started = False
        assert (
            _docker("ps", "-aq", "--filter", f"label=sm.workspace.id={workspace_id}")
            == ""
        )
        assert not (runtime_root / workspace_id / ".runtime-writer.json").exists()
        if use_stopped_inventory:
            inventory_list_status, inventory_list_payload, _inventory_list_headers = (
                _public_json(
                    public_port,
                    f"{api_prefix}/workspaces",
                    host=public_netloc,
                    scheme=public_scheme,
                    headers=authorization,
                )
            )
            inventory_list_data = inventory_list_payload.get("data")
            inventory_items = (
                inventory_list_data.get("items")
                if isinstance(inventory_list_data, dict)
                else None
            )
            if inventory_list_status != 200 or not isinstance(inventory_items, list):
                raise RuntimeError(
                    "stopped inventory list failed: "
                    f"{inventory_list_status} {inventory_list_payload}"
                )
            inventory_states = {
                str(item.get("id") or ""): str(item.get("state") or "")
                for item in inventory_items
                if isinstance(item, dict)
            }
            if set(inventory_states) != set(inventory_workspace_ids) or any(
                state != "stopped" for state in inventory_states.values()
            ):
                raise RuntimeError(
                    "retained Workspace inventory did not converge to ten stopped rows: "
                    f"{inventory_states}"
                )
            for candidate_workspace_id in inventory_workspace_ids:
                if _docker(
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=sm.workspace.id={candidate_workspace_id}",
                ):
                    raise RuntimeError(
                        "stopped Workspace retained a Runtime container: "
                        f"{candidate_workspace_id}"
                    )
                if _docker_network_exists(f"sm-workspace-{candidate_workspace_id}"):
                    raise RuntimeError(
                        "stopped Workspace retained a Runtime network: "
                        f"{candidate_workspace_id}"
                    )
                if (
                    runtime_root / candidate_workspace_id / ".runtime-writer.json"
                ).exists():
                    raise RuntimeError(
                        "stopped Workspace retained a volume writer marker: "
                        f"{candidate_workspace_id}"
                    )
    except BaseException as error:
        gateway_logs = _docker_logs(gateway)
        nginx_logs = _docker_logs(nginx)
        panel_logs = _docker_logs(panel) if panel_started else ""
        worker_logs = _docker_logs(worker) if worker_started else ""
        scheduler_logs = _docker_logs(scheduler) if scheduler_started else ""
        gitea_logs = _docker_logs(gitea) if gitea_started else ""
        code_server_logs = ""
        if workspace_id is not None:
            runtime_containers = _docker(
                "ps",
                "-aq",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
                "--filter",
                "label=sm.workspace.managed=true",
                check=False,
            ).splitlines()
            code_server_logs = "\n\n".join(
                _docker_logs(container)
                for container in runtime_containers
            )
        postgres_logs = _docker_logs(postgres) if postgres_started else ""
        s3_logs = _docker_logs(s3) if s3_started else ""
        redis_logs = _docker_logs(redis) if redis_started else ""
        gateway_state_dump = _docker(
            "inspect",
            gateway,
            "--format",
            "{{json .State}}",
            check=False,
        )
        metrics_status, gateway_metrics = _diagnostic_http_text(data_port, "/metrics")
        agent_logs = (
            _docker_logs(agent_container)
            if agent_container is not None
            else (
                agent_log.read_text(encoding="utf-8", errors="replace")
                if agent_log.exists()
                else ""
            )
        )
        focused_panel_logs = "\n".join(
            line
            for line in panel_logs.splitlines()
            if "Gitea OAuth" in line
            or (scm_provider_id in line and "读取失败" in line)
            or (scm_provider_id in line and "插件设置" in line)
        )
        diagnostic_path = _write_e2e_diagnostics(
            tmp_path / _E2E_DIAGNOSTIC_FILE_NAME,
            (
                ("Gateway state", gateway_state_dump),
                ("Gateway logs", gateway_logs),
                (f"Gateway metrics (status {metrics_status})", gateway_metrics),
                ("Nginx logs", nginx_logs),
                ("Panel logs", panel_logs),
                ("Worker logs", worker_logs),
                ("Scheduler logs", scheduler_logs),
                ("Gitea logs", gitea_logs),
                ("code-server logs", code_server_logs),
                ("Gitea PostgreSQL logs", postgres_logs),
                ("Gitea S3 storage logs", s3_logs),
                ("Redis logs", redis_logs),
                ("Agent logs", agent_logs),
            ),
        )
        error.add_note(f"Full E2E diagnostics retained at: {diagnostic_path}")
        if focused_panel_logs:
            error.add_note(_diagnostic_note("Focused Panel OAuth logs", focused_panel_logs))
        if browser_handoff is not None:
            browser_handoff.close()
        if (
            started
            and use_panel_create_start
            and panel_started
            and panel_access_token
            and workspace_id is not None
        ):
            try:
                cleanup_prefix = (
                    "/api/plugins/training-workspace/"
                    f"projects/{project_id}/workspaces/{workspace_id}"
                )
                cleanup_headers = {"Authorization": f"Bearer {panel_access_token}"}
                detail_status, detail_payload, _detail_headers = _public_json(
                    public_port,
                    cleanup_prefix,
                    host=public_netloc,
                    scheme=public_scheme,
                    headers=cleanup_headers,
                )
                detail = detail_payload.get("data")
                if (
                    detail_status == 200
                    and isinstance(detail, dict)
                    and detail.get("state") in {"running", "idle", "failed"}
                ):
                    _public_json(
                        public_port,
                        f"{cleanup_prefix}/stop",
                        host=public_netloc,
                        scheme=public_scheme,
                        method="POST",
                        body={
                            "expected_version": int(detail.get("version") or 0),
                            "operation_id": str(uuid.uuid4()),
                            "idempotency_key": f"workspace-cleanup-{suffix}",
                        },
                        headers=cleanup_headers,
                    )
                    _wait_until(
                        lambda: (
                            _docker(
                                "ps",
                                "-aq",
                                "--filter",
                                f"label=sm.workspace.id={workspace_id}",
                                check=False,
                            )
                            == ""
                        ),
                        timeout=45,
                        label="failed-test Workspace API cleanup",
                    )
            except Exception:
                pass
        if started and not use_panel_create_start and gateway_client is not None:
            try:
                gateway_client.stop(
                    {
                        "command": {
                            "request_id": str(uuid.uuid4()),
                            "idempotency_key": f"runtime-e2e-cleanup:{workspace_id}",
                            "lease_id": lease_id,
                            "workspace_id": workspace_id,
                            "placement_version": 1,
                            "fencing_epoch": 1,
                            "grace_seconds": 0,
                            "reason": "admin_forced",
                        },
                        "route": {
                            "schema_version": 1,
                            "resource_id": workspace_id,
                            "lease_id": lease_id,
                            "fencing_epoch": 1,
                            "placement_version": 1,
                            "route_version": 1,
                            "reason": "lease_revoked",
                            "idempotency_key": f"runtime-e2e-cleanup-revoke:{workspace_id}",
                        },
                    }
                )
            except Exception:
                pass
        # Do not report failed integration as a successful pytest result.
        raise
    finally:
        if agent_container is not None:
            _docker("rm", "-f", agent_container, check=False)
        cleanup_workspace_ids = list(inventory_workspace_ids)
        if workspace_id is not None and workspace_id not in cleanup_workspace_ids:
            cleanup_workspace_ids.append(workspace_id)
        for cleanup_workspace_id in cleanup_workspace_ids:
            for container in _docker(
                "ps",
                "-aq",
                "--filter",
                f"label=sm.workspace.id={cleanup_workspace_id}",
                check=False,
            ).splitlines():
                _docker("rm", "-f", container, check=False)
            _docker(
                "network",
                "rm",
                f"sm-workspace-{cleanup_workspace_id}",
                check=False,
            )
            _remove_test_workspace_volumes(cleanup_workspace_id)
        if gitea_ssh_proxy_started:
            _docker("rm", "-f", gitea_ssh_proxy, check=False)
        _docker("rm", "-f", nginx, check=False)
        _docker("rm", "-f", scheduler, check=False)
        _docker("rm", "-f", worker, check=False)
        _docker("rm", "-f", panel, check=False)
        _docker("rm", "-f", gateway, check=False)
        _docker("rm", "-f", gitea, check=False)
        _docker("rm", "-f", s3, check=False)
        _docker("rm", "-f", postgres, check=False)
        _docker("rm", "-f", redis, check=False)
        _docker("network", "rm", network, check=False)
        _docker("volume", "rm", "-f", gateway_state, check=False)
        _docker("volume", "rm", "-f", gateway_secrets, check=False)
        _docker("volume", "rm", "-f", ipc_volume, check=False)
        _docker("volume", "rm", "-f", panel_database_state, check=False)
        _docker("volume", "rm", "-f", gitea_state, check=False)
        _docker("volume", "rm", "-f", gitea_repositories, check=False)
        _docker("image", "rm", image_alias, check=False)
        shutil.rmtree(runtime_root, ignore_errors=True)
        if not egress_network_preexisting:
            _docker("network", "rm", "sm-workspace-egress", check=False)
