"""训练插件 C1 Hook 声明迁移完整性测试。"""
from src.tests.plugin_modules import BUILTIN_PLUGINS_ROOT

from pathlib import Path
import sys
import warnings

import pytest

from src.apps.plugin.core.loader import PluginLoader
from src.apps.plugin.permissions import get_manifest_permission_names
from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


pytestmark = pytest.mark.django_db


ROOT = BUILTIN_PLUGINS_ROOT


def _plugin_dir(plugin_id: str) -> Path:
    """按新布局解析插件目录：家族组成员位于 <family>/<plugin_id>/，example_plugin 嵌套于 devtools/，其余平铺。"""
    if plugin_id == "example_plugin":
        return ROOT / "devtools" / plugin_id
    for family in ("training", "captcha", "oauth2", "message"):
        if plugin_id.startswith(family + "-"):
            return ROOT / family / plugin_id
    return ROOT / plugin_id


C1_PLUGIN_EXPECTATIONS = {
    "test_plugin": {
        "api_routes": 6,
        "events": 6,
        "node_actions": 5,
        "plugin_apis": 1,
        "plugin_hooks": 1,
        "frontend": 2,
    },
    "message-feishu": {
        "plugin_hooks": 1,
    },
}

# API v2 的数据模型必须保留在 YAML。它们包含加载前验证的访问范围、字段、
# 关系和并发合同，不能由旧的 ``@model`` Hook 覆盖。
YAML_DECLARED_BUSINESS_FIELDS = frozenset({"database_models"})


C1_REQUIRED_PERMISSIONS = {
    "test_plugin": {
        "api.read",
        "api.route",
        "api.write",
        "event.define",
        "event.publish",
        "event.subscribe",
        "file.read",
        "file.write",
        "frontend.component",
        "frontend.page",
        "frontend.widget",
        "node.action",
        "node.action.critical",
        "plugin.api",
        "plugin.hook",
        "setting.define",
        "setting.read",
        "setting.write",
    },
    "message-feishu": {
        "network.access",
        "plugin.hook",
        "setting.define",
        "setting.read",
    },
}


def _effective_hook_manifest(plugin_id: str):
    """返回插件的类内 hook 清单与合并 YAML 后的有效清单。"""
    loader = PluginLoader()
    plugin_dir = _plugin_dir(plugin_id)
    manifest = loader.load_manifest(str(plugin_dir))
    plugin_class = loader._find_plugin_class(
        plugin_id,
        str(plugin_dir / "backend"),
        manifest,
        sandbox_disabled=False,
        permissions=get_manifest_permission_names(manifest),
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        effective = HookRegistry.merge_with_yaml(hook_defs, manifest, plugin_id)
    return HookRegistry.to_manifest_dict(hook_defs), effective


def _contains_none_key(value):
    """递归检查字典/列表中是否含 None 键（YAML 解析异常哨兵）。"""
    if isinstance(value, dict):
        if any(key is None for key in value):
            return True
        return any(_contains_none_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_none_key(item) for item in value)
    return False


@pytest.mark.parametrize("plugin_id,expected", C1_PLUGIN_EXPECTATIONS.items())
def test_c1_plugins_expose_business_definitions_through_declarations(plugin_id, expected):
    """验证 C1 插件的业务定义（路由/事件/节点动作/前端等）数量与预期一致且无解析残损。"""
    hook_manifest, effective = _effective_hook_manifest(plugin_id)

    for key, count in expected.items():
        assert len(effective.get(key) or []) == count
        if key not in YAML_DECLARED_BUSINESS_FIELDS:
            assert len(hook_manifest.get(key) or []) == count

    for model_def in effective.get("database_models") or []:
        assert model_def.get("fields"), f"{plugin_id}:{model_def.get('name')} lost model fields"
        assert not _contains_none_key(model_def), f"{plugin_id}:{model_def.get('name')} contains parsed None keys"

    for job_def in effective.get("scheduler_jobs") or []:
        assert job_def.get("id")
        assert job_def.get("task_type")
        assert isinstance(job_def.get("schedule"), dict)

    for component in effective.get("frontend") or []:
        assert component.get("type")
        assert component.get("entry")


@pytest.mark.parametrize("plugin_id,required", C1_REQUIRED_PERMISSIONS.items())
def test_c1_plugins_manifest_permissions_cover_runtime_sdk_usage(plugin_id, required):
    """验证插件 manifest 声明的权限覆盖运行时 SDK 实际使用。"""
    _, effective = _effective_hook_manifest(plugin_id)
    declared = set(get_manifest_permission_names(effective))

    missing = required - declared

    assert not missing, f"{plugin_id} manifest missing permissions: {sorted(missing)}"


@pytest.mark.parametrize("plugin_id", C1_PLUGIN_EXPECTATIONS)
def test_c1_plugins_no_longer_import_legacy_sdk_or_base_plugin(plugin_id):
    """验证 C1 插件后端不再导入旧版 SDK 或 BasePlugin 基类。"""
    backend_file = _plugin_dir(plugin_id) / "backend" / "__init__.py"
    source = backend_file.read_text(encoding="utf-8")

    forbidden = (
        "from pluginsdk",
        "import pluginsdk",
        "pluginsdk.",
        "from apps.plugin.base import BasePlugin",
    )

    assert not any(pattern in source for pattern in forbidden)


def _scheduler_event_handler(effective: dict, event_name: str):
    """在合并后的 core 有效清单里定位调度器子包声明的事件处理器。"""
    for item in effective["events"]:
        if item["name"] != event_name:
            continue
        handler = item["handler"]
        if "scheduler" in str(getattr(handler, "__module__", "")):
            return handler
    raise AssertionError(f"未找到调度器声明的 {event_name} 处理器")


def test_merged_training_core_exposes_scheduler_declarations():
    """调度器并入后，其业务声明必须由 core 的 Hook 面完整承接。"""
    _, effective = _effective_hook_manifest("training-core")

    assert len(effective.get("database_models") or []) >= 115
    assert len(effective.get("api_routes") or []) >= 14
    assert len(effective.get("plugin_apis") or []) >= 30
    assert len(effective.get("scheduler_jobs") or []) >= 16
    assert len(effective.get("events") or []) >= 9
    assert len(effective.get("audit_actions") or []) >= 24
    assert any(item["action"] == "scheduler.queue.dispatch_reset" and item["module"] == "TrainingScheduler"
               for item in effective["audit_actions"])
    events = [item["name"] for item in effective["events"]]
    for name in (
        "training.job.state_changed",
        "training.job.settled",
        "training.job.diagnosis.updated",
        "training.job.auto_retry_exhausted",
        "training.scheduler.queue.wait_overdue",
        "training.scheduler.gang.scheduling_failed",
        "training.scheduler.gpu.low_utilization",
        "training.scheduler.gpu.low_utilization_recovered",
        "training.scheduler.gpu_device.state_changed",
        "training.job.submitted",
        "training.job.cancelled",
    ):
        assert events.count(name) == 1
    for job_def in effective.get("scheduler_jobs") or []:
        assert job_def.get("task_type", "").startswith("training_core.")


def test_training_scheduler_event_hook_retries_once_then_succeeds():
    """验证调度器事件 Hook 瞬时失败后自动重试一次并成功。"""
    _, effective = _effective_hook_manifest("training-core")
    handler = _scheduler_event_handler(effective, "training.job.submitted")
    backend_module = sys.modules[handler.__module__]

    calls = 0

    def flaky_handler(event: object) -> dict[str, object]:
        """首次抛错的瞬时失败处理器，第二次成功。"""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary scheduler event failure")
        return {"ok": True, "event": getattr(event, "name", "")}

    event = type("Event", (), {"name": "training.job.submitted", "data": {}})()
    result = backend_module._safe_event_call("training.job.submitted", flaky_handler, event)

    assert result == {"ok": True, "event": "training.job.submitted"}
    assert calls == 2


def test_training_scheduler_event_hook_returns_structured_failure_after_retry():
    """验证持续失败的事件 Hook 重试一次后抛结构化错误，不静默吞掉。"""
    _, effective = _effective_hook_manifest("training-core")
    handler = _scheduler_event_handler(effective, "runner.exec.state_changed")
    backend_module = sys.modules[handler.__module__]

    calls = 0

    def broken_handler(event: object) -> None:
        """始终抛错的处理器，验证重试耗尽路径。"""
        nonlocal calls
        calls += 1
        raise RuntimeError("runner terminal state failed")

    event = type("Event", (), {"name": "runner.exec.state_changed", "data": {}})()
    with pytest.raises(RuntimeError, match="runner terminal state failed"):
        backend_module._safe_event_call("runner.exec.state_changed", broken_handler, event)

    assert calls == 2
