"""训练插件 C1 Hook 声明迁移完整性测试。"""

from pathlib import Path
import sys
import warnings

import pytest

from src.apps.plugin.core.loader import PluginLoader
from src.apps.plugin.permissions import get_manifest_permission_names
from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry


pytestmark = pytest.mark.django_db


ROOT = Path(__file__).resolve().parents[3]


def _plugin_dir(plugin_id: str) -> Path:
    """按新布局解析插件目录：家族组成员位于 <family>/<plugin_id>/，example_plugin 嵌套于 devtools/，其余平铺。"""
    if plugin_id == "example_plugin":
        return ROOT / "devtools" / plugin_id
    for family in ("training", "captcha", "oauth2", "message"):
        if plugin_id.startswith(family + "-"):
            return ROOT / family / plugin_id
    return ROOT / plugin_id


C1_PLUGIN_EXPECTATIONS = {
    "training-scheduler": {
        # 14 = 原 13 + queue/<job>/dispatch-reset（uncertain 派发重置）
        "api_routes": 14,
        "database_models": 15,
        "audit_actions": 17,
        "events": 6,
        "scheduler_jobs": 6,
        # 15 = 原 14 + scheduler.queue.dispatch_reset
        "plugin_apis": 15,
    },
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
    "training-scheduler": {
        "api.route",
        "audit.define",
        "audit.write",
        "cache.read",
        "cache.write",
        "command.execute_node",
        "database.read",
        "database.write",
        "event.publish",
        "event.subscribe",
        "node.info",
        "permission.define",
        "plugin.api",
        "plugin.api:training-core.training.budget.settle",
        "plugin.api:training-core.training.budget.snapshot",
        "plugin.api:training-core.training.dataset.resolve",
        "plugin.api:training-core.training.env.resolve",
        "plugin.api:training-core.training.job.get",
        "plugin.api:training-core.training.job.update_state",
        "plugin.realtime.publish",
        "plugin.scheduler.manage",
        "plugin.scheduler.register",
        "plugin.telemetry.read",
        "worker.enqueue",
        "worker.handler",
    },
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
    if isinstance(value, dict):
        if any(key is None for key in value):
            return True
        return any(_contains_none_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_none_key(item) for item in value)
    return False


@pytest.mark.parametrize("plugin_id,expected", C1_PLUGIN_EXPECTATIONS.items())
def test_c1_plugins_expose_business_definitions_through_declarations(plugin_id, expected):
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
    _, effective = _effective_hook_manifest(plugin_id)
    declared = set(get_manifest_permission_names(effective))

    missing = required - declared

    assert not missing, f"{plugin_id} manifest missing permissions: {sorted(missing)}"


@pytest.mark.parametrize("plugin_id", C1_PLUGIN_EXPECTATIONS)
def test_c1_plugins_no_longer_import_legacy_sdk_or_base_plugin(plugin_id):
    backend_file = _plugin_dir(plugin_id) / "backend" / "__init__.py"
    source = backend_file.read_text(encoding="utf-8")

    forbidden = (
        "from pluginsdk",
        "import pluginsdk",
        "pluginsdk.",
        "from apps.plugin.base import BasePlugin",
    )

    assert not any(pattern in source for pattern in forbidden)


def test_training_scheduler_event_hook_retries_once_then_succeeds():
    _, effective = _effective_hook_manifest("training-scheduler")
    handler = next(
        item["handler"]
        for item in effective["events"]
        if item["name"] == "training.job.submitted"
    )
    backend_module = sys.modules[handler.__module__]

    calls = 0

    def flaky_handler(event: object) -> dict[str, object]:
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
    _, effective = _effective_hook_manifest("training-scheduler")
    handler = next(
        item["handler"]
        for item in effective["events"]
        if item["name"] == "runner.exec.state_changed"
    )
    backend_module = sys.modules[handler.__module__]

    calls = 0

    def broken_handler(event: object) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("runner terminal state failed")

    event = type("Event", (), {"name": "runner.exec.state_changed", "data": {}})()
    with pytest.raises(RuntimeError, match="runner terminal state failed"):
        backend_module._safe_event_call("runner.exec.state_changed", broken_handler, event)

    assert calls == 2
