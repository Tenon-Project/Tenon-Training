from src.tests.plugin_modules import plugin_paths_for, PluginPaths


def load_test_manifest(plugin_id: str = "training-workspace") -> dict:
    root = plugin_paths_for(__file__).root
    return PluginPaths(root.parent / plugin_id).load_manifest()
