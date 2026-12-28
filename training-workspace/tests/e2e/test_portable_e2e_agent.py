"""可移植 E2E Agent 适配层的单元测试。

覆盖数据面辅助函数的身份契约与边界校验、可移植编译器对 IO 限流/挂载/网络
参数的增删规则、IPC 桥接的令牌与中继行为、能力探测模拟范围，以及浏览器与
各 E2E 模式的互斥解析。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_docker_network_exists_requires_an_exact_listed_name(monkeypatch):
    """验证网络存在性判定按整行精确匹配，不接受前缀命中。"""
    from . import test_workspace_runtime_data_plane as data_plane

    monkeypatch.setattr(
        data_plane,
        "_docker",
        lambda *args, **kwargs: "sm-workspace-egress\nsm-workspace-other",
    )

    assert data_plane._docker_network_exists("sm-workspace-egress") is True
    assert data_plane._docker_network_exists("sm-workspace") is False


def test_agent_execution_mode_requires_an_explicit_supported_value():
    """验证 Agent 执行模式缺省为可移植，且只接受显式的受支持取值。"""
    from . import test_workspace_runtime_data_plane as data_plane

    assert data_plane._resolve_agent_execution_mode({}) == "portable"
    assert (
        data_plane._resolve_agent_execution_mode(
            {"WORKSPACE_RUNTIME_AGENT_E2E_MODE": "production"}
        )
        == "production"
    )
    with pytest.raises(ValueError, match="portable or production"):
        data_plane._resolve_agent_execution_mode(
            {"WORKSPACE_RUNTIME_AGENT_E2E_MODE": "unsupported"}
        )


def test_direct_data_plane_seed_constructs_neutral_runtime_control_identity():
    """验证种子构造的运行时控制面身份使用中性资源标识而非工作区字段名。"""
    from . import workspace_panel_seed as seed

    workspace_id = "workspace-direct-data-plane"

    assert seed._runtime_placement_identity_fields(workspace_id) == {
        "resource_id": workspace_id,
        "storage_location_ref": f"resource-volume://{workspace_id}",
    }
    assert seed._runtime_lease_identity_fields(workspace_id) == {
        "resource_id": workspace_id,
    }


def test_direct_gateway_routes_translate_workspace_to_resource_identity():
    """验证直连网关路由把工作区标识转换为中性资源标识。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")
    direct_route = source[source.index("route = {"):source.index(
        "direct_start_request = {", source.index("route = {")
    )]
    assert '"resource_id": workspace_id' in direct_route
    assert '"workspace_id": workspace_id' not in direct_route


def test_direct_gateway_ticket_uses_neutral_runtime_control_identity():
    """验证直连网关票据签发使用中性资源标识字段。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")
    ticket = source[source.index("def issue_ticket()") : source.index("ticket = issue_ticket()")]
    assert '"resource_id": workspace_id' in ticket
    assert '"workspace_id": workspace_id' not in ticket


def test_direct_gateway_secret_map_matches_normalized_runtime_spec():
    """验证密钥映射使用插件密钥引用，且覆盖全部必需的工作区密钥。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")
    secret_map = source[source.index('"secret_values_base64": {'):source.index(
        '"observability": {', source.index('"secret_values_base64": {')
    )]
    assert "workspace-secret://" not in secret_map
    for suffix in (
        "workspace-capability",
        "workspace-inference-capability",
        "workspace-git-key",
        "workspace-git-known-hosts",
    ):
        assert f"plugin-secret://training-workspace/{suffix}" in secret_map


def test_direct_runtime_payload_satisfies_the_real_code_server_identity_contract():
    """验证运行时载荷注入了 code-server 要求的 Git 提交者身份环境变量。"""
    from . import test_workspace_runtime_data_plane as data_plane

    payload = data_plane._runtime_payload(
        workspace_id="123e4567-e89b-12d3-a456-426614174001",
        project_id="123e4567-e89b-12d3-a456-426614174002",
        host_id="123e4567-e89b-12d3-a456-426614174003",
        placement_id="123e4567-e89b-12d3-a456-426614174004",
        lease_id="123e4567-e89b-12d3-a456-426614174005",
        image_digest="sha256:" + "a" * 64,
    )

    environment = payload["spec"]["environment"]
    assert environment["SM_WORKSPACE_GIT_AUTHOR_NAME"] == "Tenon User 501"
    assert environment["SM_WORKSPACE_GIT_AUTHOR_EMAIL"] == "user-501@users.noreply.localhost"


def test_browser_static_gateway_configuration_declares_javascript_mime_types():
    """验证静态网关配置引入 MIME 类型表并设置安全的默认类型。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")
    assert "include /etc/nginx/mime.types;" in source
    assert "default_type application/octet-stream;" in source


def test_docker_logs_reads_a_bounded_stdout_and_stderr_tail(monkeypatch):
    """验证日志读取限定尾部行数、合并标准错误，并拒绝非法容器名。"""
    from . import test_workspace_runtime_data_plane as data_plane

    calls = []

    def completed(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout="management stdout\n",
            stderr="Worker started on queue: default\n",
        )

    monkeypatch.setattr(data_plane.subprocess, "run", completed)

    assert "Worker started on queue: default" in data_plane._docker_logs(
        "sm-worker-safe",
        tail=200,
    )
    assert calls[0][0] == (
        "docker",
        "logs",
        "--tail",
        "200",
        "sm-worker-safe",
    )
    assert calls[0][1]["stderr"] is data_plane.subprocess.PIPE

    with pytest.raises(ValueError, match="Docker log request"):
        data_plane._docker_logs("unsafe/name")


def test_browser_gitea_sso_wait_uses_combined_nginx_logs():
    """验证 Gitea SSO 等待逻辑同时覆盖面板与插件两条交换路径及其 Nginx 配置。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")

    assert "exchange_paths = (" in source
    assert '"/_panel_sso",' in source
    assert 'f"/api/plugins/{scm_provider_id}/sso/exchange",' in source
    assert "return project_path in nginx_logs and any(" in source
    assert "error_page 401 = @panel_gitea_sso_launcher;" in source
    assert (
        "return 302 /plugins/scm-gitea?next=$gitea_sso_next_uri;"
        in source
    )
    assert "location = {_GITEA_PUBLIC_BASE_PATH}/_panel_sso" in source


def test_code_server_e2e_image_contract_rejects_a_non_runtime_image():
    """验证 code-server 镜像契约校验拒绝入口、命令与运行用户被替换的镜像。"""
    from .test_workspace_runtime_data_plane import (
        _require_code_server_e2e_image_contract,
    )

    valid = {
        "Config": {
            "Entrypoint": ["/opt/tenon/bin/code-server-entrypoint"],
            "Cmd": None,
            "User": "coder",
            "Healthcheck": {
                "Test": [
                    "CMD",
                    "python3",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')",
                ]
            },
        }
    }

    _require_code_server_e2e_image_contract(valid)
    invalid = {
        "Config": {
            **valid["Config"],
            "Entrypoint": ["/bin/sh"],
            "Cmd": ["-c", "sleep 300"],
            "User": "root",
        }
    }
    with pytest.raises(
        RuntimeError,
        match="E2E code-server image contract invalid: entrypoint",
    ):
        _require_code_server_e2e_image_contract(invalid)


@pytest.mark.parametrize('current', (True, False))
def test_e2e_ingress_relay_requires_the_actual_embedded_source(monkeypatch: pytest.MonkeyPatch, current: bool) -> None:
    """镜像内嵌脚本必须匹配源文件，不能仅凭 Agent 源码挂载放行。"""
    import hashlib
    from . import test_workspace_runtime_data_plane as data_plane

    expected = hashlib.sha256((data_plane.RUNTIME_PYTHON_ROOT / 'workspace_runtime_agent' / 'egress_proxy.py').read_bytes()).hexdigest()
    calls = []

    def docker(*arguments: str) -> str:
        """核对只读无网络检查实际镜像中的固定脚本。"""
        calls.append(arguments)
        return expected if current else '0' * 64

    monkeypatch.setattr(data_plane, '_docker', docker)
    if current:
        data_plane._require_ingress_relay_source('runtime:test')
    else:
        with pytest.raises(RuntimeError, match='different ingress relay'):
            data_plane._require_ingress_relay_source('runtime:test')
    assert calls[0][:9] == ('run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'python3', 'runtime:test', '-c')


def test_portable_agent_places_ipc_bridge_under_writable_managed_data_root():
    """验证 IPC 套接字留在容器内卷路径，而桥接令牌落在可写的托管数据根下。"""
    from . import workspace_runtime_portable_agent as portable_agent

    source = Path(portable_agent.__file__).read_text(encoding="utf-8")

    # IPC socket 必须落在 Docker-managed volume（容器内 /run 路径），否则
    # macOS 上 Docker Desktop 的 bind mount 对 Unix socket 的 chmod/chown
    # 会报 EINVAL。
    assert (
        "await agent_main.run(\n"
        '        config, ipc_root=Path("/run/workspace-runtime-agent/ipc")\n'
        "    )"
    ) in source
    # IPC bridge token 仍保留在可写的 managed data root 下。
    assert 'return data_root / "control" / "portable-ipc-bridge"' in source


def test_full_panel_seed_enables_explicit_runtime_pool_selection_after_pool_creation():
    """验证完整面板种子在创建资源池后开启显式的运行时池选择。"""
    from . import workspace_panel_infra_seed as seed

    source = Path(seed.__file__).read_text(encoding="utf-8")

    assert '"allowed_runtime_target_kinds": ["dedicated_hosts"]' in source
    assert '"default_runtime_pool_id": pool_id' in source
    assert '"allow_project_pool_selection": True' in source


def test_browser_flow_does_not_restart_the_scheduler_before_ide_handoff():
    """验证浏览器流程在 IDE 交接前不会重启调度器。"""
    from . import test_workspace_runtime_data_plane as data_plane

    source = Path(data_plane.__file__).read_text(encoding="utf-8")

    assert "if not use_codex_browser:\n                _wait_until(" in source
    assert "label=\"restarted Workspace scheduler readiness\"" in source


def test_http_json_value_accepts_the_gitea_commit_array(monkeypatch):
    """验证 HTTP JSON 读取能正确解析数组型响应体。"""
    from . import test_workspace_runtime_data_plane as data_plane

    class Response:
        status = 200

        def read(self, _limit: int) -> bytes:
            return b'[{"sha":"commit-sha"}]'

    class Connection:
        def request(self, *args, **kwargs) -> None:
            return None

        def getresponse(self) -> Response:
            return Response()

        def close(self) -> None:
            return None

    monkeypatch.setattr(data_plane.http.client, "HTTPConnection", lambda *args, **kwargs: Connection())

    status, payload = data_plane._http_json_value(3000, "/api/v1/repos/example/commits")

    assert status == 200
    assert payload == [{"sha": "commit-sha"}]


def test_data_plane_failure_diagnostics_preserve_the_original_error(monkeypatch):
    """验证数据面失败诊断保留原始异常类型与信息，不吞掉根因。"""
    from . import test_workspace_runtime_data_plane as data_plane

    def unavailable(_port: int, _path: str):
        raise ConnectionRefusedError(61, "Connection refused")

    monkeypatch.setattr(data_plane, "_http_text", unavailable)

    status, body = data_plane._diagnostic_http_text(18443, "/metrics")

    assert status == 0
    assert body == "unavailable: ConnectionRefusedError: [Errno 61] Connection refused"


def test_e2e_diagnostic_bundle_preserves_all_sections_and_bounds_terminal_notes(tmp_path):
    """验证诊断包保留全部分节，且单条备注按上限截断。"""
    from . import test_workspace_runtime_data_plane as data_plane

    path = data_plane._write_e2e_diagnostics(
        tmp_path / "diagnostics.log",
        (("first", "first-value"), ("second", "second-value")),
    )

    assert path.read_text(encoding="utf-8") == (
        "===== first =====\nfirst-value\n\n"
        "===== second =====\nsecond-value"
    )
    assert data_plane._diagnostic_note("tail", "x" * 2_100).endswith("x" * 2_000)


def test_portable_data_root_leaves_room_for_a_full_ipc_socket(monkeypatch):
    """验证可移植数据根的路径深度足以容纳完整的 Unix 套接字路径。"""
    from . import test_workspace_runtime_data_plane as data_plane

    root = Path("/tmp/sm-00000000")

    def mkdtemp(*, prefix, dir):
        assert prefix == "sm-"
        assert dir == "/tmp"
        return str(root)

    monkeypatch.setattr(data_plane.tempfile, "mkdtemp", mkdtemp)

    assert data_plane._portable_runtime_data_root() == root
    socket_path = (
        root / "control" / "ipc" / ("0" * 36) / ("9" * 19) / "control.sock"
    )
    assert len(socket_path.as_posix().encode()) <= 100


def test_data_plane_failure_recovery_mode_uses_real_panel_without_a_browser():
    """验证故障恢复模式使用真实面板且不启用浏览器。"""
    from .test_workspace_runtime_data_plane import _resolve_data_plane_modes

    assert _resolve_data_plane_modes(
        {
            "WORKSPACE_RUNTIME_FAILURE_RECOVERY_E2E": "1",
        }
    ) == (True, False, True, False)


def test_data_plane_stopped_inventory_mode_uses_real_panel_without_a_browser():
    """验证停止态清单模式使用真实面板且不启用浏览器。"""
    from .test_workspace_runtime_data_plane import _resolve_data_plane_modes

    assert _resolve_data_plane_modes(
        {
            "WORKSPACE_RUNTIME_STOPPED_INVENTORY_E2E": "1",
        }
    ) == (True, False, False, True)


def test_data_plane_full_ui_mode_still_requires_codex_browser():
    """验证完整 UI 模式仍强制要求内置浏览器。"""
    from .test_workspace_runtime_data_plane import _resolve_data_plane_modes

    with pytest.raises(ValueError, match="Codex in-app Browser"):
        _resolve_data_plane_modes(
            {
                "WORKSPACE_RUNTIME_CREATE_START_E2E": "1",
            }
        )


def test_codex_browser_http_endpoint_uses_the_stable_path_style_localhost_name(
    monkeypatch,
):
    """验证浏览器 HTTP 端点使用稳定的路径式本地主机名并做回环校验。"""
    from . import test_workspace_runtime_data_plane as data_plane

    resolved = []
    monkeypatch.setattr(
        data_plane,
        "_require_loopback_browser_host",
        resolved.append,
    )

    assert data_plane._resolve_browser_endpoint(
        {"WORKSPACE_RUNTIME_BROWSER_SCHEME": "http"},
        use_codex_browser=True,
        suffix="abc123",
    ) == ("http", "localhost")
    assert resolved == ["localhost"]


def test_codex_browser_https_endpoint_keeps_the_trusted_certificate_gate(
    monkeypatch,
):
    """验证浏览器 HTTPS 端点仍要求可信公共主机，缺省配置被拒绝。"""
    from . import test_workspace_runtime_data_plane as data_plane

    monkeypatch.setattr(
        data_plane,
        "_require_loopback_browser_host",
        lambda _host: None,
    )
    with pytest.raises(ValueError, match="trusted public host"):
        data_plane._resolve_browser_endpoint(
            {},
            use_codex_browser=True,
            suffix="abc123",
        )

    assert data_plane._resolve_browser_endpoint(
        {
            "WORKSPACE_RUNTIME_BROWSER_SCHEME": "https",
            "WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST": "workspace.example.test",
        },
        use_codex_browser=True,
        suffix="abc123",
    ) == ("https", "workspace.example.test")


def test_codex_browser_endpoint_rejects_unknown_schemes():
    """验证浏览器端点拒绝未知协议方案。"""
    from .test_workspace_runtime_data_plane import _resolve_browser_endpoint

    with pytest.raises(ValueError, match="http or https"):
        _resolve_browser_endpoint(
            {"WORKSPACE_RUNTIME_BROWSER_SCHEME": "file"},
            use_codex_browser=True,
            suffix="abc123",
        )


def test_data_plane_browser_and_failure_modes_cannot_be_combined():
    """验证浏览器模式与故障恢复模式互斥，不可同时开启。"""
    from .test_workspace_runtime_data_plane import _resolve_data_plane_modes

    with pytest.raises(ValueError, match="cannot be combined"):
        _resolve_data_plane_modes(
            {
                "WORKSPACE_RUNTIME_CREATE_START_E2E": "1",
                "WORKSPACE_RUNTIME_CODEX_BROWSER_E2E": "1",
                "WORKSPACE_RUNTIME_FAILURE_RECOVERY_E2E": "1",
            }
        )


def test_data_plane_full_panel_mode_requires_a_valid_scm_provider_id():
    """验证完整面板模式要求合法的 SCM 提供者标识，含下划线的取值被拒绝。"""
    from .test_workspace_runtime_data_plane import _resolve_scm_provider_id

    assert (
        _resolve_scm_provider_id(
            {
                "WORKSPACE_RUNTIME_SCM_PROVIDER_ID": "provider-test",
            }
        )
        == "provider-test"
    )

    with pytest.raises(ValueError, match="SCM Provider ID"):
        _resolve_scm_provider_id({})

    with pytest.raises(ValueError, match="SCM Provider ID"):
        _resolve_scm_provider_id(
            {
                "WORKSPACE_RUNTIME_SCM_PROVIDER_ID": "provider_test",
            }
        )


def test_portable_e2e_compiler_removes_only_host_unsupported_io_throttles():
    """验证可移植编译器只剔除四项设备级 IO 限流参数，保留其余参数。"""
    from .workspace_runtime_portable_agent import (
        remove_host_unsupported_io_throttles,
    )

    argv = (
        "/usr/bin/docker",
        "create",
        "--read-only",
        "--device-read-bps",
        "/dev/null:1048576",
        "--device-write-bps",
        "/dev/null:524288",
        "--device-read-iops",
        "/dev/null:500",
        "--device-write-iops",
        "/dev/null:250",
        "--cap-drop",
        "ALL",
        "tenon-code-server@sha256:" + "a" * 64,
    )

    assert remove_host_unsupported_io_throttles(argv) == (
        "/usr/bin/docker",
        "create",
        "--read-only",
        "--cap-drop",
        "ALL",
        "tenon-code-server@sha256:" + "a" * 64,
    )


def test_portable_e2e_compiler_rejects_missing_io_throttle_values():
    """验证 IO 限流参数缺少取值时报错。"""
    from .workspace_runtime_portable_agent import (
        remove_host_unsupported_io_throttles,
    )

    with pytest.raises(ValueError, match="missing a value"):
        remove_host_unsupported_io_throttles(("docker", "create", "--device-read-bps"))


def test_portable_e2e_compiler_accepts_production_plan_without_device_throttles():
    """验证完全不含设备限流参数的生产计划被原样接受。"""
    from .workspace_runtime_portable_agent import (
        remove_host_unsupported_io_throttles,
    )

    argv = ("/usr/bin/docker", "create", "--read-only", "example:latest")

    assert remove_host_unsupported_io_throttles(argv) == argv


def test_portable_e2e_compiler_inserts_test_options_before_the_image_reference():
    """验证测试选项插入在镜像引用之前，且非 create 计划被拒绝。"""
    from workspace_runtime_agent.runtime import RuntimePolicyError

    from .workspace_runtime_portable_agent import insert_portable_create_options

    image = "tenon-code-server@sha256:" + "a" * 64
    assert insert_portable_create_options(
        ("/usr/bin/docker", "create", "--read-only", image),
        ("--add-host", "workspace-0123456789ab.localhost:host-gateway"),
    ) == (
        "/usr/bin/docker",
        "create",
        "--read-only",
        "--add-host",
        "workspace-0123456789ab.localhost:host-gateway",
        image,
    )

    with pytest.raises(RuntimePolicyError, match="create plan is invalid"):
        insert_portable_create_options(("/usr/bin/docker", "run", image), ())


def test_portable_e2e_bridges_only_the_exact_temporary_localhost_origin(
    monkeypatch,
):
    """验证仅对精确的临时本地源注入网桥参数，其余情形一律拒绝。"""
    from workspace_runtime_agent.runtime import RuntimePolicyError

    from .workspace_runtime_portable_agent import (
        portable_local_git_network_overrides,
    )

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP", "172.20.0.7")
    assert portable_local_git_network_overrides((
        ("SM_PANEL_PUBLIC_URL", "http://localhost:80"),
    )) == (
        "--add-host",
        "localhost:172.20.0.7",
        "--env",
        "WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP=172.20.0.7",
        "--env",
        "SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP=1",
        "--env",
        "NO_PROXY=127.0.0.1,localhost",
    )
    assert portable_local_git_network_overrides((
        ("SM_PANEL_PUBLIC_URL", "http://localhost"),
    )) == (
        "--add-host",
        "localhost:172.20.0.7",
        "--env",
        "WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP=172.20.0.7",
        "--env",
        "SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP=1",
        "--env",
        "NO_PROXY=127.0.0.1,localhost",
    )
    assert portable_local_git_network_overrides((
        ("SM_PANEL_PUBLIC_URL", "http://localhost:8000"),
    )) == (
        "--add-host",
        "localhost:172.20.0.7",
        "--env",
        "SM_PANEL_PUBLIC_URL=http://localhost",
        "--env",
        "WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP=172.20.0.7",
        "--env",
        "SM_WORKSPACE_E2E_ALLOW_LOOPBACK_HTTP=1",
        "--env",
        "NO_PROXY=127.0.0.1,localhost",
    )

    with pytest.raises(RuntimeError, match="test-only"):
        monkeypatch.delenv("WORKSPACE_RUNTIME_PORTABLE_E2E")
        portable_local_git_network_overrides(())

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    monkeypatch.delenv("WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP")
    with pytest.raises(RuntimePolicyError, match="ingress IP"):
        portable_local_git_network_overrides((
            ("SM_PANEL_PUBLIC_URL", "http://localhost:80"),
        ))

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E_INGRESS_IP", "172.20.0.7")
    with pytest.raises(RuntimePolicyError, match="local Panel URL"):
        portable_local_git_network_overrides((
            ("SM_PANEL_PUBLIC_URL", "http://localhost:8080"),
        ))


def test_portable_ipc_token_uses_the_daemon_visible_data_root(monkeypatch, tmp_path):
    """验证桥接令牌路径换算为 Docker 守护进程可见的数据根路径。"""
    from workspace_runtime_agent import main as agent_main

    from .workspace_runtime_portable_agent import (
        portable_docker_desktop_daemon_bind_path,
    )

    agent_data_root = tmp_path / "agent-data"
    agent_data_root.mkdir()
    token_path = agent_data_root / "control" / "portable-ipc-bridge" / "token"
    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    monkeypatch.setenv("WORKSPACE_RUNTIME_DATA_ROOT", str(agent_data_root))
    monkeypatch.setattr(
        agent_main,
        "_docker_daemon_data_root",
        lambda _data_root, _executable: Path("/daemon-visible/agent-data"),
    )

    assert portable_docker_desktop_daemon_bind_path(token_path) == (
        Path("/daemon-visible/agent-data/control/portable-ipc-bridge/token")
    )


@pytest.mark.asyncio
async def test_portable_ipc_bridge_requires_its_token_and_relays_a_bound_request(
    monkeypatch,
    tmp_path,
):
    """验证 IPC 桥接拒绝错误令牌，并在令牌正确时中继请求到事件处理器。"""
    from workspace_runtime_contracts import parse_runtime_start_command
    from .runtime_test_support import (
        ipc_request,
        read_message,
        runtime_spec_payload,
        start_payload,
        write_message,
    )

    from .workspace_runtime_portable_agent import (
        PortableDockerDesktopIpcManager,
        portable_docker_desktop_daemon_bind_path,
        portable_ipc_bridge_overrides,
    )

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    monkeypatch.delenv("WORKSPACE_RUNTIME_DATA_ROOT", raising=False)
    spec = runtime_spec_payload()
    volume = dict(spec["volume"])
    volume["uid"] = os.getuid() or 1000
    volume["gid"] = os.getgid() or 1000
    spec["volume"] = volume
    command = parse_runtime_start_command(start_payload(spec=spec))
    events = []

    async def handle_event(binding, message_type, payload, nonce, deadline):
        events.append((binding.workspace_id, message_type, payload, nonce, deadline))
        return {"accepted": True}

    ipc_root = Path("/tmp") / f"smipc-{uuid.uuid4().hex[:12]}"
    manager = PortableDockerDesktopIpcManager(
        root=ipc_root,
        event_handler=handle_event,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: volume["uid"],
        apply_owner=lambda _path, _uid, _gid: None,
    )
    try:
        mount = await manager.prepare(command)
        assert mount.bridge_host == "sm-workspace-agent-ipc"
        assert mount.bridge_port is not None
        assert mount.bridge_token_host_path is not None
        assert mount.bridge_token_host_path.stat().st_mode & 0o777 == 0o400
        options = portable_ipc_bridge_overrides(mount)
        assert "SM_WORKSPACE_IPC_BRIDGE_HOST=sm-workspace-agent-ipc" in options
        assert f"SM_WORKSPACE_IPC_BRIDGE_PORT={mount.bridge_port}" in options
        assert portable_docker_desktop_daemon_bind_path(token_path := mount.bridge_token_host_path) == token_path

        rejected_reader, rejected_writer = await asyncio.open_connection(
            "127.0.0.1", mount.bridge_port
        )
        rejected_writer.write(b"SMIPC1 " + b"x" * 43 + b"\n")
        await rejected_writer.drain()
        assert await asyncio.wait_for(rejected_reader.read(), timeout=2) == b""
        rejected_writer.close()
        await rejected_writer.wait_closed()

        token = mount.bridge_token_host_path.read_text(encoding="ascii").strip()
        reader, writer = await asyncio.open_connection("127.0.0.1", mount.bridge_port)
        writer.write(f"SMIPC1 {token}\n".encode("ascii"))
        await writer.drain()
        request = ipc_request(
            message_type="activity",
            payload={"kind": "document", "occurred_at": "2025-07-13T00:00:00Z"},
        )
        await write_message(writer, request)
        response = await read_message(reader)
        assert response["ok"] is True
        assert events[0][1:3] == ("activity", request["payload"])
        writer.close()
        await writer.wait_closed()

        await manager.cleanup(command.spec.workspace_id, command.lease.fencing_epoch)
        assert not token_path.exists()
    finally:
        await manager.close()
        shutil.rmtree(ipc_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_portable_ipc_startup_reconcile_removes_stale_bridge_token(
    monkeypatch,
    tmp_path,
):
    """验证启动时的孤儿回收会删除与有效纪元不匹配的过期桥接令牌。"""
    from .workspace_runtime_portable_agent import PortableDockerDesktopIpcManager

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    manager = PortableDockerDesktopIpcManager(
        root=tmp_path / "ipc",
        event_handler=lambda *_args: None,
        clock_milliseconds=lambda: 1_752_355_200_000,
        peer_uid_resolver=lambda _writer: os.getuid(),
        apply_owner=lambda _path, _uid, _gid: None,
    )
    stale_token = (
        manager._bridge_root
        / "123e4567-e89b-12d3-a456-426614174001"
        / "8.token"
    )
    stale_token.parent.mkdir(parents=True, mode=0o700)
    stale_token.write_text("stale\n", encoding="ascii")
    stale_token.chmod(0o400)
    try:
        assert await manager.reconcile_orphans({}) == 0
        assert not stale_token.exists()
    finally:
        await manager.close()


def test_portable_e2e_compiler_rejects_partial_io_throttle_set():
    """验证只出现部分 IO 限流参数被视为生产编译器契约违规。"""
    from .workspace_runtime_portable_agent import (
        remove_host_unsupported_io_throttles,
    )

    with pytest.raises(ValueError, match="incomplete IO throttles"):
        remove_host_unsupported_io_throttles(
            ("docker", "create", "--device-read-bps", "/dev/null:1048576")
        )


def test_portable_e2e_removes_only_the_unix_socket_ipc_volume_mount():
    """验证只摘除 Unix 套接字 IPC 卷挂载，其它卷挂载保持不变。"""
    from .workspace_runtime_portable_agent import remove_portable_ipc_volume_mount

    image = "registry.test/code-server@sha256:" + "a" * 64
    ipc_mount = (
        "type=volume,src=tenon_workspace_runtime_ipc,"
        "dst=/run/tenon,readonly,volume-subpath=workspace/7"
    )
    assert remove_portable_ipc_volume_mount((
        "/usr/bin/docker", "create",
        "--mount", "type=volume,src=workspace,dst=/workspace",
        "--mount", ipc_mount,
        image,
    )) == (
        "/usr/bin/docker", "create",
        "--mount", "type=volume,src=workspace,dst=/workspace",
        image,
    )


def test_portable_agent_tunnel_uses_only_workspace_egress_proxy(monkeypatch):
    """验证可移植 Agent 隧道只使用工作区出口代理作为上游。"""
    from .workspace_runtime_portable_agent import PortableAgentTunnelEndpoint

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    endpoint = PortableAgentTunnelEndpoint(
        bindings=object(),
        control_router=object(),
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    assert endpoint._runtime_upstream_host == "sm-egress-proxy"
    assert endpoint._runtime_upstream_allowed_hosts == frozenset({"sm-egress-proxy"})
    assert endpoint._runtime_upstream_port_resolver(object()) == 8080


@pytest.mark.asyncio
async def test_portable_reconcile_detaches_only_the_test_agent_during_validation(
    monkeypatch,
):
    """验证回收期间先摘除全部测试 Agent 连接，校验后只为存活绑定接回。"""
    from . import workspace_runtime_portable_agent as portable_agent

    workspace_id = "123e4567-e89b-12d3-a456-426614174001"
    stale_workspace_id = "123e4567-e89b-12d3-a456-426614174099"
    calls = []

    async def base_reconcile(_adapter, bindings):
        calls.append(("base", bindings))
        return ()

    async def disconnect(network_name):
        calls.append(("disconnect", network_name))

    async def connect(network_name):
        calls.append(("connect", network_name))

    adapter = object.__new__(portable_agent.PortableDockerRuntimeAdapter)
    adapter._network_prefix = "sm-workspace"
    monkeypatch.setattr(
        portable_agent.ProductionDockerRuntimeAdapter,
        "reconcile",
        base_reconcile,
    )
    monkeypatch.setattr(adapter, "_disconnect_test_agent", disconnect)
    monkeypatch.setattr(adapter, "_connect_test_agent", connect)
    monkeypatch.setattr(
        adapter,
        "_test_agent_network_names",
        lambda: asyncio.sleep(
            0,
            result=(
                f"sm-workspace-{stale_workspace_id}",
                f"sm-workspace-{workspace_id}",
            ),
        ),
    )

    assert await adapter.reconcile({workspace_id: (7, "a" * 64)}) == ()
    assert calls == [
        ("disconnect", f"sm-workspace-{stale_workspace_id}"),
        ("disconnect", f"sm-workspace-{workspace_id}"),
        ("base", {workspace_id: (7, "a" * 64)}),
        ("connect", f"sm-workspace-{workspace_id}"),
    ]


def test_portable_docker_desktop_memory_high_controller_keeps_production_validation(
    monkeypatch,
):
    """验证可移植内存高水位控制器保留生产的参数校验。"""
    from workspace_runtime_agent.runtime import RuntimePolicyError

    from . import workspace_runtime_portable_agent as portable_agent

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    controller = portable_agent.PortableDockerDesktopMemoryHighController()
    controller.apply(
        container_id="a" * 64,
        pid=42,
        memory_high_bytes=1536 * 1024**2,
    )

    with pytest.raises(RuntimePolicyError, match="memory.high request is invalid"):
        controller.apply(
            container_id="not-a-container-id",
            pid=42,
            memory_high_bytes=1536 * 1024**2,
        )


def test_portable_e2e_compiler_matches_production_git_mirror_contract():
    """验证可移植编译器的签名与生产的 Git 镜像契约保持一致。"""
    from inspect import signature

    from .workspace_runtime_portable_agent import PortableDockerRuntimePlanCompiler

    assert "git_mirror_path" in signature(
        PortableDockerRuntimePlanCompiler.compile
    ).parameters


def test_portable_capability_probe_only_emulates_docker_vm_cgroup_v2():
    """验证能力探测只模拟 Docker 虚拟机的 cgroup v2，且不改写入参字典。"""
    from .workspace_runtime_portable_agent import emulate_docker_vm_capabilities

    checks = {
        "container": True,
        "non_root": True,
        "cgroup_v2": False,
        "disk_hard_quota": False,
        "inode_quota": False,
        "io_limit": False,
        "network_namespace": False,
        "reverse_proxy": True,
        "reverse_tunnel": True,
    }

    assert emulate_docker_vm_capabilities(checks) == {
        **checks,
        "cgroup_v2": True,
    }
    assert checks["cgroup_v2"] is False


def test_portable_capability_probe_never_emulates_a_missing_container_runtime():
    """验证容器运行时缺失时绝不模拟能力，而是直接报错。"""
    from .workspace_runtime_portable_agent import emulate_docker_vm_capabilities

    with pytest.raises(RuntimeError, match="container runtime"):
        emulate_docker_vm_capabilities(
            {
                "container": False,
                "non_root": False,
                "cgroup_v2": False,
                "disk_hard_quota": False,
                "inode_quota": False,
                "io_limit": False,
                "network_namespace": False,
                "reverse_proxy": True,
                "reverse_tunnel": True,
            }
        )


def test_portable_agent_policy_uses_an_explicit_host_docker_cli(monkeypatch, tmp_path):
    """验证可移植策略使用显式配置的主机 Docker CLI 路径。"""
    from .workspace_runtime_portable_agent import portable_agent_policy

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    docker = tmp_path / "docker"
    docker.touch()
    docker.chmod(0o755)
    monkeypatch.setenv("WORKSPACE_RUNTIME_DOCKER_EXECUTABLE", str(docker))

    policy = portable_agent_policy(
        runtime_executable=str(docker),
        image_references=(
            (
                "sha256:" + "a" * 64,
                "registry.test/code-server@sha256:" + "a" * 64,
            ),
        ),
        network_name="sm-portable-e2e",
        workspace_root=str(tmp_path / "workspaces"),
        secret_root=str(tmp_path / "secrets"),
        ipc_root=str(tmp_path / "ipc"),
        ipc_volume_name="tenon_workspace_runtime_ipc",
        require_ipc=True,
    )

    assert policy.runtime_executable == str(docker)


def test_portable_agent_policy_rejects_a_different_production_docker_cli(
    monkeypatch, tmp_path
):
    """验证显式 Docker 与生产 Docker 解析结果不一致时拒绝构建策略。"""
    from .workspace_runtime_portable_agent import portable_agent_policy

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    explicit_docker = tmp_path / "explicit" / "docker"
    explicit_docker.parent.mkdir()
    explicit_docker.touch()
    explicit_docker.chmod(0o755)
    production_docker = tmp_path / "production" / "docker"
    production_docker.parent.mkdir()
    production_docker.touch()
    production_docker.chmod(0o755)
    monkeypatch.setenv(
        "WORKSPACE_RUNTIME_DOCKER_EXECUTABLE", str(explicit_docker)
    )

    with pytest.raises(
        RuntimeError,
        match="production Agent Docker executable contract drifted",
    ):
        portable_agent_policy(
            runtime_executable=str(production_docker),
            image_references=(
                (
                    "sha256:" + "a" * 64,
                    "registry.test/code-server@sha256:" + "a" * 64,
                ),
            ),
            network_name="sm-portable-e2e",
            workspace_root=str(tmp_path / "workspaces"),
            secret_root=str(tmp_path / "secrets"),
            ipc_root=str(tmp_path / "ipc"),
            ipc_volume_name="tenon_workspace_runtime_ipc",
            require_ipc=True,
        )


def test_portable_macos_stop_fallback_is_explicit_and_marks_forced_risk(monkeypatch):
    """验证强制停止降级需显式开关，且只改原因不改宽限与身份。"""
    from .workspace_runtime_portable_agent import (
        portable_forced_stop_command,
    )
    from workspace_runtime_contracts import (
        parse_runtime_stop_command,
    )

    command = parse_runtime_stop_command(
        {
            "request_id": "123e4567-e89b-12d3-a456-426614174010",
            "idempotency_key": "portable-stop-0001",
            "lease_id": "123e4567-e89b-12d3-a456-426614174002",
            "workspace_id": "123e4567-e89b-12d3-a456-426614174001",
            "placement_version": 1,
            "fencing_epoch": 7,
            "grace_seconds": 30,
            "reason": "user_requested",
        }
    )

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    monkeypatch.delenv(
        "WORKSPACE_RUNTIME_PORTABLE_FORCE_STOP_WITHOUT_IPC", raising=False
    )
    with pytest.raises(RuntimeError, match="force-stop fallback"):
        portable_forced_stop_command(command)

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_FORCE_STOP_WITHOUT_IPC", "1")
    forced = portable_forced_stop_command(command)

    assert forced.reason == "admin_forced"
    assert forced.grace_seconds == command.grace_seconds
    assert forced.workspace_id == command.workspace_id
    assert command.reason == "user_requested"


def test_preview_acceptance_mode_requires_no_browser_and_is_mutually_exclusive():
    """验证预览验收模式无需浏览器，且与其它模式互斥。"""
    from .test_workspace_runtime_data_plane import _resolve_data_plane_modes

    assert _resolve_data_plane_modes({"WORKSPACE_RUNTIME_PREVIEW_E2E": "1"}) == (True, False, False, False)
    with pytest.raises(ValueError, match="cannot be combined"):
        _resolve_data_plane_modes({"WORKSPACE_RUNTIME_PREVIEW_E2E": "1",
                                   "WORKSPACE_RUNTIME_STOPPED_INVENTORY_E2E": "1"})


@pytest.mark.asyncio
async def test_portable_preview_never_attaches_user_container_to_egress_network(monkeypatch):
    """验证预览环境的用户容器不会被接入出口网络。"""
    from types import SimpleNamespace
    from . import workspace_runtime_portable_agent as portable

    adapter = object.__new__(portable.PortableDockerRuntimeAdapter)
    adapter._egress_network = "sm-workspace-egress"
    calls = []

    async def ensure():
        calls.append("ensure")

    async def connect(network):
        calls.append(("agent", network))

    async def checked(*args, **kwargs):
        calls.append(("container", args))

    monkeypatch.setattr(adapter, "_ensure_egress_network", ensure)
    monkeypatch.setattr(adapter, "_connect_test_agent", connect)
    monkeypatch.setattr(adapter, "_checked", checked)
    plan = SimpleNamespace(network_name="preview-network", argv=("--env", "SM_WORKSPACE_ENV_PREVIEW=1"))
    await adapter._before_runtime_start(plan, "preview-container")
    assert calls == ["ensure", ("agent", "preview-network")]


def test_preview_follows_gateway_canonical_base_path_redirect():
    """验证预览跟随网关规范化基址跳转，并拒绝跳出路由的目标。"""
    from .preview_acceptance import _redirect
    prefix = "/panel/plugins/training/p/workspaces/w/code-server"
    origin = "http://localhost"
    current = _redirect(origin, prefix + "/_session", prefix + "/", prefix)
    assert current == prefix + "/"
    assert _redirect(origin, current, "./?folder=/workspace/project", prefix) == prefix + "/?folder=/workspace/project"
    for target in ("https://other.invalid/path", "../outside", "/"):
        with pytest.raises(AssertionError):
            _redirect(origin, current, target, prefix)


@pytest.mark.asyncio
async def test_portable_agent_preserves_production_ipc_peer_identity(monkeypatch):
    """验证可移植入口保留生产 IPC 管理器，并把 IPC 根固定在容器内卷路径。"""
    from workspace_runtime_agent import main as agent_main
    from . import workspace_runtime_portable_agent as portable

    monkeypatch.setenv("WORKSPACE_RUNTIME_PORTABLE_E2E", "1")
    manager = agent_main.AgentRuntimeIpcManager
    # _run 会替换其它刻意可移植的适配器。收尾时全部还原，且不替换 IPC 管理器、
    # 不 mock 内核对端凭据。
    for name in (
        "FindmntIoDeviceResolver", "DockerRuntimePlanCompiler",
        "AgentRuntimeIpcManager", "AgentTunnelEndpoint", "AgentRuntimePolicy",
        "RuntimeLifecycleManager", "DockerRuntimeAdapter",
        "DockerManagedVolumeHelper", "probe_system",
    ):
        monkeypatch.setattr(agent_main, name, getattr(agent_main, name, None), raising=False)
    config = object()
    monkeypatch.setattr(agent_main, "load_config", lambda: config)
    async def run(received, *, ipc_root):
        assert received is config
        assert ipc_root == Path("/run/workspace-runtime-agent/ipc")
        assert agent_main.AgentRuntimeIpcManager is manager
    monkeypatch.setattr(agent_main, "run", run)
    await portable._run()


@pytest.mark.asyncio
async def test_portable_diagnostic_runner_forwards_renderer_attestation_stdin():
    """验证诊断执行器把有界标准输入原样转发给子进程。"""
    import sys
    from .workspace_runtime_portable_agent import DiagnosticCommandRunner

    # 使用真实的生产委托执行器，不经 shell、不起特权进程。
    source = b"print('renderer-listener-proof')\n"
    result = await DiagnosticCommandRunner().run(
        (sys.executable, "-I", "-S", "-"),
        timeout=5,
        input_bytes=source,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "renderer-listener-proof"
