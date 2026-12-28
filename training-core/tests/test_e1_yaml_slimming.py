"""训练 runner E1 YAML 业务定义瘦身测试。"""
from src.tests.plugin_modules import BUILTIN_PLUGINS_ROOT

from pathlib import Path
from types import SimpleNamespace
import warnings

import pytest
import yaml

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


@pytest.fixture(autouse=True)
def _sensitive_cache_master_key(monkeypatch):
    """注入测试专用的插件密钥缓存主密钥。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 仅设置环境变量，不返回夹具产物。
    """
    monkeypatch.setenv("PLUGIN_SECRET_MASTER_KEY", "test-e1-plugin-cache-key")


# E1 阶段各插件的瘦身期望：hook_keys 列出必须从 plugin.yaml 移除的业务段，
# counts 给出这些段经声明式来源合并后应有的条目数量。
E1_EXPECTATIONS = {
    "training-runner-docker": {
        "hook_keys": ("events", "audit_actions", "scheduler_jobs"),
        "counts": {"events": 2, "audit_actions": 6, "scheduler_jobs": 2},
    },
    "training-runner-venv": {
        "hook_keys": ("events", "audit_actions", "scheduler_jobs"),
        "counts": {"events": 2, "audit_actions": 6, "scheduler_jobs": 2},
    },
    "example_plugin": {
        "hook_keys": (
            "api_routes",
            "events",
            "node_actions",
            "plugin_apis",
            "plugin_hooks",
            "frontend",
            "audit_actions",
        ),
        "counts": {
            "api_routes": 2,
            "events": 3,
            "node_actions": 2,
            "plugin_apis": 1,
            "plugin_hooks": 1,
            "frontend": 1,
            "audit_actions": 1,
        },
    },
    "test_plugin": {
        "hook_keys": (
            "api_routes",
            "events",
            "node_actions",
            "plugin_apis",
            "plugin_hooks",
            "frontend",
        ),
        "counts": {
            "api_routes": 6,
            "events": 6,
            "node_actions": 5,
            "plugin_apis": 1,
            "plugin_hooks": 1,
            "frontend": 2,
        },
    },
}


def _load_raw_manifest(plugin_id: str) -> dict:
    """读取插件 plugin.yaml 的原始内容，不做任何加载期加工。

    Args:
        plugin_id: 插件标识。

    Returns:
        dict: plugin.yaml 解析出的字典，文件为空时返回空字典。
    """
    plugin_dir = _plugin_dir(plugin_id)
    return yaml.safe_load((plugin_dir / "plugin.yaml").read_text(encoding="utf-8")) or {}


def _effective_hook_manifest(plugin_id: str) -> tuple[dict, dict]:
    """合并插件类的 Hook 定义与 YAML 声明，得到生效的 Hook 清单。

    Args:
        plugin_id: 插件标识。

    Returns:
        tuple[dict, dict]: 前一项为插件类内声明的 Hook 清单，后一项为与 YAML
        合并后的生效清单。
    """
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


@pytest.mark.parametrize("plugin_id,expectation", E1_EXPECTATIONS.items())
def test_e1_plugins_keep_hook_business_sections_out_of_yaml(plugin_id, expectation):
    """验证 E1 插件的 Hook 业务段已从 plugin.yaml 中移除。"""
    raw = _load_raw_manifest(plugin_id)

    for key in expectation["hook_keys"]:
        assert key not in raw
    for key in expectation.get("yaml_keys", ()):
        assert raw.get(key), f"{plugin_id}:{key} must remain a load-time declaration"


@pytest.mark.parametrize("plugin_id,expectation", E1_EXPECTATIONS.items())
def test_e1_plugins_expose_business_sections_through_declared_sources(plugin_id, expectation):
    """验证业务段仍可通过声明式来源暴露且条目数符合预期。"""
    hook_manifest, effective = _effective_hook_manifest(plugin_id)

    for key, count in expectation["counts"].items():
        assert len(effective.get(key) or []) == count
        if key in expectation["hook_keys"]:
            assert len(hook_manifest.get(key) or []) == count


@pytest.mark.django_db(transaction=True)
def test_sdk_hook_callable_handlers_receive_sdk_context():
    """验证 SDK Hook 注册的可调用 handler 能收到 SDK 上下文并正常响应请求。"""
    from src.apps.plugin.models import Plugin as PluginModel
    from src.apps.plugin.permissions import get_manifest_approval_ids

    loader = PluginLoader()
    plugin_dir = ROOT / "devtools" / "example_plugin"
    manifest = _load_raw_manifest("example_plugin")
    approval_ids = get_manifest_approval_ids(manifest)
    PluginModel.objects.update_or_create(
        name="example_plugin",
        defaults={
            "version": manifest["version"],
            "author": manifest.get("author", ""),
            "description": manifest.get("description", ""),
            "manifest": manifest,
            "permissions": [item["permission"] for item in manifest.get("permissions", [])],
            "approved_permissions": approval_ids,
            "directory_name": "example_plugin",
            "status": "enabled",
        },
    )
    plugin = loader.load_plugin(str(plugin_dir), approved_capability_ids=approval_ids)
    try:
        routes = plugin.context.registry.get_all_api_routes().get("example_plugin") or []
        data_route = next(route for route in routes if route["path"] == "data")
        response = data_route["handler"](SimpleNamespace(method="GET", jwt_payload=None))
    finally:
        loader.unload_plugin("example_plugin")

    assert response.status_code == 200
