"""x86 Linux 真实资源验收 E2E 编排脚本。

在真实 Docker 宿主上创建隔离的出口网络、汇聚容器与两对工作区（出口代理 +
运行时容器），施加内存与设备 IO 限额，依次执行 R40/R41/R42/R44/R45 检查，
最后清理并在前后快照比对中确认没有残留。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Sequence
from uuid import UUID, uuid5


MAXIMUM_OUTPUT = 8 * 1024 * 1024
PYTHON_IMAGE = "python:3.11-slim"
DEFAULT_RUNTIME_IMAGE = "node:20-bookworm-slim"
ALLOWED_HOST = "egress-allow.example.test"
ALLOWED_PORT = 8443
RUNTIME_MEMORY_MAX_BYTES = 256 * 1024**2
# memory.high 是软限流，从不触发 OOM。让验收资源档与 memory.max 足够接近，
# 使有界探针能在同一个维护窗口内同时演练两种控制。
RUNTIME_MEMORY_HIGH_BYTES = 240 * 1024**2


class AcceptanceE2EError(RuntimeError):
    """资源验收流程中的可预期失败。"""

    pass


def run(
    argv: Sequence[str],
    *,
    timeout: int = 120,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """以有界、无 shell 的方式执行一条子进程命令。

    Args:
        argv: 命令参数序列。
        timeout: 超时秒数，取值范围 1 到 1800。
        check: 为 True 时返回码非零即报错。

    Returns:
        子进程完成结果。

    Raises:
        AcceptanceE2EError: 参数非法、输出超出上限，或需要检查而返回码非零时。
    """
    if (
        not argv
        or timeout < 1
        or timeout > 1800
        or not all(
            isinstance(item, str)
            and item
            and "\x00" not in item
            and "\r" not in item
            and "\n" not in item
            for item in argv
        )
    ):
        raise AcceptanceE2EError("E2E command is invalid")
    completed = subprocess.run(
        tuple(argv),
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        shell=False,
    )
    if (
        len(completed.stdout) > MAXIMUM_OUTPUT
        or len(completed.stderr) > MAXIMUM_OUTPUT
    ):
        raise AcceptanceE2EError("E2E command output exceeded the bound")
    if check and completed.returncode != 0:
        detail = completed.stderr.strip()[-2048:]
        raise AcceptanceE2EError(
            f"E2E command failed ({Path(argv[0]).name}): {detail}"
        )
    return completed


class Harness:
    """资源验收执行编排器：准备环境、跑检查、清理并比对快照。"""

    def __init__(
        self,
        *,
        repository_root: Path,
        artifact_dir: Path,
        maintenance_id: str,
        runtime_image: str,
        io_device: Path,
        protected_containers: tuple[str, ...],
    ) -> None:
        """记录编排参数并按维护窗口派生确定性的工作区标识。

        Args:
            repository_root: 仓库根目录。
            artifact_dir: 验收产物输出目录。
            maintenance_id: 维护窗口 ID（UUID）。
            runtime_image: 探针运行时镜像标签。
            io_device: 承载 Docker 数据根的块设备路径。
            protected_containers: 必须保持运行且不得受影响的容器名。
        """
        self.repository_root = repository_root
        self.artifact_dir = artifact_dir
        self.maintenance_id = maintenance_id
        owner = UUID(maintenance_id)
        self.workspace_ids = (
            str(uuid5(owner, "resource-acceptance-workspace-a")),
            str(uuid5(owner, "resource-acceptance-workspace-b")),
        )
        self.runtime_image_tag = runtime_image
        self.io_device = io_device
        self.protected_containers = protected_containers
        self.docker = shutil.which("docker") or ""
        self.openssl = shutil.which("openssl") or ""
        self.work_root = Path("/tmp") / f"sm-resource-acceptance-{maintenance_id}"
        self.created_containers: list[str] = []
        self.created_networks: list[str] = []
        self.created_volumes: list[str] = []
        self.runtime_image_was_present = False
        self.before: dict[str, object] | None = None
        self.protected_before: dict[str, str] = {}

    def execute(self) -> dict[str, object]:
        """执行完整验收流程并返回结构化结果。

        无论中途是否失败都会走清理与快照比对，最终状态由「无失败 + 无清理
        错误 + 快照稳定 + 五项检查全通过」共同决定。

        Returns:
            含状态、宿主信息、检查结果与清理结论的字典。
        """
        self._preconditions()
        self.before = self._snapshot("before")
        self._write_json("snapshot-before.json", self.before)
        failure = ""
        checks: list[dict[str, object]] = []
        plan: dict[str, object] | None = None
        try:
            self._prepare_files()
            runtime_reference, python_reference = self._prepare_images()
            self._prepare_tls()
            self._prepare_preflight(python_reference)
            self._prepare_sink()
            self._prepare_workspace_pairs(runtime_reference)
            plan = self._run_plan()
            for identifier in ("R40", "R41", "R42", "R44", "R45"):
                report = self._run_check(identifier)
                checks.append(report)
                time.sleep(1)
        except BaseException as error:
            failure = f"{type(error).__name__}: {error}"
        cleanup_errors = self._cleanup()
        after = self._snapshot("after")
        self._write_json("snapshot-after.json", after)
        comparison = self._compare_snapshots(self.before, after)
        self._write_json("snapshot-comparison.json", comparison)
        status = (
            "passed"
            if not failure
            and not cleanup_errors
            and comparison["stable"] is True
            and len(checks) == 5
            and all(
                item.get("checks", [{}])[0].get("status") == "passed"
                for item in checks
            )
            else "failed"
        )
        result = {
            "schema_version": 1,
            "status": status,
            "maintenance_window_id": self.maintenance_id,
            "workspace_ids": list(self.workspace_ids),
            "host": {
                "architecture": platform.machine(),
                "platform": sys.platform,
                "docker_version": self._docker_text(
                    "version", "--format", "{{.Server.Version}}"
                ).strip(),
                "cgroup_v2": Path("/sys/fs/cgroup/cgroup.controllers").is_file(),
                "io_device": str(self.io_device),
            },
            "plan_status": plan.get("status") if plan else None,
            "checks": checks,
            "failure": failure,
            "cleanup_errors": cleanup_errors,
            "cleanup_verified": comparison["stable"] is True,
            "snapshot_comparison": comparison,
        }
        self._write_json("result.json", result)
        return result

    def _preconditions(self) -> None:
        """校验平台、Docker、cgroup v2、IO 设备与受保护容器等前置条件。

        Raises:
            AcceptanceE2EError: 任一前置条件不满足时。
        """
        if (
            sys.platform != "linux"
            or platform.machine() not in {"x86_64", "amd64"}
            or not self.docker.startswith("/")
            or not self.openssl.startswith("/")
            or not self.repository_root.is_absolute()
            or not self.repository_root.is_dir()
            or not self.artifact_dir.is_absolute()
            or not self.artifact_dir.is_dir()
            or self.artifact_dir.is_symlink()
            or self.work_root.exists()
            or not self.io_device.is_absolute()
        ):
            raise AcceptanceE2EError("x86 resource acceptance preconditions failed")
        try:
            if str(UUID(self.maintenance_id)) != self.maintenance_id:
                raise ValueError
            device_metadata = self.io_device.stat()
        except (OSError, ValueError) as error:
            raise AcceptanceE2EError("maintenance ID or IO device is invalid") from error
        if not stat.S_ISBLK(device_metadata.st_mode):
            raise AcceptanceE2EError("IO acceptance target is not a block device")
        docker_source = run(
            ("findmnt", "-n", "-o", "SOURCE", "-T", "/var/lib/docker"),
            timeout=10,
        ).stdout.strip()
        parent_name = run(
            ("lsblk", "-n", "-o", "PKNAME", docker_source),
            timeout=10,
        ).stdout.strip()
        accounted_device = (
            docker_source
            if docker_source == str(self.io_device)
            else f"/dev/{parent_name}"
        )
        if accounted_device != str(self.io_device):
            raise AcceptanceE2EError(
                "IO device does not back the Docker data root"
            )
        if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            raise AcceptanceE2EError("cgroup v2 is unavailable")
        if self._docker_text("info", "--format", "{{.CgroupVersion}}").strip() != "2":
            raise AcceptanceE2EError("Docker cgroup v2 is unavailable")
        if self._docker_text("info", "--format", "{{.OSType}}").strip() != "linux":
            raise AcceptanceE2EError("Docker server is not Linux")
        if self._docker_ids(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label=sm.maintenance.id={self.maintenance_id}",
        ):
            raise AcceptanceE2EError("maintenance containers already exist")
        for workspace_id in self.workspace_ids:
            if self._docker_ids(
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
            ):
                raise AcceptanceE2EError("acceptance Workspace already exists")
        for name in self.protected_containers:
            inspected = self._docker_json("inspect", name)
            if (
                not isinstance(inspected, list)
                or len(inspected) != 1
                or inspected[0].get("State", {}).get("Running") is not True
            ):
                raise AcceptanceE2EError(
                    f"protected container is not running: {name}"
                )
            self.protected_before[name] = str(inspected[0]["Id"])

    def _prepare_files(self) -> None:
        """创建工作目录并写入出口汇聚服务的源码。"""
        self.work_root.mkdir(mode=0o700)
        for name in ("enrollment", "runtime-data"):
            (self.work_root / name).mkdir(mode=0o700)
        sink_source = r'''from __future__ import annotations
import http.server
import os
import ssl

class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/upload":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            self.send_error(400)
            return
        maximum = int(os.environ["MAXIMUM_UPLOAD_BYTES"])
        if not 1 <= length <= maximum:
            self.send_error(413)
            return
        remaining = length
        while remaining:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                self.send_error(400)
                return
            remaining -= len(chunk)
        self.send_response(204)
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, format, *args):
        return

server = http.server.HTTPServer(("0.0.0.0", 8443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/run/tls/server.pem", "/run/tls/server.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
'''
        self._write_private(self.work_root / "sink.py", sink_source, 0o600)

    def _prepare_images(self) -> tuple[str, str]:
        """确保探针镜像存在并返回运行时与 Python 镜像的不可变摘要引用。

        Returns:
            ``(运行时镜像引用, Python 镜像引用)`` 二元组。

        Raises:
            AcceptanceE2EError: 探针镜像不是 Linux amd64 时。
        """
        self.runtime_image_was_present = (
            self._docker_completed(
                "image", "inspect", self.runtime_image_tag, check=False
            ).returncode
            == 0
        )
        if not self.runtime_image_was_present:
            self._docker_completed(
                "pull", self.runtime_image_tag, timeout=900
            )
        runtime = self._immutable_reference(self.runtime_image_tag)
        python = self._immutable_reference(PYTHON_IMAGE)
        runtime_value = self._docker_json("image", "inspect", runtime)
        if (
            not isinstance(runtime_value, list)
            or len(runtime_value) != 1
            or runtime_value[0].get("Architecture") != "amd64"
            or runtime_value[0].get("Os") != "linux"
        ):
            raise AcceptanceE2EError("Runtime probe image is not Linux amd64")
        return runtime, python

    def _immutable_reference(self, image: str) -> str:
        """返回镜像的仓库摘要引用。

        Raises:
            AcceptanceE2EError: 镜像没有不可变的仓库摘要时。
        """
        values = self._docker_json(
            "image", "inspect", "--format", "{{json .RepoDigests}}", image
        )
        if (
            not isinstance(values, list)
            or not values
            or not isinstance(values[0], str)
            or "@sha256:" not in values[0]
        ):
            raise AcceptanceE2EError("probe image has no immutable repository digest")
        return values[0]

    def _prepare_tls(self) -> None:
        """签发一天的自签 CA 与服务器证书，并设置各自的读取权限。"""
        ca_key = self.work_root / "ca.key"
        ca_cert = self.work_root / "ca.pem"
        server_key = self.work_root / "server.key"
        server_request = self.work_root / "server.csr"
        server_cert = self.work_root / "server.pem"
        extension = self.work_root / "server.ext"
        self._write_private(
            extension,
            f"subjectAltName=DNS:{ALLOWED_HOST}\nextendedKeyUsage=serverAuth\n",
            0o600,
        )
        run(
            (
                self.openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(ca_key),
                "-out",
                str(ca_cert),
                "-days",
                "1",
                "-subj",
                f"/CN=Tenon acceptance {self.maintenance_id}",
            )
        )
        run(
            (
                self.openssl,
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(server_key),
                "-out",
                str(server_request),
                "-subj",
                f"/CN={ALLOWED_HOST}",
            )
        )
        run(
            (
                self.openssl,
                "x509",
                "-req",
                "-in",
                str(server_request),
                "-CA",
                str(ca_cert),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-out",
                str(server_cert),
                "-days",
                "1",
                "-extfile",
                str(extension),
            )
        )
        for path, mode in (
            (ca_key, 0o600),
            (ca_cert, 0o644),
            (server_key, 0o600),
            (server_cert, 0o644),
        ):
            path.chmod(mode)

    def _prepare_preflight(self, python_reference: str) -> None:
        """写入 Agent 注册环境、镜像目录、部署环境与验收预算文件。

        Args:
            python_reference: Python 探针镜像的不可变引用。
        """
        enrollment = self.work_root / "enrollment"
        shutil.copyfile(self.work_root / "ca.pem", enrollment / "ca.pem")
        shutil.copyfile(self.work_root / "server.pem", enrollment / "agent.pem")
        shutil.copyfile(self.work_root / "server.key", enrollment / "agent.key")
        (enrollment / "ca.pem").chmod(0o644)
        (enrollment / "agent.pem").chmod(0o644)
        (enrollment / "agent.key").chmod(0o600)
        digest = python_reference.rsplit("@", 1)[1]
        host_id = str(uuid5(UUID(self.maintenance_id), "acceptance-host"))
        instance_id = str(uuid5(UUID(self.maintenance_id), "acceptance-host-instance"))
        values = (
            f"WORKSPACE_RUNTIME_HOST_ID={host_id}",
            f"WORKSPACE_RUNTIME_HOST_INSTANCE_ID={instance_id}",
            f"WORKSPACE_RUNTIME_AGENT_DIGEST={digest}",
            "WORKSPACE_GATEWAY_SERVER_NAME=runtime-gateway.example.test",
            "WORKSPACE_GATEWAY_HOST=panel.example.test",
            "WORKSPACE_GATEWAY_CERTIFICATE_SHA256=" + "a" * 64,
            "WORKSPACE_GATEWAY_CONTROL_PORT=8443",
            f"WORKSPACE_RUNTIME_CA_FILE={enrollment / 'ca.pem'}",
            f"WORKSPACE_AGENT_CERTIFICATE_FILE={enrollment / 'agent.pem'}",
            f"WORKSPACE_AGENT_PRIVATE_KEY_FILE={enrollment / 'agent.key'}",
        )
        self._write_private(
            enrollment / "workspace-runtime.env",
            "\n".join(values) + "\n",
            0o600,
        )
        catalog = {
            "schema_version": 1,
            "images": [
                {"digest": digest, "reference": python_reference},
            ],
        }
        self._write_private(
            self.work_root / "image-catalog.json",
            json.dumps(catalog, sort_keys=True) + "\n",
            0o644,
        )
        deployment = (
            f"WORKSPACE_RUNTIME_AGENT_IMAGE={python_reference}\n"
            f"WORKSPACE_RUNTIME_ENROLLMENT_DIR={enrollment}\n"
            f"WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE={self.work_root / 'image-catalog.json'}\n"
            f"WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH={self.work_root / 'runtime-data'}\n"
            "WORKSPACE_RUNTIME_SECURITY_MODE=trusted_single_tenant\n"
        )
        self._write_private(
            self.work_root / "runtime-agent.env", deployment, 0o600
        )
        budget = {
            "schema_version": 1,
            "maintenance_window_id": self.maintenance_id,
            "workspace_ids": list(self.workspace_ids),
            "duration_seconds": 10,
            "sample_interval_ms": 250,
            "host_latency_budget_ms": 1000,
            "peer_latency_budget_ms": 1000,
            "io_throughput_tolerance_percent": 35,
            "io_iops_tolerance_percent": 35,
            "maximum_written_bytes": 256 * 1024**2,
            "maximum_memory_probe_bytes": 384 * 1024**2,
            "egress_throughput_tolerance_percent": 25,
            "maximum_egress_bytes": 32 * 1024**2,
            "allowed_egress_probe_url": (
                f"https://{ALLOWED_HOST}:{ALLOWED_PORT}/upload"
            ),
            "denied_egress_probes": [
                {
                    "category": "private_control_plane",
                    "url": "https://169.254.169.254/latest/meta-data/",
                },
                {"category": "lateral_scan", "url": "https://10.0.0.1/"},
                {
                    "category": "mining_pool",
                    "url": "https://mining-pool.example.test/",
                },
            ],
            "destructive_tests_acknowledged": True,
        }
        self._write_private(
            self.work_root / "budget.json",
            json.dumps(budget, sort_keys=True) + "\n",
            0o600,
        )

    def _prepare_sink(self) -> None:
        """创建出口网络并启动受限的 TLS 上传汇聚容器。"""
        network = f"sm-resource-acceptance-egress-{self.maintenance_id}"
        self._docker_completed(
            "network",
            "create",
            "--driver",
            "bridge",
            "--label",
            f"sm.maintenance.id={self.maintenance_id}",
            network,
        )
        self.created_networks.append(network)
        name = f"sm-resource-acceptance-sink-{self.maintenance_id}"
        self._docker_completed(
            "run",
            "-d",
            "--name",
            name,
            "--label",
            f"sm.maintenance.id={self.maintenance_id}",
            "--read-only",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "32",
            "--memory",
            str(64 * 1024**2),
            "--memory-swap",
            str(64 * 1024**2),
            "--network",
            network,
            "--network-alias",
            ALLOWED_HOST,
            "--mount",
            f"type=bind,src={self.work_root / 'sink.py'},dst=/opt/sink.py,readonly",
            "--mount",
            f"type=bind,src={self.work_root / 'server.pem'},dst=/run/tls/server.pem,readonly",
            "--mount",
            f"type=bind,src={self.work_root / 'server.key'},dst=/run/tls/server.key,readonly",
            "--env",
            f"MAXIMUM_UPLOAD_BYTES={32 * 1024**2}",
            "--entrypoint",
            "/usr/local/bin/python3",
            PYTHON_IMAGE,
            "/opt/sink.py",
        )
        self.created_containers.append(name)
        self._wait_running(name)

    def _prepare_workspace_pairs(self, runtime_reference: str) -> None:
        """为每个工作区创建内部网络、卷、目录初始化容器、出口代理与运行时。

        Args:
            runtime_reference: 运行时镜像的不可变引用。
        """
        egress_network = f"sm-resource-acceptance-egress-{self.maintenance_id}"
        spec_hash = hashlib.sha256(self.maintenance_id.encode("ascii")).hexdigest()
        for workspace_id in self.workspace_ids:
            network = f"sm-workspace-{workspace_id}"
            volume = f"sm-ws-volume-{workspace_id}"
            runtime = f"sm-ws-{workspace_id}-1"
            proxy = f"sm-egress-{workspace_id}-1"
            self._docker_completed(
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                "--label",
                "sm.workspace.network=true",
                "--label",
                f"sm.workspace.id={workspace_id}",
                "--label",
                f"sm.maintenance.id={self.maintenance_id}",
                network,
            )
            self.created_networks.append(network)
            self._docker_completed(
                "volume",
                "create",
                "--label",
                "sm.workspace.managed=true",
                "--label",
                f"sm.workspace.id={workspace_id}",
                "--label",
                f"sm.workspace.volume_id={workspace_id}",
                "--label",
                f"sm.maintenance.id={self.maintenance_id}",
                volume,
            )
            self.created_volumes.append(volume)
            init_name = f"sm-resource-acceptance-init-{workspace_id}"
            self.created_containers.append(init_name)
            init_source = (
                'const fs=require("fs");'
                'for(const p of ["project","home","code-server/config",'
                '"code-server/user-data","code-server/extensions"]){'
                'const q="/workspace/"+p;fs.mkdirSync(q,{recursive:true});'
                'fs.chownSync(q,1000,1000)}'
            )
            self._docker_completed(
                "run",
                "--rm",
                "--name",
                init_name,
                "--label",
                f"sm.maintenance.id={self.maintenance_id}",
                "--network",
                "none",
                "--mount",
                f"type=volume,src={volume},dst=/workspace,volume-nocopy",
                "--entrypoint",
                "node",
                runtime_reference,
                "-e",
                init_source,
            )
            self.created_containers.remove(init_name)
            self._create_proxy(
                name=proxy,
                workspace_id=workspace_id,
                network=network,
                egress_network=egress_network,
                spec_hash=spec_hash,
            )
            self._create_runtime(
                name=runtime,
                workspace_id=workspace_id,
                network=network,
                volume=volume,
                spec_hash=spec_hash,
                runtime_reference=runtime_reference,
            )
        for name in self.created_containers:
            self._wait_running(name)

    def _create_proxy(
        self,
        *,
        name: str,
        workspace_id: str,
        network: str,
        egress_network: str,
        spec_hash: str,
    ) -> None:
        """创建并启动带完整资源限额的出口代理容器，并接入出口网络。"""
        source = (
            self.repository_root
            / "plugins"
            / "training-workspace"
            / "python"
            / "workspace_runtime_agent"
            / "egress_proxy.py"
        )
        self._docker_completed(
            "create",
            "--name",
            name,
            "--label",
            "sm.workspace.egress_proxy=true",
            "--label",
            f"sm.workspace.id={workspace_id}",
            "--label",
            "sm.runtime.epoch=1",
            "--label",
            f"sm.runtime.spec_sha256={spec_hash}",
            "--label",
            f"sm.maintenance.id={self.maintenance_id}",
            "--read-only",
            "--init",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "32",
            "--memory",
            str(64 * 1024**2),
            "--memory-swap",
            str(64 * 1024**2),
            "--cpu-period",
            "100000",
            "--cpu-quota",
            "25000",
            "--ulimit",
            "nofile=1024:1024",
            "--network",
            network,
            "--network-alias",
            "sm-egress-proxy",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=8388608,uid=1000,gid=1000,mode=700",
            "--env",
            f"SM_EGRESS_ALLOWED_HOSTS={ALLOWED_HOST}",
            "--env",
            f"SM_EGRESS_ALLOWED_PORTS={ALLOWED_PORT}",
            "--env",
            f"SM_EGRESS_BPS={1024**2}",
            "--env",
            "SM_EGRESS_MAX_CONNECTIONS=8",
            "--mount",
            f"type=bind,src={source},dst=/opt/workspace-egress-proxy.py,readonly",
            "--entrypoint",
            "/usr/local/bin/python3",
            PYTHON_IMAGE,
            "/opt/workspace-egress-proxy.py",
        )
        self.created_containers.append(name)
        self._docker_completed(
            "network", "connect", egress_network, name
        )
        self._docker_completed("start", name)

    def _create_runtime(
        self,
        *,
        name: str,
        workspace_id: str,
        network: str,
        volume: str,
        spec_hash: str,
        runtime_reference: str,
    ) -> None:
        """创建并启动带内存、CPU、ulimit 与设备 IO 限额的运行时容器。"""
        self._docker_completed(
            "create",
            "--name",
            name,
            "--label",
            "sm.workspace.managed=true",
            "--label",
            f"sm.workspace.id={workspace_id}",
            "--label",
            "sm.runtime.epoch=1",
            "--label",
            f"sm.runtime.spec_sha256={spec_hash}",
            "--label",
            f"sm.runtime.id=acceptance-{workspace_id}",
            "--label",
            "sm.runtime.placement_version=1",
            "--label",
            f"sm.maintenance.id={self.maintenance_id}",
            "--read-only",
            "--init",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            str(RUNTIME_MEMORY_MAX_BYTES),
            "--memory-reservation",
            str(RUNTIME_MEMORY_HIGH_BYTES),
            "--memory-swap",
            str(RUNTIME_MEMORY_MAX_BYTES),
            "--cpu-period",
            "100000",
            "--cpu-quota",
            "25000",
            "--cpu-shares",
            "256",
            "--ulimit",
            "nofile=1024:1024",
            "--ulimit",
            "fsize=536870912:536870912",
            "--ulimit",
            "core=0:0",
            "--network",
            network,
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=16777216,uid=1000,gid=1000,mode=700",
            "--env",
            "NODE_EXTRA_CA_CERTS=/run/secrets/acceptance-ca.pem",
            "--mount",
            f"type=volume,src={volume},dst=/workspace,volume-nocopy",
            "--mount",
            f"type=bind,src={self.work_root / 'ca.pem'},dst=/run/secrets/acceptance-ca.pem,readonly",
            "--device-read-bps",
            f"{self.io_device}:{16 * 1024**2}",
            "--device-write-bps",
            f"{self.io_device}:{4 * 1024**2}",
            "--device-read-iops",
            f"{self.io_device}:512",
            "--device-write-iops",
            f"{self.io_device}:128",
            "--entrypoint",
            "node",
            runtime_reference,
            "-e",
            "setInterval(()=>{},60000)",
        )
        self.created_containers.append(name)
        self._docker_completed("start", name)
        self._wait_running(name)
        self._apply_memory_high(name)

    def _apply_memory_high(self, runtime_name: str) -> None:
        """用一次性宿主命名空间容器调用生产控制器写入 memory.high。"""
        target_id = self._docker_text(
            "inspect", "--format", "{{.Id}}", runtime_name
        ).strip()
        target_pid = self._docker_text(
            "inspect", "--format", "{{.State.Pid}}", runtime_name
        ).strip()
        helper = f"sm-resource-acceptance-cgroup-{runtime_name.removeprefix('sm-ws-')}"
        self.created_containers.append(helper)
        code = (
            "import os;"
            "from workspace_runtime_agent.adapters import CgroupV2MemoryHighController;"
            "CgroupV2MemoryHighController().apply("
            "container_id=os.environ['TARGET_ID'],"
            "pid=int(os.environ['TARGET_PID']),"
            f"memory_high_bytes={RUNTIME_MEMORY_HIGH_BYTES})"
        )
        self._docker_completed(
            "run",
            "--rm",
            "--name",
            helper,
            "--label",
            f"sm.maintenance.id={self.maintenance_id}",
            "--read-only",
            "--network",
            "none",
            "--pid",
            "host",
            "--cgroupns",
            "host",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "DAC_OVERRIDE",
            "--security-opt",
            "no-new-privileges",
            "--mount",
            "type=bind,src=/sys/fs/cgroup,dst=/sys/fs/cgroup",
            "--mount",
            f"type=bind,src={self.repository_root},dst=/opt/tenon,readonly",
            "--env",
            "PYTHONPATH=/opt/tenon/plugins/training-workspace/python:/opt/tenon",
            "--env",
            f"TARGET_ID={target_id}",
            "--env",
            f"TARGET_PID={target_pid}",
            PYTHON_IMAGE,
            "python",
            "-c",
            code,
        )
        self.created_containers.remove(helper)

    def _run_plan(self) -> dict[str, object]:
        """生成资源执行计划并断言其进入可执行状态。

        Returns:
            计划字典。

        Raises:
            AcceptanceE2EError: 计划状态不是可执行时。
        """
        executable = self.repository_root / "plugins/training-workspace/deploy/workspace-runtime-agent/resource_acceptance.py"
        completed = run(
            (
                sys.executable,
                str(executable),
                "--deployment-env",
                str(self.work_root / "runtime-agent.env"),
                "--budget-file",
                str(self.work_root / "budget.json"),
            ),
            timeout=420,
        )
        value = self._json_output(completed.stdout, "execution plan")
        if value.get("status") != "ready_for_execution":
            raise AcceptanceE2EError("resource execution plan is not ready")
        self._write_json("plan.json", value)
        return value

    def _run_check(self, identifier: str) -> dict[str, object]:
        """执行单项资源检查并要求其唯一且通过。

        Args:
            identifier: 检查项标识（如 R40）。

        Returns:
            该检查的 JSON 结果。

        Raises:
            AcceptanceE2EError: 输出非法 JSON，或检查未通过时。
        """
        executable = (
            self.repository_root
            / "plugins/training-workspace/deploy/workspace-runtime-agent/resource_acceptance_executor.py"
        )
        completed = run(
            (
                sys.executable,
                str(executable),
                "--deployment-env",
                str(self.work_root / "runtime-agent.env"),
                "--budget-file",
                str(self.work_root / "budget.json"),
                "--check",
                identifier,
            ),
            timeout=600,
            check=False,
        )
        try:
            value = self._json_output(completed.stdout, identifier)
        except AcceptanceE2EError as error:
            detail = completed.stderr.strip()[-2048:]
            raise AcceptanceE2EError(
                f"{identifier} JSON is invalid: {detail}"
            ) from error
        self._write_json(f"{identifier}.json", value)
        check = value.get("checks")
        if (
            completed.returncode != 0
            or not isinstance(check, list)
            or len(check) != 1
            or check[0].get("id") != identifier
            or check[0].get("status") != "passed"
        ):
            raise AcceptanceE2EError(f"{identifier} did not pass")
        return value

    def _cleanup(self) -> list[str]:
        """按维护窗口标签清理容器、网络、卷、临时目录与拉取过的镜像。

        Returns:
            清理过程中出现的错误描述列表；为空表示清理彻底。
        """
        errors: list[str] = []
        labelled = self._docker_ids(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label=sm.maintenance.id={self.maintenance_id}",
        )
        for target in tuple(dict.fromkeys((*reversed(self.created_containers), *labelled))):
            completed = self._docker_completed("rm", "-f", target, check=False)
            if completed.returncode not in {0, 1}:
                errors.append(f"container:{target}")
        for network in reversed(self.created_networks):
            completed = self._docker_completed(
                "network", "rm", network, check=False
            )
            if completed.returncode not in {0, 1}:
                errors.append(f"network:{network}")
        for volume in reversed(self.created_volumes):
            completed = self._docker_completed(
                "volume", "rm", volume, check=False
            )
            if completed.returncode not in {0, 1}:
                errors.append(f"volume:{volume}")
        if self.work_root.exists():
            if (
                self.work_root.parent != Path("/tmp")
                or self.work_root.name
                != f"sm-resource-acceptance-{self.maintenance_id}"
                or self.work_root.is_symlink()
            ):
                errors.append("temp:unsafe")
            else:
                shutil.rmtree(self.work_root)
        if not self.runtime_image_was_present:
            completed = self._docker_completed(
                "image", "rm", self.runtime_image_tag, check=False, timeout=300
            )
            if completed.returncode not in {0, 1}:
                errors.append(f"image:{self.runtime_image_tag}")
        return errors

    def _snapshot(self, label: str) -> dict[str, object]:
        """采集容器、网络、卷、镜像、进程与临时目录的清单快照。

        Args:
            label: 快照标签（before 或 after）。

        Returns:
            排序后的清单字典。
        """
        containers = []
        ids = self._docker_ids("ps", "-aq", "--no-trunc")
        if ids:
            inspected = self._docker_json("inspect", *ids)
            for item in inspected:
                containers.append(
                    {
                        "id": item["Id"],
                        "name": str(item["Name"]).removeprefix("/"),
                        "image": item["Image"],
                        "running": item["State"]["Running"],
                    }
                )
        network_values = [
            json.loads(line)
            for line in self._docker_text(
                "network", "ls", "--no-trunc", "--format", "{{json .}}"
            ).splitlines()
            if line
        ]
        networks = [
            {
                "id": item.get("ID"),
                "name": item.get("Name"),
                "driver": item.get("Driver"),
                "scope": item.get("Scope"),
            }
            for item in network_values
        ]
        volume_values = [
            json.loads(line)
            for line in self._docker_text(
                "volume", "ls", "--format", "{{json .}}"
            ).splitlines()
            if line
        ]
        volumes = [
            {
                "name": item.get("Name"),
                "driver": item.get("Driver"),
                "scope": item.get("Scope"),
            }
            for item in volume_values
        ]
        image_values = [
            json.loads(line)
            for line in self._docker_text(
                "image",
                "ls",
                "--no-trunc",
                "--digests",
                "--format",
                "{{json .}}",
            ).splitlines()
            if line
        ]
        images = [
            {
                "id": item.get("ID"),
                "repository": item.get("Repository"),
                "tag": item.get("Tag"),
                "digest": item.get("Digest"),
            }
            for item in image_values
        ]
        process_lines = run(
            ("ps", "-eo", "pid=,ppid=,user=,comm=,args="), timeout=10
        ).stdout.splitlines()
        return {
            "label": label,
            "containers": sorted(containers, key=lambda item: item["id"]),
            "networks": sorted(networks, key=lambda item: item.get("id") or ""),
            "volumes": sorted(volumes, key=lambda item: item.get("name") or ""),
            "images": sorted(
                images,
                key=lambda item: (
                    item.get("id") or "",
                    item.get("repository") or "",
                    item.get("tag") or "",
                ),
            ),
            "processes": process_lines,
            "temp_entries": sorted(path.name for path in Path("/tmp").iterdir()),
        }

    def _compare_snapshots(
        self,
        before: dict[str, object],
        after: dict[str, object],
    ) -> dict[str, object]:
        """比对前后快照，判定宿主是否已回到稳定状态。

        Args:
            before: 执行前快照。
            after: 执行后快照。

        Returns:
            含稳定结论与各项比对明细的字典。
        """
        comparisons = {
            field: before[field] == after[field]
            for field in ("containers", "networks", "volumes", "images", "temp_entries")
        }
        before_processes = self._stable_processes(before["processes"])
        after_processes = self._stable_processes(after["processes"])
        comparisons["processes"] = before_processes == after_processes
        protected = {}
        for name, expected_id in self.protected_before.items():
            completed = self._docker_completed("inspect", name, check=False)
            valid = False
            if completed.returncode == 0:
                value = self._json_output(completed.stdout, name)
                valid = (
                    isinstance(value, list)
                    and len(value) == 1
                    and value[0].get("Id") == expected_id
                    and value[0].get("State", {}).get("Running") is True
                )
            protected[name] = valid
        scoped_containers = self._docker_ids(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label=sm.maintenance.id={self.maintenance_id}",
        )
        scoped_networks = tuple(
            name
            for name in self.created_networks
            if self._docker_completed("network", "inspect", name, check=False).returncode
            == 0
        )
        scoped_volumes = tuple(
            name
            for name in self.created_volumes
            if self._docker_completed("volume", "inspect", name, check=False).returncode
            == 0
        )
        no_scoped_process = not any(
            self.maintenance_id in line
            or any(workspace in line for workspace in self.workspace_ids)
            for line in after["processes"]
            if "test_resource_acceptance_x86_e2e.py" not in line
        )
        stable = (
            all(comparisons.values())
            and all(protected.values())
            and not scoped_containers
            and not scoped_networks
            and not scoped_volumes
            and no_scoped_process
            and not self.work_root.exists()
        )
        return {
            "stable": stable,
            "inventory_equal": comparisons,
            "protected_containers_running": protected,
            "scoped_containers_remaining": list(scoped_containers),
            "scoped_networks_remaining": list(scoped_networks),
            "scoped_volumes_remaining": list(scoped_volumes),
            "scoped_processes_absent": no_scoped_process,
            "temporary_root_absent": not self.work_root.exists(),
        }

    def _stable_processes(self, values: object) -> Counter[str]:
        """统计与本验收无关的稳定进程签名，忽略瞬时与内核线程。

        Raises:
            AcceptanceE2EError: 进程快照结构非法时。
        """
        if not isinstance(values, list):
            raise AcceptanceE2EError("process snapshot is invalid")
        result: Counter[str] = Counter()
        for line in values:
            if not isinstance(line, str):
                raise AcceptanceE2EError("process snapshot is invalid")
            fields = line.strip().split(None, 4)
            if (
                len(fields) < 5
                or fields[3] in {"ps", "systemd-udevd"}
                or fields[4].startswith("[")
            ):
                continue
            signature = " ".join(fields[2:])
            if (
                self.maintenance_id in signature
                or any(workspace in signature for workspace in self.workspace_ids)
            ):
                continue
            result[signature] += 1
        return result

    def _wait_running(self, name: str) -> None:
        """等待容器进入运行态，超时则附带日志报错。

        Raises:
            AcceptanceE2EError: 20 秒内容器仍未运行或已退出时。
        """
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            inspected = self._docker_completed(
                "inspect", "--format", "{{.State.Running}}", name, check=False
            )
            if inspected.returncode == 0 and inspected.stdout.strip() == "true":
                return
            time.sleep(0.25)
        logs = self._docker_completed("logs", name, check=False).stderr[-2048:]
        raise AcceptanceE2EError(f"container did not remain running: {name}: {logs}")

    def _docker_ids(self, *args: str) -> tuple[str, ...]:
        """执行 Docker 清单命令并返回非空行元组。"""
        completed = self._docker_completed(*args, check=False)
        if completed.returncode != 0:
            raise AcceptanceE2EError("Docker inventory command failed")
        return tuple(item for item in completed.stdout.splitlines() if item)

    def _docker_json(self, *args: str) -> object:
        """执行 Docker 命令并把标准输出解析为 JSON。"""
        return self._json_output(self._docker_text(*args), "Docker")

    def _docker_text(self, *args: str) -> str:
        """执行 Docker 命令并返回标准输出文本。"""
        return self._docker_completed(*args).stdout

    def _docker_completed(
        self,
        *args: str,
        check: bool = True,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        """以本宿主探测到的 docker 可执行文件运行一条命令。"""
        return run((self.docker, *args), timeout=timeout, check=check)

    @staticmethod
    def _json_output(value: str, field: str) -> object:
        """解析 JSON 文本，失败时给出带字段名的错误。"""
        try:
            return json.loads(value)
        except json.JSONDecodeError as error:
            raise AcceptanceE2EError(f"{field} JSON is invalid") from error

    def _write_json(self, name: str, value: object) -> None:
        """把结果写入产物目录，拒绝越界路径与覆盖已有文件。

        Raises:
            AcceptanceE2EError: 输出路径不在产物目录内或文件已存在时。
        """
        path = self.artifact_dir / name
        if path.parent != self.artifact_dir or path.exists():
            raise AcceptanceE2EError("artifact output path is invalid")
        path.write_text(
            json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
            encoding="ascii",
        )

    @staticmethod
    def _write_private(path: Path, value: str, mode: int) -> None:
        """以独占创建方式写入私有文件，拒绝覆盖与符号链接。

        Raises:
            AcceptanceE2EError: 文件已存在、是符号链接，或写入不完整时。
        """
        if path.exists() or path.is_symlink():
            raise AcceptanceE2EError("private E2E file already exists")
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
            mode,
        )
        try:
            data = value.encode("utf-8")
            if os.write(descriptor, data) != len(data):
                raise AcceptanceE2EError("private E2E file write was incomplete")
        finally:
            os.close(descriptor)


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口：解析参数、执行验收并按结果返回退出码。

    Args:
        argv: 参数序列，缺省读取进程参数。

    Returns:
        验收通过返回 0，失败返回 1。
    """
    parser = argparse.ArgumentParser(
        description="Run real x86 Linux R40/R41/R42/R44/R45 acceptance",
    )
    parser.add_argument("--repository-root", required=True, type=Path)
    parser.add_argument("--artifact-dir", required=True, type=Path)
    parser.add_argument("--maintenance-id", required=True)
    parser.add_argument("--runtime-image", default=DEFAULT_RUNTIME_IMAGE)
    parser.add_argument("--io-device", required=True, type=Path)
    parser.add_argument("--protected-container", action="append", default=[])
    arguments = parser.parse_args(argv)
    try:
        result = Harness(
            repository_root=arguments.repository_root.expanduser().resolve(),
            artifact_dir=arguments.artifact_dir.expanduser().resolve(),
            maintenance_id=arguments.maintenance_id,
            runtime_image=arguments.runtime_image,
            io_device=arguments.io_device,
            protected_containers=tuple(arguments.protected_container),
        ).execute()
    except (OSError, ValueError, AcceptanceE2EError) as error:
        parser.exit(2, f"error: {error}\n")
    json.dump(result, sys.stdout, ensure_ascii=True, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
