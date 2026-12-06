"""训练插件 F1 YAML 业务定义迁移完整性测试。"""

from pathlib import Path
import warnings

import pytest
import yaml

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

HOOK_DECLARED_BUSINESS_KEYS = (
    "api_routes",
    "events",
    "audit_actions",
    "scheduler_jobs",
    "plugin_apis",
    "plugin_hooks",
    "frontend",
    "websocket_routes",
    "node_actions",
)

YAML_DECLARED_BUSINESS_KEYS = frozenset({"database_models"})

F1_REMAINING_EXPECTATIONS = {
    "install-repair-agent": {
        "plugin_hooks": 1,
    },
    "training-agent-optimizer": {
        "events": 3,
        "audit_actions": 6,
        "plugin_hooks": 1,
    },
    "training-scheduler": {
        # 14 = 原 13 + queue/<job>/dispatch-reset（uncertain 派发重置）
        "api_routes": 14,
        "database_models": 15,
        "events": 6,
        "audit_actions": 17,
        "scheduler_jobs": 6,
        # 15 = 原 14 + scheduler.queue.dispatch_reset
        "plugin_apis": 15,
    },
}


def _raw_manifest(plugin_id: str) -> dict:
    return yaml.safe_load((_plugin_dir(plugin_id) / "plugin.yaml").read_text(encoding="utf-8")) or {}


def _effective_manifest(plugin_id: str) -> tuple[dict, dict]:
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


def test_all_plugin_yaml_files_keep_hook_business_definitions_out_of_raw_yaml():
    hook_offenders = {}
    invalid_data_contracts = {}
    for plugin_id in F1_REMAINING_EXPECTATIONS:
        path = _plugin_dir(plugin_id) / "plugin.yaml"
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        present = [key for key in HOOK_DECLARED_BUSINESS_KEYS if raw.get(key)]
        if present:
            hook_offenders[plugin_id] = present
        if raw.get("database_models") and raw.get("api_version") != 2:
            invalid_data_contracts[plugin_id] = raw.get("api_version")

    assert hook_offenders == {}
    assert invalid_data_contracts == {}


@pytest.mark.parametrize("plugin_id,expected", F1_REMAINING_EXPECTATIONS.items())
def test_f1_remaining_plugins_keep_effective_business_definitions(plugin_id, expected):
    raw = _raw_manifest(plugin_id)
    hook_manifest, effective = _effective_manifest(plugin_id)

    for key in expected:
        assert len(effective.get(key) or []) == expected[key]
        if key in YAML_DECLARED_BUSINESS_KEYS and raw.get("api_version") == 2:
            assert raw.get(key), f"{plugin_id}:{key} must remain a load-time declaration"
            continue
        assert key not in raw
    if plugin_id == "training-agent-optimizer":
        assert not effective.get("scheduler_jobs")
        assert len(hook_manifest.get(key) or []) == expected[key]

    for route in effective.get("api_routes") or []:
        assert route.get("path")
        assert callable(route.get("handler"))

    for api in effective.get("plugin_apis") or []:
        assert api.get("name")
        assert callable(api.get("handler"))

    for hook in effective.get("plugin_hooks") or []:
        assert hook.get("name")
        assert callable(hook.get("handler"))

    for component in effective.get("frontend") or []:
        assert component.get("name")
        assert component.get("entry")

    for model in effective.get("database_models") or []:
        assert model.get("name")
        assert model.get("fields")
