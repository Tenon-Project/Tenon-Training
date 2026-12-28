"""校验 Runtime Agent 与 Gateway 独立打包后的导入边界与线上契约兼容性。

两个产物各自只打包自己需要的模块，本测试在临时目录中重建这两种布局，
再用隔离子进程验证：Agent 看不到 Gateway 的实现模块、Gateway 看不到
Agent 包，但双方共享同一份 ``workspace_runtime_contracts`` 契约对象。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


def _copy(src: Path, dst: Path) -> None:
    """复制单个文件到目标目录，必要时先创建父目录。

    Args:
        src: 源文件路径。
        dst: 目标文件路径，其父目录不存在时自动创建。

    Returns:
        None。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _standalone_layout(root: Path, *, agent: bool) -> None:
    """在 ``root`` 下重建一份只含单一角色模块的独立打包布局。

    Args:
        root: 布局根目录，作为后续子进程的 ``sys.path`` 首项与工作目录。
        agent: 为 True 时铺设 Runtime Agent 布局（含 ``workspace_git_ssh``
            与 Gateway 的旧传输子集），为 False 时铺设 Gateway 布局。

    Returns:
        None。
    """
    plugin = Path(__file__).resolve().parents[2]
    repo = plugin.parents[3]
    python = plugin / "python"
    for name in ("workspace_runtime_contracts.py", "workspace_runtime_pki.py"):
        _copy(python / name, root / name)
    if agent:
        _copy(python / "workspace_git_ssh.py", root / "workspace_git_ssh.py")
    package = "workspace_runtime_agent" if agent else "workspace_runtime_gateway"
    shutil.copytree(
        python / package, root / package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if agent:
        # Agent 只支持 Gateway 的旧传输子集，而非 Gateway 镜像里的全部
        # 实现模块。若新增仅 Gateway 可用的导入，这里必须失败。
        for name in ("__init__.py", "security.py", "control.py", "tunnel.py"):
            _copy(python / "workspace_runtime_gateway" / name, root / "workspace_runtime_gateway" / name)
    for name in (
        "src/__init__.py", "src/apps/__init__.py", "src/apps/core/__init__.py",
        "src/apps/core/runtime_control/__init__.py",
        "src/apps/core/runtime_control/contracts.py",
        "src/apps/core/runtime_control/reconcile_contracts.py",
        "src/apps/core/runtime_control/volume_contracts.py",
        "src/apps/core/runtime_control/gateway_tickets.py",
    ):
        _copy(repo / name, root / name)


def _run(root: Path, script: str, *args: str) -> str:
    """在 ``root`` 内以隔离子进程执行一段脚本并返回其标准输出。

    使用 ``-I`` 与 ``-B`` 关闭用户 site 目录和字节码写入，确保导入只可能
    来自 ``root`` 中铺设的打包布局。

    Args:
        root: 子进程工作目录，同时插入 ``sys.path`` 首位。
        script: 待执行的 Python 源码。
        *args: 追加到 ``sys.argv`` 的参数。

    Returns:
        子进程的标准输出文本。

    Raises:
        subprocess.CalledProcessError: 子进程返回非零退出码。
        subprocess.TimeoutExpired: 子进程超过 30 秒未结束。
    """
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; sys.path.insert(0, sys.argv.pop(1));\n" + script,
         str(root), *args],
        check=True, capture_output=True, text=True, timeout=30, cwd=root,
    )
    return result.stdout


def test_independent_agent_gateway_import_layouts_and_compatible_wire(tmp_path):
    """验证两种打包布局互不越界导入，且镜像准备请求/结果在线上格式上双向兼容。"""
    agent = tmp_path / "agent"
    gateway = tmp_path / "gateway"
    _standalone_layout(agent, agent=True)
    _standalone_layout(gateway, agent=False)

    request = {
        "host_id": "123e4567-e89b-12d3-a456-426614174004",
        "host_instance_id": "123e4567-e89b-12d3-a456-426614174005",
        "request_id": "123e4567-e89b-12d3-a456-426614174006",
        "image_digest": "sha256:" + "a" * 64,
        "architecture": "x86_64",
    }
    response = _run(agent, """
import importlib.util
import json
from pathlib import Path
import workspace_runtime_agent.main as agent_main
import workspace_runtime_agent.tunnel as agent_tunnel
import workspace_runtime_contracts as shared
assert Path(agent_main.__file__).is_relative_to(Path.cwd())
assert Path(shared.__file__).is_relative_to(Path.cwd())
assert agent_tunnel.RuntimeImagePrepareRequest is shared.RuntimeImagePrepareRequest
assert importlib.util.find_spec("workspace_runtime_gateway.image_preparation") is None
request = shared.RuntimeImagePrepareRequest.parse_wire(json.loads(sys.argv[1]))
print(json.dumps(request.result_wire(state="ready", error_code=None)))
""", json.dumps({"schema_version": 1, "type": "image_prepare", **request}))
    wire_result = json.loads(response)

    verified = _run(gateway, """
import importlib.util
import json
from pathlib import Path
import workspace_runtime_gateway.main as gateway_main
import workspace_runtime_gateway.image_preparation as gateway_contract
import workspace_runtime_contracts as shared
assert Path(gateway_main.__file__).is_relative_to(Path.cwd())
assert Path(shared.__file__).is_relative_to(Path.cwd())
assert importlib.util.find_spec("workspace_runtime_agent") is None
assert gateway_contract.RuntimeImagePrepareRequest is shared.RuntimeImagePrepareRequest
request = gateway_contract.RuntimeImagePrepareRequest.parse(json.loads(sys.argv[1]))
result = json.loads(sys.argv[2])
assert request.parse_result(result)["state"] == "ready"
try:
    request.parse_result({**result, "architecture": "arm64"})
except ValueError:
    pass
else:
    raise AssertionError("A mismatched result must not be accepted")
print("verified")
""", json.dumps(request), json.dumps(wire_result))
    assert verified.strip() == "verified"


def test_panel_start_contract_legacy_and_opt_in_survive_both_packaged_parsers(tmp_path):
    """验证面板启动契约在两种打包解析器之间保持旧格式默认值与显式开启语义一致。

    这里使用真实的中性宿主 DTO 而非手工构造的 Workspace 请求。增量镜像构建
    必须对其已安装的 /opt/workspace-runtime 源码副本再跑一遍同一份线上契约。
    """
    import hashlib

    from src.apps.core.runtime_control.contracts import parse_runtime_spec
    from src.apps.core.runtime_control.tests.test_runtime_contracts import (
        REQUEST_ID, lease_payload, runtime_spec_payload,
    )

    spec = parse_runtime_spec(runtime_spec_payload(secret_files=[])).to_dict()
    legacy = {
        "request_id": REQUEST_ID,
        "idempotency_key": "packaged-start-wire-0001",
        "lease": lease_payload(),
        "spec": spec,
        "spec_sha256": hashlib.sha256(json.dumps(
            spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest(),
    }
    for role in ("agent", "gateway"):
        root = tmp_path / role
        _standalone_layout(root, agent=role == "agent")
        verified = _run(root, """
import hashlib
import json
from pathlib import Path
from src.apps.core.runtime_control import contracts
from workspace_runtime_contracts import parse_runtime_start_command
assert Path(contracts.__file__).is_relative_to(Path.cwd())
assert hashlib.sha256(Path(contracts.__file__).read_bytes()).hexdigest() == sys.argv[2]
legacy = json.loads(sys.argv[1])
for payload, expected in (
    (legacy, False),
    ({**legacy, "require_cached_image": True}, True),
    ({**legacy, "require_cached_image": False}, False),
):
    host = contracts.parse_runtime_start_command(payload)
    assert host.require_cached_image is expected
    gateway = parse_runtime_start_command(payload)
    assert gateway.require_cached_image is expected
    transported = gateway.to_dict()
    assert ("require_cached_image" in transported) is expected
    agent = parse_runtime_start_command(json.loads(json.dumps(transported)))
    assert agent.require_cached_image is expected
    assert agent.spec.workspace_id == gateway.spec.workspace_id
    assert agent.lease.lease_id == gateway.lease.lease_id
print("verified")
""", json.dumps(legacy), hashlib.sha256(Path(
            __import__("src.apps.core.runtime_control.contracts", fromlist=["contracts"]).__file__
        ).read_bytes()).hexdigest())
        assert verified.strip() == "verified"
