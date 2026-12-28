"""加载 training-workspace 插件测试清单的辅助模块。"""
from src.tests.plugin_modules import plugin_paths_for, PluginPaths


def load_test_manifest(plugin_id: str = "training-workspace") -> dict:
    """按插件标识定位插件根并加载其 manifest 字典。"""
    root = plugin_paths_for(__file__).root
    return PluginPaths(root.parent / plugin_id).load_manifest()
