"""Venv Runner 节点插件边界与注册测试。"""
from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT, plugin_paths_for

import asyncio
import importlib.util
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import uuid
import zipfile
from pathlib import Path

import pytest

PANEL_ROOT = REPOSITORY_ROOT


def _resolve_node_repository_root() -> Path:
    """定位 Node 仓库：即本仓仓库内的 node 子模块。"""
    if os.environ.get("TENON_NODE_TEST_ROOT"):
        return Path(os.environ["TENON_NODE_TEST_ROOT"]).resolve()
    return PANEL_ROOT / "node"


NODE_REPOSITORY_ROOT = _resolve_node_repository_root()
if not (NODE_REPOSITORY_ROOT / "node_agent" / "protocol" / "actions.py").is_file():
    pytest.skip("Tenon-Node node/ submodule is unavailable", allow_module_level=True)
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.protocol.actions import get_all_actions
from node_agent.plugins.bundle_installer import NodePluginBundleInstaller
from node_agent.protocol.parsers import parse_plugin_sync
from utils.plugin_manager import NodePluginManager
from src.apps.plugin.core.node_bundle_signing import NodePluginBundleSigner


PLUGIN_ROOT = plugin_paths_for(__file__).root / "node"


def _load_handler_module():
    """从插件目录加载 handler 模块。"""
    handler_path = PLUGIN_ROOT / "handler.py"
    spec = importlib.util.spec_from_file_location("training_runner_venv_node_handler", handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 Venv 节点插件 handler")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ManagedCacheRuntimeStub:
    """托管缓存运行时桩，仅覆盖插件用到的少数方法。"""

    def publish_cache_ready(self, job_id, cache_id, payload):
        """把就绪标记写入缓存目录。"""
        return self.write_json("cache", cache_id, "runtime.json", payload)
    def assert_workload_open(self, workload_id):
        """校验工作区已打开，桩实现直接放行。"""
        return None
    def cache_policy(self):
        """返回默认缓存策略：释放时不丢弃、不指定 uv。"""
        return {"discard_on_release":False,"uv_executable":""}
    def remove(self, scope, resource_id, relative_path=""):
        """桩实现不做实际删除。"""
        return None


def test_signal_ack_is_independent_of_process_exit():
    """信号 ACK 独立于进程退出：派发成功即回执，端口异常原样上抛。"""
    from unittest.mock import AsyncMock
    module = _load_handler_module()
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    runtime = AsyncMock()
    plugin.set_runtime(runtime)
    plugin._send_state = AsyncMock()
    payload = {"job_id": "job-1", "request_id": "signal-1", "pid": 42, "signal": "TERM"}
    result = asyncio.run(plugin.handle_signal(payload))
    assert result["status"] == "signalled" and result["ok"]
    runtime.signal_process.side_effect = RuntimeError("signal rejected")
    with pytest.raises(RuntimeError, match="signal rejected"):
        asyncio.run(plugin.handle_signal(payload))


def test_collect_returns_upload_receipts():
    """collect 动作原样回传运行时的上传回执列表。"""
    from unittest.mock import AsyncMock
    module = _load_handler_module()
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    runtime = AsyncMock()
    receipts = [{"index": 0, "status": "missing"}]
    runtime.upload_files.return_value = receipts
    plugin.set_runtime(runtime)
    plugin._send_state = AsyncMock()
    result = asyncio.run(plugin.handle_collect({
        "job_id": "job-1", "request_id": "transfer1-0", "directory": "workspace/tb-logs", "files": [],
    }))
    assert result == {"receipts": receipts}


def test_manifest_owns_all_runtime_actions() -> None:
    """Venv action 必须全部由节点插件 manifest 声明。"""
    manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    actions = {item["name"]: item for item in manifest["node_actions"]}

    assert set(actions) == {
        "prepare",
        "stage_input_begin",
        "stage_input_chunk",
        "stage_input_finish",
        "cancel_prepare",
        "launch",
        "signal",
        "probe",
        "cleanup",
        "collect",
        "collect_manifest",
        "collect_chunk",
        "output_frame",
        "output_batch",
        "output_ack",
        "state_changed",
        "output",
    }
    for name in ("prepare", "stage_input_begin", "stage_input_chunk", "stage_input_finish", "cancel_prepare", "launch", "signal", "probe", "cleanup", "collect", "collect_manifest", "collect_chunk","output_ack"):
        assert actions[name]["direction"] == "panel_to_node"
        assert actions[name]["handler"].startswith("handle_")
    assert actions["prepare"]["protocol_version"] == 11
    assert all(actions[f"stage_input_{phase}"]["critical"] and
               actions[f"stage_input_{phase}"]["protocol_version"]==1 for phase in ("begin","chunk","finish"))
    for name in ("state_changed", "output", "output_frame", "output_batch"):
        assert actions[name]["direction"] == "node_to_panel"
        assert "handler" not in actions[name]


def test_action_deadlines_cover_panel_and_node():
    """面板与节点两侧的 action 超时都覆盖派发窗口，且不超执行总时长。"""
    import yaml
    from backend.services.lifecycle import _DISPATCH_TIMEOUT_BY_ACTION

    panel = yaml.safe_load((PLUGIN_ROOT.parent / "plugin.yaml").read_text(encoding="utf-8"))
    node = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    deadlines = {action["name"]: action.get("timeout_seconds", 30) for action in panel["node_actions"]}
    limits = {action["name"]: action.get("timeout_seconds", 30) for action in node["node_actions"]}
    for name in ("prepare", "launch", "collect"):
        assert 30 < deadlines[name] <= limits[name]
    for key, seconds in _DISPATCH_TIMEOUT_BY_ACTION.items():
        assert deadlines[key.split(":")[-1]] == seconds
    assert deadlines["prepare"] + deadlines["launch"] < panel["runtime"]["execution_timeout_seconds"]


def test_manifest_keeps_sandbox_enabled() -> None:
    """节点插件不得通过 disable_sandbox 绕过运行时 Port。"""
    manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest.get("disable_sandbox", False) is False
    assert {
        "runtime.workspace",
        "runtime.process",
        "runtime.artifact.download",
        "runtime.artifact.upload",
    }.issubset(set(manifest["permissions"]))


def test_prepare_central_wheels_validate_manifest_and_paths():
    module = _load_handler_module()
    filename = "demo-1-py3-none-any.whl"
    digest = "a" * 64
    item = {"filename": filename, "sha256": digest, "size": 5, "presigned_url": "https://s3.test/demo"}
    payload = {
        "request_id": "req", "job_id": "job", "cache_key": "env", "python_version": "3.11",
        "requirements_url": "https://s3.test/requirements", "requirements_sha256": "b" * 64,
        "wheel_files": [item], "wheelhouse_sha256": hashlib.sha256(f"{filename}:{digest}:5\n".encode()).hexdigest(),
    }
    assert module.parse_prepare_payload(payload)["wheel_files"] == [item]
    for change in ({"filename": "../bad.whl"}, {"sha256": "c" * 64}, {"size": True},
                   {"presigned_url": "file:///tmp/demo"}, {"unknown": "bad"}):
        with pytest.raises(ValueError):
            module.parse_prepare_payload({**payload, "wheel_files": [{**item, **change}]})


def test_prepare_parser_rejects_unknown_fields() -> None:
    """插件业务 payload 必须在插件内严格拒绝未知字段。"""
    module = _load_handler_module()
    with pytest.raises(ValueError, match="unknown prepare fields"):
        module.parse_prepare_payload({
            "request_id": "request-1",
            "job_id": "job-1",
            "python_version": "3.11",
            "cache_key": "cache-1",
            "unexpected": True,
        })


def test_prepare_parser_accepts_strict_dataset_refs_and_rejects_traversal() -> None:
    """数据集引用按严格 schema 解析，文件路径拒绝目录穿越。"""
    module = _load_handler_module()
    base = {
        "request_id": "request-1",
        "job_id": "job-1",
        "python_version": "3.11",
        "cache_key": "cache-1",
        "dataset_version_refs": [{
            "version_id": "00000000-0000-0000-0000-000000000701",
            "content_hash": "d" * 64,
            "files": [{
                "path": "data.yaml",
                "sha256": "a" * 64,
                "size_bytes": 42,
                "presigned_url": "https://objects.invalid/cas/aa/blob?signature=test",
            }],
        }],
    }

    parsed = module.parse_prepare_payload(base)
    assert parsed["dataset_version_refs"][0]["files"][0]["path"] == "data.yaml"

    invalid = json.loads(json.dumps(base))
    invalid["dataset_version_refs"][0]["files"][0]["path"] = "../secret"
    with pytest.raises(ValueError, match="safe relative path"):
        module.parse_prepare_payload(invalid)


def test_node_materializes_dataset_files_inside_owned_workload_scope() -> None:
    """数据集文件按版本目录落盘，下载范围限定在自身工作负载内。"""
    module = _load_handler_module()
    calls = []

    class Runtime(_ManagedCacheRuntimeStub):
        """记录数据集物化调用的运行时桩，不产生真实文件。"""

        def ensure_directory(self, scope, resource_id, relative_path=""):
            """记录一次目录创建请求。"""
            calls.append(("mkdir", scope, resource_id, relative_path))

        async def download(self, *, scope, resource_id, relative_path, url, sha256):
            """记录一次数据集下载请求及其校验摘要。"""
            calls.append(("download", scope, resource_id, relative_path, url, sha256))

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    asyncio.run(plugin._prepare_datasets("job-1", ({
        "version_id": "00000000-0000-0000-0000-000000000701",
        "content_hash": "d" * 64,
        "files": ({
            "path": "images/train/a.jpg",
            "sha256": "a" * 64,
            "size_bytes": 42,
            "presigned_url": "https://objects.invalid/a?signature=test",
        },),
    },)))

    assert calls[-1] == (
        "download",
        "workload",
        "job-1",
        "workspace/datasets/00000000-0000-0000-0000-000000000701/images/train/a.jpg",
        "https://objects.invalid/a?signature=test",
        "a" * 64,
    )


@pytest.mark.parametrize("failure", ["none", "digest", "archive"])
def test_code_preparation_events_follow_real_download_and_extraction(tmp_path: Path, failure: str) -> None:
    """代码准备走真实下载与解包，三种失败分别上报对应阶段事件且不泄漏预签名 URL。"""
    from aiohttp import web
    from node_agent.plugins.runtime_port import NodePluginRuntimePort
    from unittest.mock import AsyncMock
    from utils.security import SecurityError

    module = _load_handler_module()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("train.py", "print('fixture')\n")
    body = b"not a zip" if failure == "archive" else buffer.getvalue()
    digest = "0" * 64 if failure == "digest" else hashlib.sha256(body).hexdigest()
    job = "job-code-log"
    data = {"request_id": "dispatch-" + "a" * 64 + "-prepare", "job_id": job,
            "progress_token": "b" * 32}

    async def scenario() -> None:
        """启动本地对象存储并驱动一次完整的代码准备流程。"""
        app = web.Application()
        async def serve(_request):
            """对所有请求返回同一份预置响应体。"""
            return web.Response(body=body)
        app.router.add_get("/code.zip", serve)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = runner.addresses[0][1]
            runtime = NodePluginRuntimePort(plugin_id="training-runner-venv", websocket=object(),
                config_getter=lambda: {"safe": {"trusted_download_hosts": "127.0.0.1",
                    "allow_insecure_trusted_download_http": True},
                    "plugin_runtime": {"cache_profiles": {
                        "training-runner-venv": {"path": str(tmp_path.resolve() / "cache")},
                    }}},
                permissions=("runtime.workspace", "runtime.artifact.download"),
                capabilities=("workspace", "artifact.download", "archive.extract", "cache.managed"),
                root=tmp_path / "runtime")
            plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
            plugin.set_runtime(runtime)
            plugin.send_to_server = AsyncMock()
            ref = {"presigned_url": f"http://127.0.0.1:{port}/code.zip?secret=fixture-only",
                   "content_hash": digest, "archive_format": "zip"}
            try:
                await plugin._preparation_stage(data, "code")
                if failure == "none":
                    await plugin._prepare_code(job, ref, data=data)
                    assert runtime.exists("workload", job, "workspace/train.py")
                else:
                    with pytest.raises(SecurityError if failure == "digest" else zipfile.BadZipFile):
                        await plugin._prepare_code(job, ref, data=data)
                    assert not runtime.exists("workload", job, "workspace/train.py")
                output = [call.args[1] for call in plugin.send_to_server.await_args_list]
                expected = {"none": ["code", "code_verified", "code_extracted"],
                            "digest": ["code", "code_download_failed"],
                            "archive": ["code", "code_verified", "code_extract_failed"]}[failure]
                assert [event["stage"] for event in output] == expected
                if failure != "digest":
                    assert output[1]["size_bytes"] == len(body)
                if failure != "none":
                    assert output[-1]["stream"] == "stderr"
                assert "fixture-only" not in str(output)
                assert "http://" not in str(output)
            finally:
                await runtime.close()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_launch_resolves_console_entrypoint_only_from_owned_venv() -> None:
    """控制台入口只从已拥有的虚拟环境解析，解释器与脚本同源于该环境。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """只在受管缓存内提供 python 与 yolo 入口的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """仅受管缓存内的两个入口脚本视为存在。"""
            return (scope, resource_id, relative_path) in {
                ("cache", "cache-1", "bin/python"),
                ("cache", "cache-1", "bin/yolo"),
            }

        def resolve_path(self, scope, resource_id, relative_path=""):
            """把相对入口解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}"

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    assert plugin._resolve_launch_argv("job-1", "cache-1", "workspace", "yolo") == (
        "/owned/cache/cache-1/bin/python",
        "/owned/cache/cache-1/bin/yolo",
    )


def test_launch_accepts_full_command_line_entrypoint() -> None:
    """入口命令允许携带参数，首项按工作区脚本解析且参数顺序保持不变。

    面板提交页把整条启动命令写在「入口命令」里（``python train.py --epochs 1``），
    节点若把整串当成单个相对路径，就会去找名为
    ``workspace/python train.py --epochs 1`` 的文件而必然失败。
    """
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """缓存内有 python、工作负载内有 train.py 的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """仅受管缓存的 python 与工作负载脚本视为存在。"""
            return (scope, resource_id, relative_path) in {
                ("cache", "cache-1", "bin/python"),
                ("workload", "job-1", "workspace/train.py"),
            }

        def resolve_path(self, scope, resource_id, relative_path=""):
            """把相对入口解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}"

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    assert plugin._resolve_launch_argv(
        "job-1", "cache-1", "workspace", "python train.py --epochs 1 --imgsz 64",
    ) == (
        "/owned/cache/cache-1/bin/python",
        "/owned/workload/job-1/workspace/train.py",
        "--epochs",
        "1",
        "--imgsz",
        "64",
    )


def test_launch_resolves_venv_python_without_script_argument() -> None:
    """只写解释器时使用 venv 自身 Python，不追加任何解释器路径。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """只承认受管缓存内 venv python 的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """只有受管缓存里的 python 视为存在。"""
            return (scope, resource_id, relative_path) == ("cache", "cache-1", "bin/python")

        def resolve_path(self, scope, resource_id, relative_path=""):
            """把相对路径解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}"

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    assert plugin._resolve_launch_argv("job-1", "cache-1", "workspace", "python -V") == (
        "/owned/cache/cache-1/bin/python",
        "-V",
    )


def test_missing_entry_releases_prepared_workload() -> None:
    """训练入口缺失时报错并释放已准备的工作负载，状态置为失败。"""
    module = _load_handler_module()
    cleaned = []

    class Runtime(_ManagedCacheRuntimeStub):
        """入口缺失场景的运行时桩：缓存元数据可读，任何路径都不存在。"""

        def read_json(self, *args):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}

        def write_json(self, *args):
            """忽略写入。"""
            pass

        def exists(self, *args):
            """任何路径都视为不存在，用于触发入口缺失分支。"""
            return False

        async def cleanup_workload(self, job_id, retain_paths):
            """记录工作负载清理调用及其保留路径。"""
            cleaned.append((job_id, retain_paths))

    async def state(*args, **kwargs):
        """状态回调只接受失败终态。"""
        assert args[2] == "failed"

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    plugin._send_state = state
    with pytest.raises(FileNotFoundError, match="训练入口文件不存在"):
        asyncio.run(plugin.handle_launch({
            "request_id": "request-1", "job_id": "job-1",
            "entrypoint": "nonexistent/entry.py", "args": [], "env": [],
            "working_dir": "workspace", "gpu_indices": [], "timeout_seconds": 60,
            "isolation": {"mode": "restricted"},
        }))
    assert cleaned == [("job-1", ())]


def test_launch_rejects_missing_workspace_script_by_bare_name() -> None:
    """裸名既不在工作区也不是 venv console script 时必须显式失败。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """只承认受管缓存内 venv python 的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """只有受管缓存里的 python 视为存在。"""
            return (scope, resource_id, relative_path) == ("cache", "cache-1", "bin/python")

        def resolve_path(self, scope, resource_id, relative_path=""):
            """把相对路径解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}"

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    with pytest.raises(FileNotFoundError):
        plugin._resolve_launch_argv("job-1", "cache-1", "workspace", "missing.py")


def test_launch_expands_only_owned_workspace_placeholder() -> None:
    """训练参数中的 workspace 占位符只展开为 Runtime Port 返回的受控根。"""
    module = _load_handler_module()

    assert module._expand_workspace_args(
        (
            "data=${SM_WORKSPACE_ROOT}/datasets/version-1/data.yaml",
            "literal=$HOME/secret",
        ),
        "/owned/workload/job-1/workspace",
    ) == (
        "data=/owned/workload/job-1/workspace/datasets/version-1/data.yaml",
        "literal=$HOME/secret",
    )


@pytest.mark.parametrize("root", [r"C:\managed\workload\job-1\workspace", "C:/managed/workload/job-1/workspace", r"\\node\managed\workspace"])
def test_launch_accepts_owned_windows_workspace_paths(root: str) -> None:
    """Windows 运行时返回的绝对工作区可用于参数替换。"""
    module = _load_handler_module()
    assert module._expand_workspace_args(("${SM_WORKSPACE_ROOT}/data",), root) == (root + "/data",)
    with pytest.raises(ValueError):
        module._expand_workspace_args(("${SM_WORKSPACE_ROOT}",), "relative/workspace")


@pytest.mark.parametrize("indices", [[], [2, 4]])
def test_launch_forces_private_home_and_tmp_inside_owned_workspace(indices) -> None:
    """降权工作负载不得回落到共享 /tmp 或不可写的系统 HOME。"""
    module = _load_handler_module()
    launches: list[dict[str, object]] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """校验运行元数据并记录启动调用的运行时桩。"""

        def write_json(self, scope, resource_id, relative_path, payload):
            """断言运行元数据把工作目录固定在 workspace 内。"""
            assert payload["working_dir"] == "workspace"

        def read_json(self, scope, resource_id, relative_path):
            """断言只读取工作负载的运行时元数据并返回缓存标识。"""
            assert (scope, resource_id, relative_path) == ("workload", "job-1", "runtime.json")
            return {"cache_id": "cache-1"}

        def exists(self, scope, resource_id, relative_path=""):
            """仅受管缓存内的 python 与 yolo 视为存在。"""
            return (scope, resource_id, relative_path) in {
                ("cache", "cache-1", "bin/python"),
                ("cache", "cache-1", "bin/yolo"),
            }

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径并去掉尾部分隔符。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}".rstrip("/")

        async def start_process(self, **kwargs):
            """记录启动参数并返回固定进程号。"""
            launches.append(kwargs)
            return {"pid": 1234}

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，只校验动作的同步返回值。"""
        del args, kwargs

    plugin._send_state = ignore_state
    result = asyncio.run(plugin.handle_launch({
        "request_id": "request-1",
        "job_id": "job-1",
        "entrypoint": 'yolo detect train "data=${SM_WORKSPACE_ROOT}/data set/config.yaml" model=/workspace/net.pt',
        "args": ["save=/workspace/out", "literal=$HOME"],
        "env": [
            {"key": "HOME", "value": "/home/untrusted"},
            {"key": "TMPDIR", "value": "/tmp/shared"},
            {"key": "TMP", "value": "/tmp/shared-secondary"},
            {"key": "TEMP", "value": "/tmp/shared-tertiary"},
            {"key": "SM_ASSIGNED_GPU_INDICES", "value": "9"},
            {"key": "CUDA_DEVICE_ORDER", "value": "FASTEST_FIRST"},
        ],
        "working_dir": "workspace",
        "gpu_indices": indices,
        "timeout_seconds": 60,
        "isolation": {"mode": "restricted"},
    }))

    # V3 dispatch 只从动作结果读取 process identity；异步 state_changed
    # 事件可能被宿主丢弃，不能作为唯一回传通道。
    assert result == {"ok": True, "pid": 1234}

    assert launches[0]["argv"][2:] == (
        "detect", "train", "data=/owned/workload/job-1/workspace/data set/config.yaml",
        "model=/owned/workload/job-1/workspace/net.pt", "save=/owned/workload/job-1/workspace/out", "literal=$HOME",
    )
    assert launches[0]["env"]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    allowed = set(launches[0]["isolation"]["env_allowlist"])
    assert {"CUDA_DEVICE_ORDER", "CUDA_VISIBLE_DEVICES", "YOLO_CONFIG_DIR", "MPLCONFIGDIR"} <= allowed
    assert launches[0]["env"]["YOLO_CONFIG_DIR"] == "/owned/workload/job-1/workspace"
    assert launches[0]["env"]["CUDA_VISIBLE_DEVICES"] == ("2,4" if indices else "")
    if indices:
        assert launches[0]["env"]["SM_ASSIGNED_GPU_INDICES"] == "2,4"
        assert "SM_ASSIGNED_GPU_INDICES" in launches[0]["isolation"]["env_allowlist"]
    else:
        assert "SM_ASSIGNED_GPU_INDICES" not in launches[0]["env"]
    assert launches[0]["env"]["HOME"] == "/owned/workload/job-1/workspace"
    assert {key: launches[0]["env"][key] for key in ("TMPDIR", "TMP", "TEMP")} == {"TMPDIR": "/tmp", "TMP": "/tmp", "TEMP": "/tmp"}
    assert {"TMPDIR", "TMP", "TEMP"} <= allowed
    # 与 docker runner 同一契约：入口脚本用 SM_WORKSPACE_ROOT 定位可写工作区。
    # 缺失时按契约编写的训练脚本会退回容器内不存在的绝对路径而失败。
    assert launches[0]["env"]["SM_WORKSPACE_ROOT"] == "/owned/workload/job-1/workspace"
    # 日志归属执行句柄：Panel 侧 monitor 按 exec_handle 读 stdout/stderr 缓冲，
    # 若 event_context 用带 -launch 的 operation id，日志会写到另一个键而丢失。
    # 此处 request_id 无后缀，应原样透传。
    assert launches[0]["event_context"]["request_id"] == "request-1"


@pytest.mark.parametrize(("reason", "expected"), [
    ("launch exploded", "launch exploded"),
    ("创建系统账户失败: 需要以 root/Administrator 运行", "改选支持创建隔离账户的节点"),
])
def test_launch_failure_is_returned_to_panel_instead_of_swallowed(reason, expected) -> None:
    """启动失败必须让动作 RPC 失败，不能只发一条会被丢弃的异步事件。"""
    module = _load_handler_module()
    states: list[str] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """启动即抛错的运行时桩，用于验证失败原因原样回传面板。"""

        def read_json(self, *_args, **_kwargs):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}

        def write_json(self, *_args, **_kwargs):
            """忽略写入。"""
            return None

        def exists(self, *_args, **_kwargs):
            """任何路径都视为不存在。"""
            return False

        def resolve_path(self, scope, resource_id, relative=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative}".rstrip("/")

        async def start_process(self, **_kwargs):
            """抛出调用方指定的启动失败原因。"""
            raise RuntimeError(reason)

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    plugin._resolve_launch_argv = lambda *args, **kwargs: ("/venv/bin/python3",)

    async def state(_request_id, _job_id, status, _phase, **_extra):
        """记录上报的状态值。"""
        states.append(status)

    plugin._send_state = state
    with pytest.raises(RuntimeError, match=expected):
        asyncio.run(plugin.handle_launch({
            "request_id": "request-1",
            "job_id": "job-1",
            "entrypoint": "train.py",
            "args": [],
            "env": [],
            "working_dir": "workspace",
            "gpu_indices": [],
            "timeout_seconds": 60,
            "isolation": {"mode": "restricted"},
        }))
    assert states[-1] == "failed"


def test_prepare_uses_venv_safe_temporary_cache_id() -> None:
    """python -m venv 的目标目录不得包含平台 PATH 分隔符。"""
    module = _load_handler_module()
    cache_ids: list[str] = []
    process_argv: list[tuple[str, ...]] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """记录缓存租约与解释器探测命令的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """只有 bin/python 视为存在。"""
            return relative_path == "bin/python"

        def lease_cache(self, job_id, cache_id, **kwargs):
            """记录租约的缓存标识并返回未持有。"""
            cache_ids.append(cache_id)
            return False

        def release_cache(self, *args, **kwargs):
            """忽略释放。"""
            pass

        def host_executable(self, name):
            """断言只探测 python3.11 并返回宿主路径。"""
            assert name == "python3.11"
            return "/usr/local/bin/python3.11"

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}".rstrip("/")

        async def run_process(self, **kwargs):
            """记录探测命令的 argv 并返回成功退出。"""
            process_argv.append(tuple(kwargs["argv"]))
            return {"exit_code": 0}

        def move(self, *args):
            """忽略移动。"""
            return None

        def write_json(self, *args):
            """忽略写入。"""
            return None

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    asyncio.run(plugin._build_environment(
        "request-1",
        "job-1",
        "a" * 64,
        {
            "python_version": "3.11",
            "cache_key": "cache-1",
            "requirements_url": "",
            "venv_archive_url": "",
        },
    ))

    assert cache_ids
    assert all(os.pathsep not in resource_id for resource_id in cache_ids)
    # Runtime Port 的资源 ID 上限是 128；完整 request_id 拼接曾把长度推到 129
    # 而在节点侧直接判非法（prepare 必失败）。只断言分隔符抓不到该缺陷。
    assert all(len(resource_id) <= 128 for resource_id in cache_ids)
    assert process_argv
    assert process_argv[0][1:4] == ("-m", "venv", "--copies")
    assert process_argv[0][-1] == "/owned/cache/" + "a" * 64
    assert process_argv[0][0] == "/usr/local/bin/python3.11"
    assert process_argv[1][0].endswith("/bin/python")
    assert "expected = (3, 11)" in process_argv[1][-1]


def test_environment_rebuild_reuses_existing_temporary_directory() -> None:
    """同一 request_id 重放时不得先删掉可能仍在使用的临时缓存目录。

    v3 下 prepare 的 operation id 是稳定的 ``dispatch-<hex>-prepare``。面板等待
    超时后重试会重放同一个 request_id；若实现「先删后建」，面板侧超时重试就会
    抹掉节点上 pip 仍在写入的目录。
    """
    module = _load_handler_module()
    touched: list[str] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """按临时环境目录是否已存在切换行为的运行时桩，用于验证环境重建复用。"""

        def __init__(self, *, temporary_present: bool) -> None:
            """记录临时环境目录是否已经存在。"""
            self._temporary_present = temporary_present

        def exists(self, scope, resource_id, relative_path=""):
            """按临时目录存在性决定缓存内路径是否存在。"""
            # 临时环境只是缓存，永远不作为工作负载回执。
            if scope != "cache":
                return False
            return (self._temporary_present and relative_path != "runtime.json") or relative_path == "bin/python"

        def lease_cache(self, job_id, cache_id, **kwargs):
            """临时目录缺失时先记录重建，再记录租约。"""
            if not self._temporary_present:
                touched.append(f"ensure:{cache_id}")
            touched.append(f"lease:{cache_id}")
            return False

        def release_cache(self, job_id, cache_id, discard=False):
            """记录缓存释放。"""
            touched.append(f"release:{cache_id}")

        def remove(self, scope, resource_id, relative_path=""):
            """记录资源删除。"""
            touched.append(f"remove:{resource_id}")

        def host_executable(self, name):
            """断言只探测 python3.11 并返回宿主路径。"""
            assert name == "python3.11"
            return "/usr/local/bin/python3.11"

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}".rstrip("/")

        async def run_process(self, **kwargs):
            """直接返回成功退出，不真正执行解释器。"""
            return {"exit_code": 0}

        def move(self, *args):
            """忽略移动。"""
            return None

        def write_json(self, *args):
            """忽略写入。"""
            return None

    request_id = "dispatch-" + "a" * 64 + "-prepare"
    cache_id = "b" * 64
    payload = {
        "python_version": "3.11",
        "cache_key": "cache-1",
        "requirements_url": "",
        "venv_archive_url": "",
    }

    reused = object.__new__(module.TrainingRunnerVenvNodePlugin)
    reused.set_runtime(Runtime(temporary_present=True))
    asyncio.run(reused._build_environment(request_id, "job-1", cache_id, payload))

    # 已存在的临时目录既不能删也不能重建（正式缓存的原子替换不受影响）。
    temporary_entries = [entry for entry in touched if cache_id not in entry]
    assert len(temporary_entries) == 2
    assert temporary_entries[0].startswith("lease:") and temporary_entries[1].startswith("release:")

    touched.clear()
    fresh = object.__new__(module.TrainingRunnerVenvNodePlugin)
    fresh.set_runtime(Runtime(temporary_present=False))
    asyncio.run(fresh._build_environment(request_id, "job-1", cache_id, payload))

    # 不存在时才创建临时目录（仍然覆盖正式缓存的原子替换路径）。
    temporary_entries = [entry for entry in touched if cache_id not in entry]
    assert any(entry.startswith("ensure:") for entry in temporary_entries)
    assert not any(entry.startswith("remove:") for entry in temporary_entries)


def test_incompatible_symlink_cache_is_rebuilt() -> None:
    """旧 venv symlink 越过 owner 根时应视为缓存未就绪。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """只对 runtime.json 放行、越界路径立即报错的运行时桩。"""

        def exists(self, scope, resource_id, relative_path=""):
            """runtime.json 存在；其余路径抛错以暴露越界访问。"""
            if relative_path == "runtime.json":
                return True
            raise RuntimeError("运行时路径越界: 'bin/python'")

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    assert plugin._cache_ready("cache-1", "3.11") is False


def test_mismatched_venv_never_publishes_ready_marker() -> None:
    """Python 版本校验失败时不得写入就绪标记，直接抛错终止。"""
    module = _load_handler_module()
    operations = []

    class Runtime(_ManagedCacheRuntimeStub):
        """版本不匹配环境的运行时桩：写入就绪标记即判定测试失败。"""

        def exists(self, scope, resource_id, relative_path=""):
            """只有 bin/python 视为存在。"""
            return relative_path == "bin/python"

        def move(self, *args):
            """忽略移动。"""
            pass

        def host_executable(self, name):
            """断言只探测 python3.12 并返回宿主路径。"""
            assert name == "python3.12"
            return "/usr/bin/python3.12"

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}"

        async def run_process(self, **kwargs):
            """版本探测命令返回非零退出码，其余命令成功。"""
            argv = kwargs["argv"]
            operations.append(argv)
            if argv[1:3] == ("-I", "-c"):
                return {"exit_code": 1, "stderr_tail": "Python version mismatch"}
            return {"exit_code": 0}

        def write_json(self, *args):
            """一旦写入就绪标记就直接判定测试失败。"""
            pytest.fail("incompatible environment marked ready")

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    with pytest.raises(RuntimeError, match="Python version mismatch"):
        asyncio.run(plugin._populate_environment("req", "job", "cache", "temp", {
            "python_version": "3.12", "cache_key": "key",
        }))
    assert len(operations) == 2


def test_cache_accepts_only_explicitly_verified_python_version():
    """缓存只有显式验证过目标 Python 版本才算就绪。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """返回固定版本标记的运行时桩，标记内容可由用例改写。"""

        marker = {"python_version": "3.12"}

        def exists(self, *args):
            """任何路径都视为存在。"""
            return True

        def read_json(self, *args):
            """返回类属性中的版本标记。"""
            return self.marker

    runtime = Runtime()
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(runtime)
    assert not plugin._cache_ready("cache", "3.12")
    runtime.marker["verified_python_version"] = "3.10"
    assert not plugin._cache_ready("cache", "3.12")
    runtime.marker["verified_python_version"] = "3.12"
    assert plugin._cache_ready("cache", "3.12")


def test_launch_parser_requires_restricted_isolation() -> None:
    """启动 payload 必须声明受控隔离。"""
    module = _load_handler_module()
    with pytest.raises(ValueError, match="restricted"):
        module.parse_launch_payload({
            "request_id": "request-1",
            "job_id": "job-1",
            "entrypoint": "train.py",
            "args": [],
            "env": [],
            "working_dir": "workspace",
            "gpu_indices": [],
            "timeout_seconds": 60,
            "isolation": {"mode": "none"},
        })


def test_launch_parser_uses_only_sandbox_safe_builtins() -> None:
    """launch 解析不得依赖节点沙箱未放行的 builtins。

    回归背景：节点插件沙箱的受限 builtins 白名单只有 ``isinstance`` /
    ``issubclass``，没有 ``type``。旧实现用 ``type(collect_artifacts) is not
    bool`` 做严格校验，导致每次 launch 都在节点侧抛 ``NameError``，面板只能等
    超时并把确定性拒绝误判成「状态不确定」，任务被永久禁止重放。
    """
    module = _load_handler_module()
    from utils.plugin_manager import NodePluginSandbox

    sandbox = NodePluginSandbox()
    allowed = sandbox.execution_globals("training-runner-venv")["__builtins__"]
    assert "type" not in allowed

    payload = {
        "request_id": "request-1",
        "job_id": "job-1",
        "entrypoint": "train.py",
        "args": [],
        "env": [],
        "working_dir": "workspace",
        "gpu_indices": [],
        "timeout_seconds": 60,
        "isolation": {"mode": "restricted"},
        "collect_artifacts": True,
    }
    compiled = compile(
        "result = parse_launch_payload(payload)",
        "<sandbox-probe>",
        "exec",
    )
    sandbox_globals = sandbox.execution_globals("training-runner-venv")
    sandbox_globals.update({"parse_launch_payload": module.parse_launch_payload, "payload": payload})
    exec(compiled, sandbox_globals)
    assert sandbox_globals["result"]["collect_artifacts"] is True


def test_launch_parser_rejects_non_bool_collect_artifacts() -> None:
    """collect_artifacts 必须是真正的 bool，不接受 0/1 之类的整数。"""
    module = _load_handler_module()
    with pytest.raises(ValueError, match="collect_artifacts"):
        module.parse_launch_payload({
            "request_id": "request-1",
            "job_id": "job-1",
            "entrypoint": "train.py",
            "args": [],
            "env": [],
            "working_dir": "workspace",
            "gpu_indices": [],
            "timeout_seconds": 60,
            "isolation": {"mode": "restricted"},
            "collect_artifacts": 1,
        })


@pytest.mark.parametrize("handler_name", ("handle_prepare", "handle_launch"))
def test_parse_failure_reports_failed_state_instead_of_raising(handler_name: str) -> None:
    """payload 解析失败必须回送 failed，而不是让宿主等超时。

    回归背景：解析逻辑原先在 ``try`` 之外，异常只会让节点回一条通用
    ``节点插件动作被拒绝或执行失败``；插件侧 operation 缓存拿不到终态，
    只能超时并判定「状态不确定」，此后该 dispatch 永久禁止重放。
    """
    module = _load_handler_module()
    sent: list[tuple[str, dict]] = []

    class Plugin:
        """只记录状态上报、丢弃动作回传的插件桩。"""

        async def _send_state(self, request_id, job_id, status, phase, **extra):
            """记录上报的状态与附加载荷。"""
            sent.append((status, {"request_id": request_id, "job_id": job_id, "phase": phase, **extra}))

        async def send_to_server(self, action, data):
            """丢弃动作回传，本用例只校验状态上报。"""
            del action, data

    plugin = Plugin()
    plugin._send_parse_failure = module.TrainingRunnerVenvNodePlugin._send_parse_failure.__get__(plugin)

    asyncio.run(getattr(module.TrainingRunnerVenvNodePlugin, handler_name)(
        plugin, {"request_id": "request-1", "job_id": "job-1", "bogus": 1},
    ))

    assert len(sent) == 1
    status, data = sent[0]
    assert status == "failed"
    assert data["request_id"] == "request-1"
    assert "payload 解析失败" in data["error"]


def test_plugin_manager_loads_explicit_handlers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """通用插件管理器应从 manifest 注册 Venv 插件处理器。"""
    if sys.platform == "darwin":
        # 外部/APFS 上的测试祖先目录可能不满足 Linux 生产环境的归属要求。
        # 不要 mock 新的缓存根、就绪标记或任何真实插件路径。
        original_stat = Path.stat
        outer_parents = set(tmp_path.parents)
        def trusted_test_ancestor(path, *args, **kwargs):
            """对测试祖先目录放宽属主校验，其余路径保持原样。"""
            info = original_stat(path, *args, **kwargs)
            if path in outer_parents:
                values = list(info)
                values[0] &= ~0o022
                values[4] = 0
                return os.stat_result(values)
            return info
        monkeypatch.setattr(Path, "stat", trusted_test_ancestor)
    class Websocket:
        """忽略回传消息的假连接。"""

        async def websocket_send_json(self, payload: dict[str, object]) -> None:
            """测试中忽略回传消息。"""
            del payload

    NodePluginManager.reset()
    monkeypatch.chdir(tmp_path)
    runtime_plugins_root = tmp_path / "plugins"
    archive_stream = io.BytesIO()
    with tarfile.open(fileobj=archive_stream, mode="w:gz") as archive:
        for filename in ("plugin.json", "handler.py"):
            content = PLUGIN_ROOT.joinpath(filename).read_bytes()
            member = tarfile.TarInfo(filename)
            member.size = len(content)
            member.mode = 0o644
            archive.addfile(member, io.BytesIO(content))
    bundle = archive_stream.getvalue()
    node_version = str(json.loads(
        PLUGIN_ROOT.joinpath("plugin.json").read_text(encoding="utf-8")
    )["version"])
    signer = NodePluginBundleSigner.from_seed(bytes(range(32)), key_id="test-publisher")
    sync_request_id = str(uuid.uuid4())
    signature = signer.sign(
        plugin_id="training-runner-venv",
        version=node_version,
        sha256=hashlib.sha256(bundle).hexdigest(),
        size_bytes=len(bundle),
        archive_format="tar.gz",
        sync_request_id=sync_request_id,
        lifetime_seconds=3600,
    )
    payload = parse_plugin_sync({
        "plugin_id": "training-runner-venv",
        "version": node_version,
        "bundle_url": "https://objects.invalid/training-runner-venv.tar.gz",
        "sha256": hashlib.sha256(bundle).hexdigest(),
        "size_bytes": len(bundle),
        "archive_format": "tar.gz",
        "sync_request_id": sync_request_id,
        **signature,
    })
    manager = NodePluginManager()
    manager._plugins_dir = str(runtime_plugins_root)
    config = lambda: {
        "safe": {"trusted_download_hosts": ""},
        "plugin_runtime": {"trusted_signing_keys": [signer.public_key_descriptor()], "cache_profiles":{"training-runner-venv":{"path":str(tmp_path/"managed-cache")}}},
    }
    installer = NodePluginBundleInstaller(
        plugins_root=runtime_plugins_root,
        download_bundle=lambda url, limit: bundle,
    )
    try:
        asyncio.run(installer.install(
            payload,
            manager=manager,
            websocket=Websocket(),
            config_getter=config,
        ))
        assert manager.get_plugin("training-runner-venv") is not None
        assert "plugin:training-runner-venv:prepare" in get_all_actions()
        assert "plugin:training-runner-venv:state_changed" in get_all_actions()
        cancel = get_all_actions()["plugin:training-runner-venv:cancel_prepare"]
        assert cancel.critical is True and cancel.handler_name == "handle_cancel_prepare"
        probe = get_all_actions()["plugin:training-runner-venv:probe"]
        assert probe.protocol_version == 8 and probe.handler_name == "handle_probe"
        assert probe.direction == "panel_to_node" and probe.critical
        for name in ("collect_manifest","collect_chunk"):
            spec = get_all_actions()[f"plugin:training-runner-venv:{name}"]
            assert spec.protocol_version == 1 and spec.critical and spec.direction == "panel_to_node"
    finally:
        manager.unload_plugin("training-runner-venv")
        NodePluginManager.reset()


def test_launch_strips_operation_suffix_for_output_handle() -> None:
    """v3 派发下 output 必须归属执行句柄，而不是带 -launch 的 operation id。

    回归背景：prepare/launch 分离 operation id 后，launch 的 request_id 为
    ``dispatch-<id>-launch``。若 output 事件沿用该 id，Panel 侧 monitor 按
    ``dispatch-<id>`` 读日志缓冲永远读不到，任务完成后日志为空。
    """
    module = _load_handler_module()
    launches: list[dict] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """校验运行元数据并记录启动调用的运行时桩。"""

        def write_json(self, scope, resource_id, relative_path, payload):
            """断言工作目录固定在 workspace 内。"""
            assert payload["working_dir"] == "workspace"

        def read_json(self, *_args, **_kwargs):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}

        def resolve_path(self, scope, resource_id, relative=""):
            """忽略 scope，只按资源标识解析绝对路径。"""
            del scope
            return f"/owned/{resource_id}/{relative}".rstrip("/")

        def exists(self, *_args, **_kwargs):
            """任何路径都视为不存在。"""
            return False

        async def start_process(self, **kwargs):
            """记录启动参数并返回固定进程号。"""
            launches.append(kwargs)
            return {"pid": 4321}

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，只校验动作的同步返回值。"""
        del args, kwargs

    plugin._send_state = ignore_state
    plugin._resolve_launch_argv = lambda *args, **kwargs: ("/venv/bin/python3",)

    asyncio.run(plugin.handle_launch({
        "request_id": "dispatch-abc-launch",
        "job_id": "job-1",
        "entrypoint": "train.py",
        "args": [],
        "env": [],
        "working_dir": "workspace",
        "gpu_indices": [],
        "timeout_seconds": 60,
        "isolation": {"mode": "restricted"},
    }))

    assert launches[0]["event_context"]["request_id"] == "dispatch-abc"


# ---------------------------------------------------------------------------
# 平台用户（user_identity）双层隔离
# ---------------------------------------------------------------------------


def test_launch_ensures_platform_user_and_injects_persistent_home() -> None:
    """携带 user_identity 时必须 ensure 平台用户并把 HOME 指到持久目录。"""
    module = _load_handler_module()
    ensures: list[dict[str, object]] = []
    launches: list[dict[str, object]] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """返回托管平台用户并记录启动调用的运行时桩。"""

        def write_json(self, scope, resource_id, relative_path, payload):
            """忽略写入。"""
            pass

        def remove(self, scope, resource_id, relative_path):
            """忽略删除。"""
            pass

        def read_json(self, scope, resource_id, relative_path):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}

        def exists(self, scope, resource_id, relative_path=""):
            """只承认受管缓存内的 venv python。"""
            # venv python 必须可解析，否则 launch 在 ensure 之前就失败。
            return (scope, resource_id, relative_path) == ("cache", "cache-1", "bin/python")

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}".rstrip("/")

        async def ensure_temporary_user(self, external_key, *, acquire_ref="", **kwargs):
            """记录用户申请参数与配额，并返回托管用户身份。"""
            ensures.append({"external_key": external_key, "ref": acquire_ref, "quota_bytes": kwargs["quota_bytes"]})
            return {
                "username": "smu-abc123",
                "uid": 1501,
                "group_name": "smu-abc123",
                "home_path": "/data/managed_users/training-runner-venv/panel-user-42/home",
                "quota_enforced": False,
            }

        async def start_process(self, **kwargs):
            """记录启动参数并返回固定进程号。"""
            launches.append(kwargs)
            return {"pid": 4321}

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，只校验动作的同步返回值。"""
        del args, kwargs

    plugin._send_state = ignore_state
    asyncio.run(plugin.handle_launch({
        "request_id": "request-1",
        "job_id": "job-1",
        "entrypoint": "python",
        "args": [],
        "env": [],
        "working_dir": "workspace",
        "gpu_indices": [],
        "timeout_seconds": 60,
        "isolation": {"mode": "restricted", "disk_limit_mb": 512},
        "user_identity": "panel-user-42-abcd1234",
    }))

    assert ensures == [{"external_key": "panel-user-42-abcd1234", "ref": "job-1", "quota_bytes": 512 * 1024 * 1024}]
    home = "/data/managed_users/training-runner-venv/panel-user-42/home"
    assert launches[0]["env"]["HOME"] == home
    assert launches[0]["env"]["PIP_CACHE_DIR"] == home + "/.cache/pip"
    assert launches[0]["env"]["HF_HOME"] == home + "/.cache/huggingface"
    # 持久 HOME 必须进隔离白名单，否则 _restricted_env 会把它整个过滤掉。
    allowlist = launches[0]["isolation"]["env_allowlist"]
    for key in ("HOME", "XDG_CACHE_HOME", "PIP_CACHE_DIR", "HF_HOME"):
        assert key in allowlist
    # 平台私有组必须传给隔离层：Runtime Port 在创建任务用户时把任务用户
    # 加入该组（双层隔离的桥）。漏掉会让任务进程写 .cache 时 EACCES
    # （真实容器实测暴露过）。
    assert launches[0]["isolation"]["platform_group"] == "smu-abc123"


def test_launch_failure_releases_platform_user_reference() -> None:
    """launch 失败必须释放引用，不能留下悬空引用让 GC 永远等待。"""
    module = _load_handler_module()
    releases: list[dict[str, object]] = []
    states: list[dict[str, object]] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """启动即失败且记录平台用户释放的运行时桩。"""

        def write_json(self, scope, resource_id, relative_path, payload):
            """忽略写入。"""
            pass

        def remove(self, scope, resource_id, relative_path):
            """忽略删除。"""
            pass

        def read_json(self, scope, resource_id, relative_path):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}

        def exists(self, scope, resource_id, relative_path=""):
            """只承认受管缓存内的 venv python。"""
            return (scope, resource_id, relative_path) == ("cache", "cache-1", "bin/python")

        def resolve_path(self, scope, resource_id, relative_path=""):
            """解析为受管归属目录下的绝对路径。"""
            return f"/owned/{scope}/{resource_id}/{relative_path}".rstrip("/")

        async def ensure_temporary_user(self, external_key, *, acquire_ref="", **kwargs):
            """返回固定的托管平台用户身份。"""
            return {"username": "smu-abc", "group_name": "smu-abc", "home_path": "/data/home", "uid": 1, "quota_enforced": False}

        async def release_temporary_user(self, external_key, *, ref="", **kwargs):
            """记录用户引用释放并返回成功。"""
            releases.append({"external_key": external_key, "ref": ref})
            return {"released": True}

        async def start_process(self, **kwargs):
            """抛出启动失败，用于验证引用回收。"""
            raise RuntimeError("boom")

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def collect_state(request_id, job_id, status, phase, **extra):
        """收集状态与阶段，供最后一条终态断言使用。"""
        states.append({"status": status, "phase": phase})

    plugin._send_state = collect_state
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(plugin.handle_launch({
            "request_id": "request-1",
            "job_id": "job-1",
            "entrypoint": "python",
            "args": [],
            "env": [],
            "working_dir": "workspace",
            "gpu_indices": [],
            "timeout_seconds": 60,
            "isolation": {"mode": "restricted"},
            "user_identity": "panel-user-42-abcd1234",
        }))

    assert releases == [{"external_key": "panel-user-42-abcd1234", "ref": "job-1"}]
    assert states[-1]["status"] == "failed"


def test_cleanup_releases_platform_user_from_metadata() -> None:
    """cleanup 后从 workload 元数据取回身份并释放引用。"""
    module = _load_handler_module()
    releases: list[dict[str, object]] = []
    cleanups: list[object] = []

    class Runtime(_ManagedCacheRuntimeStub):
        """从运行元数据还原平台用户身份并释放引用的运行时桩。"""

        def exists(self, scope, resource_id, relative_path):
            """只有工作负载作用域的路径视为存在。"""
            return scope == "workload"

        def write_json(self, scope, resource_id, relative_path, payload):
            """忽略写入。"""
            pass

        def remove(self, scope, resource_id, relative_path):
            """忽略删除。"""
            pass

        def read_json(self, scope, resource_id, relative_path):
            """返回带平台用户身份标识的运行元数据。"""
            return {"cache_id": "cache-1", "user_identity": "panel-user-42-abcd1234"}

        async def cleanup_workload(self, workload_id, retain_paths):
            """记录工作负载清理并返回保留路径为空。"""
            cleanups.append(workload_id)
            return {"workload_id": workload_id, "retained_paths": ()}

        async def release_temporary_user(self, external_key, *, ref="", **kwargs):
            """记录用户引用释放并返回成功。"""
            releases.append({"external_key": external_key, "ref": ref})
            return {"released": True}

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，只校验动作的同步返回值。"""
        del args, kwargs

    plugin._send_state = ignore_state
    asyncio.run(plugin.handle_cleanup({
        "request_id": "request-1",
        "job_id": "job-1",
        "retain_artifacts": False,
    }))

    assert cleanups == ["job-1"]
    assert releases == [{"external_key": "panel-user-42-abcd1234", "ref": "job-1"}]


def test_bound_cleanup_only_returns_proof_to_host_supervisor() -> None:
    """带 attempt 绑定的 cleanup 只向宿主 supervisor 回执，不发广播状态事件。"""
    from unittest.mock import AsyncMock
    module = _load_handler_module()
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    runtime = AsyncMock()
    runtime.exists = lambda *_args: False
    plugin.set_runtime(runtime)
    plugin._send_state = AsyncMock()
    result = asyncio.run(plugin.handle_cleanup({
        "request_id": "request-1", "job_id": "job-1",
        "attempt_id": "dispatch-" + "b" * 64, "attempt_generation": 7,
    }))
    assert result == {"ok": True, "cleaned": True, "job_id": "job-1",
                      "attempt_id": "dispatch-" + "b" * 64, "attempt_generation": 7}
    plugin._send_state.assert_not_awaited()


def test_launch_parser_rejects_forged_user_identity() -> None:
    """user_identity 中的路径片段必须在校验层拒绝。"""
    module = _load_handler_module()
    for bad in ("../escape", "a/../b", ".", ".."):
        with pytest.raises(ValueError):
            module.parse_launch_payload({
                "request_id": "request-1",
                "job_id": "job-1",
                "entrypoint": "python",
                "args": [],
                "env": [],
                "working_dir": "workspace",
                "gpu_indices": [],
                "timeout_seconds": 60,
                "isolation": {"mode": "restricted"},
                "user_identity": bad,
            })


@pytest.mark.parametrize("fail_first_release", [False, True])
def test_cleanup_keeps_reference_recoverable_after_real_workspace_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_first_release: bool,
) -> None:
    """真实 Port 删除工作区后仍能释放引用，失败重试使用保留下来的身份。"""
    from node_agent.plugins.runtime_port import NodePluginRuntimePort

    module = _load_handler_module()
    releases: list[tuple[str, str]] = []
    states: list[str] = []

    class Websocket:
        """记录动作不依赖真实连接。"""

        async def websocket_send_json(self, payload: dict[str, object]) -> None:
            """本用例不发送网络消息。"""
            del payload

    async def scenario() -> None:
        """执行清理并在引用释放失败后重复同一请求。"""
        port = NodePluginRuntimePort(
            plugin_id="training-runner-venv", websocket=Websocket(),
            config_getter=lambda: {"plugin_runtime": {"data_root": str(tmp_path)}},
            permissions=("runtime.workspace",), capabilities=("workspace",), root=tmp_path,
        )
        port.write_json("workload", "job-1", "runtime.json", {
            "cache_id": "cache-1", "user_identity": "panel-user-42-abcd1234",
        })

        async def release(external_key: str, *, ref: str = "") -> dict[str, object]:
            """模拟可重试的引用存储故障，不修改宿主账户。"""
            releases.append((external_key, ref))
            if fail_first_release and len(releases) == 1:
                raise RuntimeError("reference store unavailable")
            return {"released": True}

        async def state(request_id: str, job_id: str, status: str, phase: str, **extra: object) -> None:
            """记录对外清理结论。"""
            del request_id, job_id, phase, extra
            states.append(status)

        monkeypatch.setattr(port, "_cleanup_workload_user", lambda _: None)
        monkeypatch.setattr(port, "release_temporary_user", release)
        plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
        plugin.set_runtime(port)
        plugin._send_state = state
        payload = {"request_id": "cleanup-1", "job_id": "job-1", "retain_artifacts": False}
        if fail_first_release:
            with pytest.raises(RuntimeError, match="reference store unavailable"):
                await plugin.handle_cleanup(payload)
        else:
            await plugin.handle_cleanup(payload)
        assert not port.exists("workload", "job-1", "runtime.json")
        if fail_first_release:
            assert states == ["failed"]
            assert port.read_json("retained", "job-1", module._USER_REFERENCE_FILE)["user_identity"] == "panel-user-42-abcd1234"
            await plugin.handle_cleanup(payload)
        assert states[-1] == "cleaned"
        assert not port.exists("retained", "job-1", module._USER_REFERENCE_FILE)
        assert releases == [("panel-user-42-abcd1234", "job-1")] * (2 if fail_first_release else 1)
        await plugin.handle_cleanup(payload)
        assert len(releases) == (2 if fail_first_release else 1)
        await port.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("working_dir", ["workspace", "jobs/train"])
def test_cleanup_retains_real_training_outputs_before_workspace_volume_removal(tmp_path, monkeypatch, working_dir) -> None:
    """保留产物的清理先摘出训练输出，再删除工作区目录。"""
    from node_agent.plugins.runtime_port import NodePluginRuntimePort

    module = _load_handler_module()

    class Websocket:
        """本用例不使用真实连接的假 WebSocket。"""

        async def websocket_send_json(self, payload):
            """本用例不使用真实连接。"""
            pass

    async def scenario():
        """在真实 Port 上执行保留产物的清理并校验目录状态。"""
        port = NodePluginRuntimePort(
            plugin_id="training-runner-venv", websocket=Websocket(),
            config_getter=lambda: {"plugin_runtime": {"data_root": str(tmp_path)}},
            permissions=("runtime.workspace",), capabilities=("workspace",), root=tmp_path,
        )
        port.write_json("workload", "job-1", "runtime.json", {"working_dir": working_dir})
        for name in ("outputs", "checkpoints", "artifacts"):
            directory = Path(port.ensure_directory("workload", "job-1", f"{working_dir}/{name}"))
            (directory / "result.bin").write_bytes(name.encode())
        released = []

        def release(root):
            """校验保留区已有产物副本后再删除工作区目录。"""
            for name in ("outputs", "checkpoints", "artifacts"):
                target = Path(port.resolve_path("retained", "job-1", f"{working_dir}/{name}/result.bin"))
                assert target.read_bytes() == name.encode()
            released.append(root)
            shutil.rmtree(root / working_dir)

        monkeypatch.setattr(port._system_users, "release_workload_quota", release)
        monkeypatch.setattr(port, "_cleanup_workload_user", lambda _: None)
        plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
        plugin.set_runtime(port)
        states = []

        async def state(request_id, job_id, status, phase, **extra):
            """记录清理动作对外给出的状态。"""
            states.append(status)

        plugin._send_state = state
        await plugin.handle_cleanup({"request_id": "cleanup-1", "job_id": "job-1", "retain_artifacts": True})
        assert states == ["cleaned"]
        assert len(released) == 1
        assert not Path(port.resolve_path("workload", "job-1", "")).exists()
        await port.close()

    asyncio.run(scenario())


def test_probe_returns_terminal_state_synchronously() -> None:
    """Monitor 依赖 probe 动作结果判定终态，不能只依赖异步状态事件。"""
    module = _load_handler_module()

    class Runtime(_ManagedCacheRuntimeStub):
        """同步返回终态的探针运行时桩。"""

        async def probe_process(self, workload_id, pid):
            """断言探测目标为固定工作负载与进程号，并返回已完成终态。"""
            assert (workload_id, pid) == ("job-1", 179)
            return {"status": "completed", "exit_code": 0, "finished_at": 1796830000}

    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())

    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，只校验动作的同步返回值。"""
        del args, kwargs

    plugin._send_state = ignore_state
    result = asyncio.run(plugin.handle_probe({
        "request_id": "request-1",
        "job_id": "job-1",
        "pid": 179,
    }))
    assert result == {
        "ok": True,
        "pid": 179,
        "status": "completed",
        "exit_code": 0,
        "finished_at": 1796830000,
    }


def test_probe_returns_attributed_resource_fields_synchronously():
    """probe 同步返回带归属的资源用量字段，供监控直接落盘。"""
    module = _load_handler_module()
    resource = {"resource_scope": "cgroup", "cpu_usage_pct": 80.0, "memory_used_bytes": 123456,
                "memory_limit_bytes": 67108864, "disk_read_bytes": 4096, "disk_write_bytes": 8192,
                "network_rx_bytes": None, "network_tx_bytes": 123}
    class Runtime(_ManagedCacheRuntimeStub):
        """运行中状态并附带归属资源字段的探针运行时桩。"""

        async def probe_process(self, workload_id, pid):
            """返回运行中状态并展开被测资源字段。"""
            return {"status": "running", "exit_code": None, **resource}
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，模拟事件通道不可用。"""
        pass
    plugin._send_state = ignore_state
    result = asyncio.run(plugin.handle_probe({"request_id": "request-1", "job_id": "job-1", "pid": 179}))
    assert {key: result[key] for key in resource} == resource


def test_e146_handle_launch_parse_failure_returns_concrete_validation_message() -> None:
    """E146: entrypoint 含反斜杠被 _relative_path 拒绝时，返回体必须带具体错误原因。"""
    module = _load_handler_module()
    sent: list[tuple[str, dict]] = []

    class _Plugin:
        """记录状态上报的插件桩，供 _send_parse_failure 绑定。"""

        async def _send_state(self, request_id, job_id, status, phase, **extra):
            """记录上报的状态与附加载荷。"""
            sent.append((status, {"request_id": request_id, "job_id": job_id, "phase": phase, **extra}))

    plugin = _Plugin()
    plugin._send_parse_failure = module.TrainingRunnerVenvNodePlugin._send_parse_failure.__get__(plugin)

    result = asyncio.run(module.TrainingRunnerVenvNodePlugin.handle_launch(
        plugin,
        {
            "request_id": "req-e146",
            "job_id": "job-1",
            "entrypoint": r"python -c 'import sys; sys.stderr.write(\"boom\n\")'",
            "args": [],
            "env": [],
            "working_dir": "workspace",
            "gpu_indices": [],
            "timeout_seconds": 60,
            "isolation": {"mode": "restricted"},
        },
    ))
    assert result["ok"] is False
    assert "训练启动参数无效" in result["message"]
    assert "entrypoint must be a safe relative path" in result["message"]
    assert sent[0][0] == "failed"


def test_process_failure_carries_stderr_tail() -> None:
    """缺陷③：进程失败错误串必须携带 stderr 尾部，可定位到具体报错行。"""
    module = _load_handler_module()
    error = module.TrainingRunnerVenvNodePlugin._process_failure(
        None,
        "package install",
        {
            "exit_code": 1,
            "stderr_tail": (
                "ERROR: Could not find a version that satisfies the requirement "
                "nvidia-cuda-nvrtc-cu12==12.1.105 (from versions: none)"
            ),
        },
    )
    assert "package install failed: 1" in error.args[0]
    assert "stderr_tail:" in error.args[0]
    assert "nvidia-cuda-nvrtc-cu12==12.1.105 (from versions: none)" in error.args[0]


def test_process_failure_without_stderr_tail_falls_back_to_exit_code() -> None:
    """stderr_tail 缺失/空白时退回原有格式（标签 + 退出码），不拼空后缀。"""
    module = _load_handler_module()
    for raw in (None, "", "   "):
        error = module.TrainingRunnerVenvNodePlugin._process_failure(
            None,
            "environment create",
            {"exit_code": 4, "stderr_tail": raw},
        )
        assert error.args[0] == "environment create failed: 4"
        assert "stderr_tail" not in error.args[0]


def test_process_failure_truncates_long_stderr_tail_to_2048() -> None:
    """超长 stderr 尾部只取最近 2048 字符，错误串长度有界。"""
    module = _load_handler_module()
    marker = "tail-marker-abcdef"
    error = module.TrainingRunnerVenvNodePlugin._process_failure(
        None,
        "package install",
        {"exit_code": 2, "stderr_tail": "x" * 5000 + marker},
    )
    assert marker in error.args[0]
    assert len(error.args[0]) <= len("package install failed: 2; stderr_tail: ") + 2048


@pytest.mark.parametrize("explicit", [None, "", "0", "1"])
def test_unbuffered_python_default_survives_restricted_env(explicit):
    """未显式配置时默认注入 PYTHONUNBUFFERED，且不被受限环境过滤掉。"""
    import select
    import subprocess
    from node_agent.plugins.runtime_port import NodePluginRuntimePort
    module = _load_handler_module()
    launches = []
    class Runtime(_ManagedCacheRuntimeStub):
        """只记录启动参数的最小运行时桩。"""

        def write_json(self, *_args):
            """忽略写入。"""
            pass
        def read_json(self, *_args):
            """返回已准备的缓存元数据。"""
            return {"cache_id": "cache-1"}
        def resolve_path(self, scope, resource_id, relative=""):
            """忽略 scope，只按资源标识解析绝对路径。"""
            return f"/owned/{resource_id}/{relative}".rstrip("/")
        def exists(self, *_args):
            """任何路径都视为不存在。"""
            return False
        async def start_process(self, **kwargs):
            """记录启动参数并返回固定进程号。"""
            launches.append(kwargs)
            return {"pid": 4321}
    plugin = object.__new__(module.TrainingRunnerVenvNodePlugin)
    plugin.set_runtime(Runtime())
    async def ignore_state(*args, **kwargs):
        """丢弃异步状态事件，本用例只校验启动环境。"""
        pass
    plugin._send_state = ignore_state
    plugin._resolve_launch_argv = lambda *args, **kwargs: (sys.executable,)
    env = [{"key":"UNRELATED_SECRET","value":"must-be-filtered"}]
    if explicit is not None: env.append({"key":"PYTHONUNBUFFERED","value":explicit})
    asyncio.run(plugin.handle_launch({"request_id":"dispatch-abc-launch","job_id":"job-1","entrypoint":"train.py","args":[],"env":env,"working_dir":"workspace","gpu_indices":[],"timeout_seconds":60,"isolation":{"mode":"restricted"}}))
    l=launches[0]
    assert l["env"]["PYTHONUNBUFFERED"] == ("1" if explicit is None else explicit)
    assert "PYTHONUNBUFFERED" in l["isolation"]["env_allowlist"]
    port=object.__new__(NodePluginRuntimePort)
    filtered=port._restricted_env(l["env"],l["isolation"])
    assert filtered["PYTHONUNBUFFERED"] == ("1" if explicit is None else explicit)
    assert "UNRELATED_SECRET" not in filtered
    if explicit is None and os.name != "nt":
        # 不带 -u 的真实 Python 会在进程仍存活时就输出完整正式日志。
        with subprocess.Popen([sys.executable,"-c","import time; print('live-stdout'); time.sleep(2)"],env=filtered,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
            try:
                ready,_,_=select.select([child.stdout],[],[],1.0)
                assert ready and child.stdout.readline()==b"live-stdout\n"
                assert child.poll() is None
            finally:
                child.terminate()
                child.wait(timeout=5)


def tar_bytes(files, malicious=None):
    """把给定文件打包成 tar，并按需追加越界路径或链接类型的恶意成员。"""
    out=io.BytesIO()
    with tarfile.open(fileobj=out,mode="w",format=tarfile.PAX_FORMAT) as archive:
        for name,data in files.items():
            item=tarfile.TarInfo(name); item.size=len(data); item.mode=0o640
            archive.addfile(item,io.BytesIO(data))
        if malicious:
            item=tarfile.TarInfo("../escaped" if malicious=="traversal" else "link")
            if malicious=="traversal":
                item.size=1;archive.addfile(item,io.BytesIO(b"x"))
            else:
                item.type=tarfile.SYMTYPE if malicious=="symlink" else tarfile.LNKTYPE
                item.linkname="data.yaml";archive.addfile(item)
    return out.getvalue()

@pytest.mark.parametrize("mode",["good","sha","short","oversize","traversal","symlink","hardlink","untrusted","existing"])
def test_actual_dataset_tar(tmp_path,mode):
    """真实分卷 tar 数据集的校验与落盘：成功路径幂等复用，异常路径全部拒绝且不留残留。"""
    from aiohttp import web
    from node_agent.plugins.runtime_port import NodePluginRuntimePort
    module = _load_handler_module()
    async def scenario():
        """启动本地对象存储并按 mode 驱动一次数据集准备。"""
        files={f"images/train/{i:04}.jpg": f"file-{i}".encode() for i in range(760)}
        files["data.yaml"]=b"train: images/train\n"
        pairs=list(files.items())
        bodies=[tar_bytes(dict(pairs[:400])),tar_bytes(dict(pairs[400:]),mode if mode in ("traversal","symlink","hardlink") else None)]
        requests=[]
        async def serve(request):
            """按分卷序号返回对应的 tar 响应体。"""
            i=int(request.match_info["index"]);requests.append(i)
            return web.Response(body=bodies[i])
        app=web.Application();app.router.add_get("/{index}",serve)
        runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,"127.0.0.1",0);await site.start()
        rt=NodePluginRuntimePort(plugin_id="training-runner-venv",websocket=object(),
            config_getter=lambda:{"safe":{"trusted_download_hosts":"127.0.0.1","allow_insecure_trusted_download_http":True},
                "plugin_runtime":{"cache_profiles":{"training-runner-venv":{"path":str(tmp_path.resolve()/"cache")}}}},
            permissions=("runtime.workspace","runtime.artifact.download"),
            capabilities=("workspace","artifact.download","archive.extract","cache.managed"),root=tmp_path/"runtime")
        plugin=object.__new__(module.TrainingRunnerVenvNodePlugin);plugin.set_runtime(rt)
        job="job-tar";v="version-1";base=f"workspace/datasets/{v}"
        same=f"workspace/datasets/other-version"
        rt.ensure_directory("workload",job,same);rt.write_text("workload",job,same+"/keep","keep")
        if mode=="existing":
            rt.ensure_directory("workload",job,base);rt.write_text("workload",job,base+"/existing","existing")
        volumes=[{"volume_index":i,"object_key_hint":f"volume-{i:05d}.tar","size_bytes":len(body),
            "sha256":hashlib.sha256(body).hexdigest(),"presigned_url":f"http://127.0.0.1:{runner.addresses[0][1]}/{i}"} for i,body in enumerate(bodies)]
        if mode=="sha":volumes[1]["sha256"]="0"*64
        if mode=="short":volumes[1]["size_bytes"]+=1
        if mode=="oversize":volumes[1]["size_bytes"]-=1
        if mode=="untrusted":volumes[1]["presigned_url"]="http://untrusted.invalid/1"
        ref={"version_id":v,"content_hash":"a"*64,"archive_format":"tar","files":[],"volumes":volumes}
        try:
            parsed=module._parse_dataset_refs([ref])
            if mode=="good":
                await plugin._prepare_datasets(job,parsed)
                actual=Path(rt.resolve_path("workload",job,base))
                assert {str(f.relative_to(actual)):f.read_bytes() for f in actual.rglob("*") if f.is_file()}==files
                assert requests==[0,1]
                assert not rt.exists("workload",job,f"dataset-archives/{v}/staging")
                await plugin._prepare_datasets(job,parsed)
                assert requests==[0,1]
                bad={**ref,"content_hash":"b"*64}
                with pytest.raises(ValueError,match="already exists"):
                    await plugin._prepare_datasets(job,module._parse_dataset_refs([bad]))
            else:
                with pytest.raises(Exception):
                    await plugin._prepare_datasets(job,parsed)
                assert not rt.exists("workload",job,f"dataset-archives/{v}/staging")
                if mode=="existing":
                    assert rt.read_text("workload",job,base+"/existing")=="existing"
                else:
                    assert not rt.exists("workload",job,base)
                    assert not rt.exists("workload",job,f"dataset-archives/{v}")
                assert not rt.exists("workload",job,"escaped")
            assert rt.read_text("workload",job,same+"/keep")=="keep"
        finally:
            await rt.close();await runner.cleanup()
    asyncio.run(scenario())

@pytest.mark.parametrize("mutate",[
    lambda r:r["volumes"][1].update(volume_index=0),
    lambda r:r["volumes"][1].update(volume_index=True),
    lambda r:r["volumes"][1].update(object_key_hint="../volume-00001.tar"),
    lambda r:r["volumes"][1].update(sha256="bad"),
    lambda r:r["volumes"][1].update(size_bytes=0),
    lambda r:r["volumes"][1].update(size_bytes=2**32+1),
    lambda r:r["volumes"][1].update(presigned_url="file:///tmp/test"),
    lambda r:r["volumes"][1].update(unknown=True),
    lambda r:r.update(archive_format="zip"),
    lambda r:r.update(files=[{}]),
    lambda r:r.update(volumes=[]),
    lambda r:r.update(content_hash="bad"),
])
def test_invalid_descriptor(mutate):
    """数据集描述符的字段级篡改（索引、路径、哈希、大小、格式、未知字段）全部被拒。"""
    module = _load_handler_module()
    r={"version_id":"v","content_hash":"a"*64,"archive_format":"tar","files":[],"volumes":[
       {"volume_index":i,"object_key_hint":f"volume-{i:05d}.tar","size_bytes":10240,"sha256":"b"*64,"presigned_url":"http://127.0.0.1/object"} for i in range(2)]}
    mutate(r)
    with pytest.raises(ValueError):module._parse_dataset_refs([r])
