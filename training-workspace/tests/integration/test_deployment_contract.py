"""工作区运行时部署契约测试：编排、密钥归属、入口与镜像。

校验 docker compose 与 nginx 配置中网关、Agent、面板与 Nginx 之间的网络与
密钥隔离，镜像构建的中立性与降权要求，以及运行时入口的元数据严格加载。
"""
from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import base64
import json
from pathlib import Path

import pytest
import yaml


ROOT = REPOSITORY_ROOT
RUNTIME_PYTHON_ROOT = (
    ROOT / "src" / "plugins" / "training" / "training-workspace" / "python"
)
GATEWAY_DOCKERFILE = (
    "src/plugins/training/training-workspace/python/workspace_runtime_gateway/Dockerfile"
)
ENTRYPOINT = ROOT / "scripts" / "docker-entrypoint.sh"


def compose(name: str):
    """读取并解析指定的 docker compose 文件。"""
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def test_docker_entrypoint_syncs_explicitly_enabled_panel_local_runtime() -> None:
    """验证容器入口只在显式开启时同步面板本地运行时。"""
    source = ENTRYPOINT.read_text(encoding="utf-8")

    assert "python manage.py prepare_panel" in source
    command = (ROOT / "src/apps/command_tool/management/commands/prepare_panel.py").read_text(encoding="utf-8")
    assert 'os.environ.get("RUNTIME_PANEL_LOCAL_BOOTSTRAP") == "true"' in command
    assert 'call_command("sync_panel_local_runtime"' in command


@pytest.mark.parametrize(
    "filename",
    ("docker-compose.yml", "docker-compose.loongarch.yml"),
)
def test_panel_local_bootstrap_compose_wires_verified_secret_files(
    filename: str,
) -> None:
    """验证面板本地引导所需的证书与目录文件全部以 secrets 文件形式接入。"""
    source = (ROOT / filename).read_text(encoding="utf-8")

    assert (
        "RUNTIME_PANEL_LOCAL_CA_CERTIFICATE_FILE: "
        "/run/secrets/workspace_runtime_ca"
    ) in source
    assert (
        "RUNTIME_PANEL_LOCAL_AGENT_CERTIFICATE_FILE: "
        "/run/secrets/workspace_agent_certificate"
    ) in source
    assert (
        "RUNTIME_PANEL_LOCAL_TRUSTED_HOSTS_FILE: "
        "/run/secrets/workspace_trusted_hosts"
    ) in source
    assert (
        "RUNTIME_PANEL_LOCAL_IMAGE_CATALOG_FILE: "
        "/run/secrets/workspace_runtime_image_catalog"
    ) in source


@pytest.mark.parametrize(
    "filename",
    ("docker-compose.yml", "docker-compose.loongarch.yml"),
)
def test_compose_mounts_runtime_release_public_keyring_only(
    filename: str,
) -> None:
    """验证编排只挂载运行时发布公钥钥匙圈，不含发布私钥。"""
    source = (ROOT / filename).read_text(encoding="utf-8")

    assert (
        "RUNTIME_RELEASE_PUBLIC_KEYS_FILE: "
        "/run/secrets/workspace_runtime_release_public_keys"
    ) in source
    assert "- workspace_runtime_release_public_keys" in source
    assert "workspace_runtime_release_public_keys:" in source
    assert "release-public-keys.json" in source


@pytest.mark.parametrize(
    "filename",
    ("docker-compose.yml", "docker-compose.loongarch.yml"),
)
def test_compose_declares_only_panel_internal_alias_for_runtime_callbacks(
    filename: str,
) -> None:
    """验证运行时回调只使用面板内部别名，且允许主机列表保持收敛。"""
    source = (ROOT / filename).read_text(encoding="utf-8")

    assert (
        "ALLOWED_HOSTS: "
        "'localhost,127.0.0.1,panel-internal,${PANEL_DOMAIN:-localhost}'"
    ) in source
    assert (
        "WORKSPACE_PANEL_RUNTIME_EVENT_URL: "
        "http://panel-internal:8000/_internal/runtime/events"
    ) in source


@pytest.mark.parametrize(
    ("filename", "base_variable", "panel_local_gateway_host", "gateway_ports"),
    [
        (
            "docker-compose.yml",
            "${WORKSPACE_RUNTIME_X86_BASE_IMAGE:?WORKSPACE_RUNTIME_X86_BASE_IMAGE is required}",
            "host.docker.internal",
            ["8443:8443"],
        ),
        (
            "docker-compose.loongarch.yml",
            "${WORKSPACE_RUNTIME_LOONGARCH_BASE_IMAGE:?WORKSPACE_RUNTIME_LOONGARCH_BASE_IMAGE is required}",
            "127.0.0.1",
            ["127.0.0.1:8443:8443"],
        ),
    ],
)
def test_compose_declares_isolated_gateway_and_explicit_panel_local_agent(
    filename, base_variable, panel_local_gateway_host, gateway_ports
):
    """验证网关网络隔离、必填环境变量与面板本地 Agent 的显式受限编排。"""
    document = compose(filename)
    services = document["services"]
    gateway = services["workspace_runtime_gateway"]
    agent = services["workspace_runtime_agent"]

    assert gateway["build"]["dockerfile"] == GATEWAY_DOCKERFILE
    assert gateway["build"]["args"]["BASE_IMAGE"] == base_variable
    assert gateway["command"] == ["python", "-m", "workspace_runtime_gateway.main"]
    # 面板本地 Agent 运行在宿主网络命名空间中。即使可选的公共 Nginx 入口未
    # 运行，它的控制连接也必须有仅回环的端点。
    assert gateway["ports"] == gateway_ports
    assert set(gateway["networks"]) == {
        "workspace_gateway_edge",
        "workspace_control",
        "workspace_runtime_data",
        "workspace_control_ingress",
    }
    assert "workspace_runtime_gateway" in services["nginx"]["depends_on"]
    assert "workspace_gateway_edge" in services["nginx"]["networks"]
    assert "workspace_control" in services["django_app"]["networks"]
    assert "workspace_gateway_edge" not in services["django_app"]["networks"]
    assert "workspace_runtime_data" not in services["django_app"]["networks"]
    assert gateway["environment"]["WORKSPACE_PANEL_RUNTIME_EVENT_URL"] == (
        "http://panel-internal:8000/_internal/runtime/events"
    )
    assert gateway["environment"]["WORKSPACE_GATEWAY_PANEL_ORIGIN"] == (
        "${WORKSPACE_GATEWAY_PANEL_ORIGIN:?WORKSPACE_GATEWAY_PANEL_ORIGIN is required}"
    )
    workspace_origin = (
        "${WORKSPACE_GATEWAY_WORKSPACE_ORIGIN:?WORKSPACE_GATEWAY_WORKSPACE_ORIGIN is required}"
    )
    assert gateway["environment"]["WORKSPACE_GATEWAY_WORKSPACE_ORIGIN"] == workspace_origin
    assert services["nginx"]["environment"]["WORKSPACE_RUNTIME_WORKSPACE_DOMAIN"] == (
        "${WORKSPACE_RUNTIME_WORKSPACE_DOMAIN:?WORKSPACE_RUNTIME_WORKSPACE_DOMAIN is required}"
    )
    assert services["nginx"]["environment"]["WORKSPACE_GATEWAY_WORKSPACE_ORIGIN"] == workspace_origin
    assert services["nginx"]["environment"]["WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE"] == (
        "${WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE:-base_path}"
    )
    assert services["nginx"]["environment"]["WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH"] == (
        "${WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH:-/panel/plugins/training}"
    )

    assert agent["profiles"] == ["workspace-panel-local"]
    assert agent["environment"]["WORKSPACE_RUNTIME_SECURITY_MODE"] == "trusted_single_tenant"
    assert agent["image"] == (
        "${WORKSPACE_RUNTIME_AGENT_IMAGE:?WORKSPACE_RUNTIME_AGENT_IMAGE must use an immutable sha256 digest}"
    )
    assert agent["command"] == ["python", "-m", "workspace_runtime_agent.main"]
    assert agent["user"] == "0:0"
    assert agent["read_only"] is True
    assert "no-new-privileges:true" in agent["security_opt"]
    assert agent["network_mode"] == "host"
    assert agent["pid"] == "host"
    assert agent["cgroup"] == "host"
    assert "networks" not in agent
    assert "ports" not in agent
    assert any(
        mount == "/var/run/docker.sock:/var/run/docker.sock"
        for mount in agent["volumes"]
    )
    assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in agent["volumes"]
    data_root = "${WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH:?WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH is required}"
    assert agent["environment"]["WORKSPACE_RUNTIME_DATA_ROOT"] == data_root
    assert f"{data_root}:{data_root}" in agent["volumes"]
    assert agent["environment"]["WORKSPACE_RUNTIME_IPC_VOLUME_NAME"] == (
        "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:-tenon_workspace_runtime_ipc}"
    )
    assert (
        "Tenon_workspace_runtime_ipc:/run/workspace-runtime-agent/ipc"
        in agent["volumes"]
    )
    assert document["volumes"]["Tenon_workspace_runtime_ipc"]["name"] == (
        "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:-tenon_workspace_runtime_ipc}"
    )
    persistent_mounts = [
        mount
        for mount in agent["volumes"]
        if "docker.sock" not in mount
        and "/sys/fs/cgroup" not in mount
        and not mount.startswith("/run/secrets/")
    ]
    assert persistent_mounts == [
        f"{data_root}:{data_root}",
        "Tenon_workspace_runtime_ipc:/run/workspace-runtime-agent/ipc",
    ]
    assert not any(mount.endswith(":/srv/workspaces") for mount in agent["volumes"])
    assert agent["environment"]["WORKSPACE_GATEWAY_HOST"] == panel_local_gateway_host
    assert agent["environment"]["WORKSPACE_GATEWAY_CONTROL_PORT"] == "8443"
    assert "nginx" in agent["depends_on"]

    for network in (
        "workspace_gateway_edge",
        "workspace_control",
        "workspace_runtime_data",
    ):
        assert document["networks"][network]["internal"] is True
    assert document["networks"]["workspace_control_ingress"] == {}


def test_workspace_services_do_not_share_private_keys_or_docker_socket():
    """验证各服务之间的私钥与 Docker 套接字严格不共享。"""
    document = compose("docker-compose.yml")
    services = document["services"]
    gateway = services["workspace_runtime_gateway"]
    agent = services["workspace_runtime_agent"]

    gateway_secrets = set(gateway["secrets"])
    agent_secrets = set(agent["secrets"])
    assert gateway_secrets == {
        "workspace_control_hmac",
        "workspace_runtime_ca",
        "workspace_gateway_certificate",
        "workspace_gateway_private_key",
        "workspace_ticket_public_keys",
        "workspace_trusted_hosts",
    }
    assert agent_secrets == {
        "workspace_runtime_ca",
        "workspace_agent_certificate",
        "workspace_agent_private_key",
        "workspace_runtime_image_catalog",
    }
    assert "workspace_gateway_private_key" not in agent_secrets
    assert "workspace_agent_private_key" not in gateway_secrets
    assert not any("docker.sock" in mount for mount in gateway.get("volumes", []))
    assert set(services["django_app"].get("secrets", [])) == {
        "workspace_control_hmac",
        "workspace_runtime_ca",
        "workspace_runtime_ca_private_key",
        "workspace_ticket_private_key",
        "workspace_agent_certificate",
        "workspace_trusted_hosts",
        "workspace_runtime_image_catalog",
        "workspace_runtime_release_public_keys",
        "workspace_ingress_proxy_secret",
    }
    assert "workspace_runtime_ca_private_key" not in gateway_secrets
    assert "workspace_runtime_ca_private_key" not in agent_secrets
    for service_name in ("nginx", "gitea"):
        assert "workspace_runtime_ca_private_key" not in set(
            services[service_name].get("secrets", [])
        )
    assert "workspace_ticket_private_key" not in gateway_secrets
    assert "workspace_ticket_public_keys" not in set(
        services["django_app"].get("secrets", [])
    )
    assert "workspace_ticket_private_key" not in agent_secrets
    assert "workspace_ticket_public_keys" not in agent_secrets
    for service_name in ("nginx", "workspace_runtime_agent", "gitea"):
        assert "workspace_control_hmac" not in set(
            services[service_name].get("secrets", [])
        )
    assert "workspace_ingress_proxy_secret" in set(services["nginx"]["secrets"])
    assert "workspace_ingress_proxy_secret" not in gateway_secrets
    assert "workspace_ingress_proxy_secret" not in agent_secrets


@pytest.mark.parametrize(
    "filename", ("docker-compose.yml", "docker-compose.loongarch.yml")
)
def test_workspace_management_secret_is_file_backed_and_control_plane_only(filename):
    """验证管理工作区 HMAC 以文件形式提供，且只授予控制面服务。"""
    document = compose(filename)
    services = document["services"]

    assert document["secrets"]["workspace_control_hmac"]["file"].endswith(
        "/control-hmac"
    )
    assert "workspace_control" in services["django_app"]["networks"]
    assert "workspace_control" in services["workspace_runtime_gateway"]["networks"]
    assert "workspace_control_hmac" in services["django_app"]["secrets"]
    assert "workspace_control_hmac" in services["workspace_runtime_gateway"]["secrets"]


@pytest.mark.parametrize(
    "filename", ("docker-compose.yml", "docker-compose.loongarch.yml")
)
def test_workspace_ticket_signing_key_is_private_to_django(filename):
    """验证票据签名私钥只授予 Django，网关仅拿到公钥集合。"""
    document = compose(filename)
    services = document["services"]

    assert document["secrets"]["workspace_ticket_private_key"]["file"].endswith(
        "/ticket-private-key.pem"
    )
    assert "workspace_ticket_private_key" in services["django_app"]["secrets"]
    assert "workspace_ticket_private_key" not in services[
        "workspace_runtime_gateway"
    ]["secrets"]
    assert "workspace_ticket_private_key" not in services[
        "workspace_runtime_agent"
    ]["secrets"]
    assert "workspace_ticket_public_keys" in services[
        "workspace_runtime_gateway"
    ]["secrets"]


def test_nginx_workspace_subdomain_only_proxies_gateway_data_plane():
    """验证工作区子域名只代理网关数据面，不回流面板也不做鉴权子请求。"""
    template = (ROOT / "deploy/nginx/default.conf").read_text(encoding="utf-8")
    assert "server django_app:8000 resolve;" in template
    start = template.index('server_name "~^ws-[0-9a-f]{32}')
    block = template[start : template.index("\n}", start)]

    assert "proxy_pass http://workspace_runtime_gateway:8080" in block
    assert "proxy_http_version 1.1" in block
    assert "proxy_set_header Upgrade $http_upgrade" in block
    assert "proxy_request_buffering off" in block
    assert "proxy_buffering off" in block
    assert "django_app" not in block
    assert "auth_request" not in block
    assert "location /workspaces/" not in template
    assert "__WORKSPACE_RUNTIME_WORKSPACE_DOMAIN__" in template

    entrypoint = (ROOT / "deploy/nginx/entrypoint.sh").read_text(encoding="utf-8")
    assert "WORKSPACE_RUNTIME_WORKSPACE_DOMAIN" in entrypoint
    assert "WORKSPACE_GATEWAY_WORKSPACE_ORIGIN" in entrypoint
    assert "WORKSPACE_GATEWAY_WORKSPACE_URL_STYLE" in entrypoint
    assert "WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH" in entrypoint
    assert "__WORKSPACE_RUNTIME_WORKSPACE_DOMAIN__" in entrypoint
    assert "__WORKSPACE_RUNTIME_WORKSPACE_ORIGIN__" in entrypoint
    assert "__WORKSPACE_RUNTIME_WORKSPACE_URL_STYLE__" in entrypoint
    assert "__WORKSPACE_RUNTIME_WORKSPACE_BASE_PATH__" in entrypoint


@pytest.mark.parametrize(
    "filename", ("docker-compose.yml", "docker-compose.loongarch.yml")
)
def test_nginx_stream_exposes_only_mtls_runtime_control_passthrough(filename):
    """验证 Nginx 流层只透传双向 TLS 的运行时控制端口，不额外暴露监听。"""
    document = compose(filename)
    nginx = document["services"]["nginx"]
    assert "./deploy/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" in nginx["volumes"]
    assert nginx["ports"] == ["80:80", "443:443"]
    assert nginx["environment"]["WORKSPACE_RUNTIME_CONTROL_DOMAIN"] == (
        "${WORKSPACE_GATEWAY_SERVER_NAME:?WORKSPACE_GATEWAY_SERVER_NAME is required}"
    )
    config = (ROOT / "deploy/nginx/nginx.conf").read_text(encoding="utf-8")
    assert "stream {" in config
    assert "listen 443;" in config
    assert "ssl_preread on;" in config
    assert "proxy_pass $tenon_public_443_upstream;" in config
    assert "server workspace_runtime_gateway:8443;" in config
    assert "listen 2222;" not in config
    assert "listen 8443;" not in config


def test_remote_runtime_agent_compose_is_host_bound_pinned_and_enrollment_backed():
    """验证远端 Agent 编排绑定宿主命名空间、镜像钉摘要且由注册材料驱动。"""
    document = compose("src/plugins/training/training-workspace/deploy/workspace-runtime-agent/docker-compose.yml")
    service = document["services"]["workspace_runtime_agent"]

    assert service["image"] == (
        "${WORKSPACE_RUNTIME_AGENT_IMAGE:?WORKSPACE_RUNTIME_AGENT_IMAGE must use an immutable sha256 digest}"
    )
    assert service["network_mode"] == "host"
    assert service["pid"] == "host"
    assert service["cgroup"] == "host"
    assert "ports" not in service
    assert "networks" not in service
    assert service["read_only"] is True
    assert service["user"] == "0:0"
    assert "no-new-privileges:true" in service["security_opt"]
    assert set(service["cap_add"]) == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
    assert service["environment"]["WORKSPACE_RUNTIME_SECURITY_MODE"] == (
        "${WORKSPACE_RUNTIME_SECURITY_MODE:-trusted_single_tenant}"
    )
    assert service["env_file"] == [
        "${WORKSPACE_RUNTIME_ENROLLMENT_DIR:?WORKSPACE_RUNTIME_ENROLLMENT_DIR is required}/workspace-runtime.env"
    ]
    assert (
        "${WORKSPACE_RUNTIME_ENROLLMENT_DIR:?WORKSPACE_RUNTIME_ENROLLMENT_DIR is required}/ca.pem:/run/secrets/workspace_runtime_ca:ro"
        in service["volumes"]
    )
    assert (
        "${WORKSPACE_RUNTIME_ENROLLMENT_DIR:?WORKSPACE_RUNTIME_ENROLLMENT_DIR is required}/agent.pem:/run/secrets/workspace_agent_certificate:ro"
        in service["volumes"]
    )
    assert (
        "${WORKSPACE_RUNTIME_ENROLLMENT_DIR:?WORKSPACE_RUNTIME_ENROLLMENT_DIR is required}/agent.key:/run/secrets/workspace_agent_private_key:ro"
        in service["volumes"]
    )
    assert (
        "${WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE:?WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE is required}:/run/secrets/workspace_runtime_image_catalog:ro"
        in service["volumes"]
    )
    assert "/var/run/docker.sock:/var/run/docker.sock" in service["volumes"]
    assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in service["volumes"]
    data_root = "${WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH:?WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH is required}"
    assert service["environment"]["WORKSPACE_RUNTIME_DATA_ROOT"] == data_root
    assert f"{data_root}:{data_root}" in service["volumes"]
    assert service["environment"]["WORKSPACE_RUNTIME_IPC_VOLUME_NAME"] == (
        "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:?WORKSPACE_RUNTIME_IPC_VOLUME_NAME is required}"
    )
    assert (
        "WorkspaceRuntime_ipc:/run/workspace-runtime-agent/ipc"
        in service["volumes"]
    )
    assert document["volumes"]["WorkspaceRuntime_ipc"]["name"] == (
        "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:?WORKSPACE_RUNTIME_IPC_VOLUME_NAME is required}"
    )
    assert not any(
        "WORKSPACE_RUNTIME_ROOT_HOST_PATH" in mount
        for mount in service["volumes"]
    )
    assert not any(
        "WORKSPACE_RUNTIME_CONTROL_ROOT_HOST_PATH" in mount
        for mount in service["volumes"]
    )
    assert not any(
        "WORKSPACE_RUNTIME_AGENT_STATE_HOST_PATH" in mount
        for mount in service["volumes"]
    )
    assert not any("enrollment.json" in mount for mount in service["volumes"])


def test_gateway_image_uses_required_base_and_drops_root():
    """验证网关镜像必须提供基础镜像参数、降权到非 root 且带健康检查。"""
    dockerfile = (RUNTIME_PYTHON_ROOT / "workspace_runtime_gateway" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    assert dockerfile.startswith("ARG BASE_IMAGE\nFROM ${BASE_IMAGE}")
    assert "USER 65532:65532" in dockerfile
    assert "COPY --chown=65532:65532" in dockerfile
    assert "BASE_IMAGE must use an immutable sha256 digest" in dockerfile
    assert "django" not in dockerfile.lower()
    assert "HEALTHCHECK" in dockerfile


def test_gateway_image_contains_only_the_host_neutral_runtime_contract_modules():
    """验证网关镜像只复制宿主中立的运行时契约模块，不夹带宿主应用代码。"""
    dockerfile = (RUNTIME_PYTHON_ROOT / "workspace_runtime_gateway" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    for source in (
        "src/apps/__init__.py",
        "src/apps/core/__init__.py",
        "src/apps/core/runtime_control/__init__.py",
        "src/apps/core/runtime_control/contracts.py",
        "src/apps/core/runtime_control/reconcile_contracts.py",
        "src/apps/core/runtime_control/volume_contracts.py",
        "src/apps/core/runtime_control/gateway_tickets.py",
        "src/plugins/training/training-workspace/python/workspace_runtime_contracts.py",
    ):
        assert f"COPY --chown=65532:65532 {source} " in dockerfile


def test_agent_image_is_explicit_privileged_host_service_not_workspace_runtime():
    """验证 Agent 镜像显式声明为特权宿主服务，而非工作区运行时镜像。"""
    dockerfile = (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    assert dockerfile.startswith(
        "ARG BASE_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:"
    )
    assert "\nFROM ${BASE_IMAGE}\n" in dockerfile
    assert "USER 0:0" in dockerfile
    assert "COPY --chown=0:0" in dockerfile
    assert "BASE_IMAGE must use an immutable sha256 digest" in dockerfile
    assert "django" not in dockerfile.lower()
    assert "HEALTHCHECK" in dockerfile


def test_agent_image_contains_only_the_host_neutral_runtime_contract_modules():
    """验证 Agent 镜像只复制宿主中立的运行时契约模块。"""
    dockerfile = (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    for source in (
        "src/apps/__init__.py",
        "src/apps/core/__init__.py",
        "src/apps/core/runtime_control/__init__.py",
        "src/apps/core/runtime_control/contracts.py",
        "src/apps/core/runtime_control/reconcile_contracts.py",
        "src/apps/core/runtime_control/volume_contracts.py",
        "src/apps/core/runtime_control/gateway_tickets.py",
        "src/plugins/training/training-workspace/python/workspace_runtime_contracts.py",
    ):
        assert f"COPY --chown=0:0 {source} " in dockerfile


def test_runtime_services_have_real_module_entrypoints():
    """验证网关与 Agent 都存在真实的模块入口文件。"""
    assert (RUNTIME_PYTHON_ROOT / "workspace_runtime_gateway" / "main.py").is_file()
    assert (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "main.py").is_file()


def test_panel_local_agent_wires_required_ipc_to_tunnel_and_runtime():
    """验证面板本地 Agent 把必需的 IPC 接到隧道与运行时并正确关闭。"""
    source = (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "main.py").read_text(encoding="utf-8")

    assert "AgentRuntimeIpcManager(" in source
    assert "event_handler=forward_runtime_event" in source
    assert "require_ipc=True" in source
    assert "ipcs=runtime_ipcs" in source
    assert "await runtime_ipcs.close()" in source


def test_runtime_entrypoints_strictly_load_public_metadata(tmp_path):
    """验证运行时入口严格加载公钥、受信主机与镜像目录，并拒绝可变镜像引用。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey

    from workspace_runtime_agent.main import load_image_catalog
    from workspace_runtime_agent.runtime import AgentRuntimePolicy
    from workspace_runtime_gateway.main import load_public_keys, load_trusted_hosts

    public_key = MLDSA87PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "keys": [
                    {
                        "key_id": "workspace-key-1",
                        "public_key_base64": base64.b64encode(public_key).decode(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert tuple(load_public_keys(keys)) == ("workspace-key-1",)

    hosts = tmp_path / "hosts.json"
    hosts.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "hosts": [
                    {
                        "host_id": "123e4567-e89b-12d3-a456-426614174004",
                        "host_instance_id": "123e4567-e89b-12d3-a456-426614174005",
                        "certificate_fingerprint_sha256": "a" * 64,
                        "certificate_serial": "42",
                        "status": "ready",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert len(load_trusted_hosts(hosts)) == 1

    digest = "sha256:" + "b" * 64
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "images": [
                    {
                        "digest": digest,
                        "reference": f"registry.internal/code-server@{digest}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    entries = load_image_catalog(catalog)
    AgentRuntimePolicy(
        runtime_executable="/usr/bin/docker",
        image_references=entries,
        network_name="sm-workspace",
    )

    catalog.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "images": [
                    {
                        "digest": digest,
                        "reference": "registry.internal/code-server:latest",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="immutable"):
        AgentRuntimePolicy(
            runtime_executable="/usr/bin/docker",
            image_references=load_image_catalog(catalog),
            network_name="sm-workspace",
        )
