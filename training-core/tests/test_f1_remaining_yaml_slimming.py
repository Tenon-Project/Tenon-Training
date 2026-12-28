"""训练插件 F1 YAML 业务定义迁移完整性测试。"""
from src.tests.plugin_modules import BUILTIN_PLUGINS_ROOT

from pathlib import Path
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

# Hook 类业务段的键名清单：这些段一律由 Python 声明，不得回填到 plugin.yaml。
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

# 允许在 api_version 2 下由 YAML 声明的加载期业务段集合。
YAML_DECLARED_BUSINESS_KEYS = frozenset({"database_models"})

# F1 阶段仍需校验的插件及其生效业务段条数期望；空字典表示只做通用校验。
F1_REMAINING_EXPECTATIONS = {
    "install-repair-agent": {
        "plugin_hooks": 1,
    },
    # 调度器与 Agent 工具子包的 hook 业务定义同样必须留在 Python 声明里；
    # 精确条数由 tests/scheduler/test_manifest.py 与
    # tests/agent_optimizer/test_manifest.py 分别锁定，这里只做原始清单
    # 不得回填业务段的通用校验。
    "training-core": {},
}


def _raw_manifest(plugin_id: str) -> dict:
    """读取插件 plugin.yaml 的原始内容，不做任何加载期加工。

    Args:
        plugin_id: 插件标识。

    Returns:
        dict: plugin.yaml 解析出的字典，文件为空时返回空字典。
    """
    return yaml.safe_load((_plugin_dir(plugin_id) / "plugin.yaml").read_text(encoding="utf-8")) or {}


def _effective_manifest(plugin_id: str) -> tuple[dict, dict]:
    """合并插件类的 Hook 定义与 YAML 声明，得到生效的业务定义清单。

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


def test_all_plugin_yaml_files_keep_hook_business_definitions_out_of_raw_yaml():
    """全部受检插件的 plugin.yaml 不含 Hook 业务段，且数据契约版本匹配。"""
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
    """生效业务段条数符合期望，且路由/API/Hook/前端/模型条目均可用。"""
    raw = _raw_manifest(plugin_id)
    hook_manifest, effective = _effective_manifest(plugin_id)

    for key in expected:
        assert len(effective.get(key) or []) == expected[key]
        if key in YAML_DECLARED_BUSINESS_KEYS and raw.get("api_version") == 2:
            assert raw.get(key), f"{plugin_id}:{key} must remain a load-time declaration"
            continue
        assert key not in raw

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
