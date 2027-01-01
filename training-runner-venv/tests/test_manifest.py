"""training-runner-venv 插件清单的校验测试。"""

import importlib
import importlib.util
import os
from pathlib import Path
import sys
import pytest
import yaml

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST_PATH = os.path.join(PLUGIN_DIR, "plugin.yaml")
_BACKEND_PACKAGE_NAME = "training_runner_venv_manifest_test_backend"


@pytest.fixture(scope="module")
def raw_manifest():
    """读取未合并 Hook 的原始 plugin.yaml。"""
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def backend_module():
    """以唯一包名加载本插件的 backend 包。

    两个 Runner 的测试目录都有顶层 ``backend`` 包，会话级 ``import backend``
    会让生效清单取决于收集顺序，甚至把两个插件的声明混在一起。
    """
    package_dir = Path(PLUGIN_DIR) / "backend"
    spec = importlib.util.spec_from_file_location(
        _BACKEND_PACKAGE_NAME,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 Venv Runner backend 测试包")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_BACKEND_PACKAGE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_BACKEND_PACKAGE_NAME, None)
        raise
    return module


@pytest.fixture(scope="module")
def manifest(raw_manifest, backend_module):
    """返回合并 Hook 声明后的生效清单。"""
    from src.plugin_sdk.hook_registry import HookRegistry

    hook_defs = HookRegistry.collect(backend_module)
    return HookRegistry.merge_with_yaml(hook_defs, raw_manifest, raw_manifest["id"])


def test_manifest_id(manifest):
    """插件标识固定为 training-runner-venv。"""
    assert manifest["id"] == "training-runner-venv"


def test_manifest_name(manifest):
    """显示名称包含 Venv 关键字。"""
    assert "Venv" in manifest["name"]


def test_manifest_version(manifest):
    """版本号为三段纯数字。"""
    parts = manifest["version"].split(".")
    assert len(parts) == 3
    assert all(part.isdigit() for part in parts)


def test_api_version(manifest):
    """API 版本为 2 且匹配 SDK 3.x 约束。"""
    assert manifest.get("api_version") == 2
    assert manifest.get("sdk_version") == "^3.0"


def test_auto_enable_false(manifest):
    """插件不自动启用，须由用户显式开启。"""
    assert manifest.get("auto_enable") is False


def test_runtime_profile(manifest):
    """运行时档位不得声明为受信内置。"""
    runtime = manifest.get("runtime", {})
    assert runtime.get("profile") != "trusted_builtin"


def test_provides_runner_kinds_contains_venv(manifest):
    """提供的 Runner 类型必须包含 venv。"""
    kinds = manifest.get("provides_runner_kinds", [])
    assert "venv" in kinds, "provides_runner_kinds must include 'venv'"


def test_provides_runner_kinds_only_venv(manifest):
    """只声明 venv 一种 Runner 类型，不越界代管其它 Runner。"""
    kinds = manifest.get("provides_runner_kinds", [])
    assert kinds == ["venv"], f"Expected exactly ['venv'], got {kinds}"


def test_dependencies_include_training_core(manifest):
    """依赖声明中必须包含 training-core。"""
    deps = manifest.get("dependencies", [])
    dep_ids = [d["id"] if isinstance(d, dict) else d for d in deps]
    assert "training-core" in dep_ids


def test_dependencies_do_not_reference_retired_scheduler_plugin(manifest):
    """调度器并入 training-core 后，runner 不得再依赖被删除的插件。"""
    deps = manifest.get("dependencies", [])
    dep_ids = [d["id"] if isinstance(d, dict) else d for d in deps]
    assert "training-scheduler" not in dep_ids


def test_permissions_declared(manifest):
    """清单声明全部实际使用的权限，且不得申请裸缓存读写。"""
    perm_names = {p["permission"] for p in manifest.get("permissions", [])}
    required = {
        "command.execute_node",
        "node.command",
        "node.action",
        "node.action.critical",
        "plugin.realtime.publish",
        "plugin.artifact.upload",
        "worker.handler",
        "plugin.api",
        "plugin.api:training-core.training.secrets.resolve_for_job",
        "plugin.api:training-core.training.tracking.start_run_for_job",
        "plugin.api:training-core.training.logs.store_chunk",
        "setting.define",
        "setting.read",
        "audit.define",
        "audit.write",
    }
    missing = required - perm_names
    assert not missing, f"Missing permissions: {missing}"
    assert not {"cache.read", "cache.write"} & perm_names


def test_runner_discovery_does_not_request_obsolete_registration_api(manifest):
    """Runner 由 KIND/manifest 自动发现，不得保留不存在的主动注册权限。"""
    perm_names = {p["permission"] for p in manifest.get("permissions", [])}
    assert "plugin.api:training-scheduler.training.runner.register" not in perm_names
    assert "plugin.api:training-scheduler.training.runner.unregister" not in perm_names


def test_audit_actions_declared(manifest):
    """准备、启动、信号与清理四类动作都要声明审计项。"""
    actions = {a["action"] for a in manifest.get("audit_actions", [])}
    expected = {
        "runner.venv.prepare",
        "runner.venv.launch",
        "runner.venv.signal",
        "runner.venv.cleanup",
    }
    missing = expected - actions
    assert not missing, f"Missing audit actions: {missing}"


def test_migrated_business_sections_not_kept_in_yaml(raw_manifest, manifest):
    """事件、审计与调度已迁到 Hook，原始 YAML 不得再保留这些段。"""
    for key in ("events", "audit_actions", "scheduler_jobs"):
        assert key not in raw_manifest
        assert manifest.get(key)


def test_events_subscribe_to_scheduler(manifest):
    """订阅调度器的派发与取消请求事件。"""
    events = manifest.get("events", [])
    names = {e["name"] for e in events if isinstance(e, dict)}
    assert "training.scheduler.job.dispatched" in names
    assert "training.scheduler.job.cancel_requested" in names


def test_plugin_apis_declared(manifest):
    """对外暴露清理重放与 v3 派发两个插件 API。"""
    apis = {item["name"] for item in manifest.get("plugin_apis", [])}
    assert "training.runner.cleanup.replay" in apis
    assert "training.runner.dispatch.v3" in apis


def test_v3_dispatch_hook_is_registered_to_local_handler(manifest, backend_module):
    """v3 派发 API 的 handler 必须指向本插件 hooks 里的实现。"""
    api = next(
        item
        for item in manifest["plugin_apis"]
        if item["name"] == "training.runner.dispatch.v3"
    )
    assert callable(api["handler"])
    assert api["handler"].__name__ == "dispatch_runner_v3"
    assert api["handler"].__module__ == f"{backend_module.__name__}.hooks"


def test_v3_dispatch_cache_namespace_contract_is_exact(raw_manifest):
    """派发状态缓存命名空间的操作、TTL、上限与恢复策略逐项固定。"""
    namespace = next(
        item
        for item in raw_manifest["cache_namespaces"]
        if item["name"] == "dispatch_state"
    )
    assert namespace == {
        "name": "dispatch_state",
        "operations": ["get", "set", "add", "delete"],
        "key_fields": [
            {"name": "dispatch_id", "type": "str", "max_length": 64},
        ],
        "default_ttl_seconds": 604800,
        "max_ttl_seconds": 604800,
        "max_value_bytes": 16384,
        "loss_tolerance": "recoverable",
        "recovery": "reprobe_from_node",
        "sensitive": False,
    }


def test_v3_dispatch_uses_sdk_sandbox_boundaries_only(raw_manifest):
    """沙箱保持启用，派发与状态缓存源码不得直连 Redis 或宿主应用。"""
    assert raw_manifest.get("disable_sandbox", False) is False
    for relative_path in (
        "backend/services/dispatch_v3.py",
        "backend/services/state_cache.py",
    ):
        source = (Path(PLUGIN_DIR) / relative_path).read_text(encoding="utf-8")
        assert "import redis" not in source
        assert "from redis" not in source
        assert "from apps." not in source
        assert "from plugins." not in source


def test_node_actions_are_plugin_owned_and_directional(manifest):
    """Venv 节点动作必须完整注册在插件命名空间契约中。"""
    actions = {item["name"]: item for item in manifest.get("node_actions", [])}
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
        assert not actions[name].get("handler")
        assert actions[name]["needs_signature"] is True
    assert actions["prepare"]["protocol_version"] == 11
    for phase in ("begin", "chunk", "finish"):
        assert actions[f"stage_input_{phase}"]["guarded_input"] == {
            "phase": phase, "source_plugin": "training-core", "descriptor_api": "training.artifacts.inputs",
            "chunk_api": "training.artifacts.read_chunk",
        }
    for name in ("state_changed", "output", "output_frame", "output_batch"):
        assert actions[name]["direction"] == "node_to_panel"
        assert callable(actions[name]["handler"])
        assert actions[name]["needs_signature"] is True


def test_node_action_timeouts_cover_long_prepare(manifest):
    """panel_to_node 动作超时契约：prepare 必须覆盖长耗时 wheelhouse 准备。

    A12-E93 回归守护：含 torch 的大 wheelhouse 首次 prepare 包含 2.7GiB
    下载 + 41 个 pip 安装（实测数分钟），超时声明过短会让 Panel 侧派发
    提前掐断并走补偿重试。约束：

    - 六个动作的超时是 1..3600 的整数（Panel register_node_action 校验域）；
    - prepare 不低于 2500s（产品预算：wheelhouse 下载 + venv 构建）；
    - 每个动作超时不超过 Node 侧 PluginService/Invoke 方法级 deadline
      （3600s），保证 Panel 是 deadline 归属方、Node 不会先掐断。
    """
    actions = {item["name"]: item for item in manifest.get("node_actions", [])}
    node_invoke_deadline = 3600.0
    expected = {
        "prepare": 2500,
        "cancel_prepare": 60,
        "launch": 600,
        "signal": 30,
        "probe": 30,
        "cleanup": 600,
        "collect": 600,
    }
    for name, value in expected.items():
        timeout = actions[name].get("timeout_seconds")
        assert type(timeout) is int and 1 <= timeout <= int(node_invoke_deadline), (
            f"{name} 超时 {timeout!r} 超出 1..3600 注册域"
        )
        assert timeout == value, f"{name} 超时契约漂移: 期望 {value}s，实际 {timeout}s"
    assert actions["prepare"]["timeout_seconds"] >= 2500


def test_manifest_owns_panel_delivered_node_bundle(raw_manifest):
    """节点实现源码必须随 Panel 插件交付，不能来自节点客户端仓。"""
    assert raw_manifest["node_bundle"]["path"] == "node"
    assert set(raw_manifest["node_bundle"]["permissions"]) == {
        "node.action",
        "node.action.critical",
        "runtime.workspace",
        "runtime.process",
        "runtime.artifact.download",
        "runtime.artifact.guarded_input",
        "runtime.artifact.upload",
        "runtime.user.managed",
    }
    assert set(raw_manifest["node_bundle"]["runtime_capabilities"]) == {
        "workspace",
        "artifact.download",
        "artifact.guarded_input.stage",
        "artifact.upload",
        "archive.extract",
        "process.exec",
        "process.managed",
        "process.isolation",
        "user.managed",
        "cache.managed",
        "package.python.offline",
        "process.reliable_output",
    }
    node_root = os.path.join(PLUGIN_DIR, "node")
    assert os.path.isfile(os.path.join(node_root, "plugin.json"))
    assert os.path.isfile(os.path.join(node_root, "handler.py"))


def test_node_bundle_version_matches_panel_manifest(raw_manifest):
    """节点 bundle 版本必须与 Panel 清单一致，否则 bundle 发布会被宿主拒绝。

    宿主 `NodePluginBundleService.publish` 校验 ``node/plugin.json`` 的
    ``version`` 与 ``plugin.yaml`` 的 ``version`` 完全相等；只提升一侧会让
    节点运行时永远同步不到最新 bundle，表现为周期任务反复报
    “Panel 插件与节点 bundle version 不一致”并进入死信队列。
    """
    import json

    with open(os.path.join(PLUGIN_DIR, "node", "plugin.json"), "r", encoding="utf-8") as f:
        node_manifest = json.load(f)
    assert node_manifest["version"] == raw_manifest["version"]


def test_cleanup_replay_payload_rejects_unknown_fields(backend_module):
    """清理重放载荷严格拒绝未知字段。"""
    hooks = importlib.import_module(f"{backend_module.__name__}.hooks")

    with pytest.raises(ValueError, match="unknown cleanup replay fields"):
        hooks._parse_cleanup_replay_payload({
            "job_id": "job-1",
            "node_uuid": "node-1",
            "process_id": "pid:1",
            "surprise": True,
        })


def test_event_handlers_match_runner_class_methods(manifest):
    """事件 handler 名称与调度器派发、取消请求的处理方法一致。"""
    events = manifest.get("events", [])
    handlers = {
        e["handler"].__name__ if callable(e.get("handler")) else e.get("handler")
        for e in events
        if isinstance(e, dict)
    }
    assert "on_scheduler_job_dispatched" in handlers
    assert "on_scheduler_job_cancel_requested" in handlers


def test_scheduler_job_declared(manifest):
    """声明监控轮询与产物清理恢复两个周期任务，后者单实例执行。"""
    jobs = manifest.get("scheduler_jobs", [])
    assert jobs == [{
        "id": "runner-venv-monitor-tick",
        "schedule": {"interval_seconds": 1},
        "task_type": "training_runner_venv.monitor_tick",
        "payload": {},
    }, {
        "id": "runner-venv-artifact-recovery",
        "schedule": {"interval_seconds": 30},
        "task_type": "training_runner_venv.recover_artifact_cleanup",
        "payload": {},
        "single_instance": True,
    }]


def test_icon_is_python(manifest):
    """图标使用 Python 官方标识。"""
    icon = manifest.get("icon", {})
    assert icon.get("value") == "mdi-language-python"


def test_icon_background(manifest):
    """图标背景色固定为 Python 黄。"""
    icon = manifest.get("icon", {})
    assert icon.get("background") == "#FFD43B"


def test_i18n_zh_cn(manifest):
    """简体中文名称包含 Venv 关键字。"""
    i18n = manifest.get("i18n", {})
    zh = i18n.get("zh-CN", {})
    assert "Venv" in zh.get("name", "")


def test_i18n_en(manifest):
    """英文名称包含 Venv 关键字。"""
    i18n = manifest.get("i18n", {})
    en = i18n.get("en", {})
    assert "Venv" in en.get("name", "")
