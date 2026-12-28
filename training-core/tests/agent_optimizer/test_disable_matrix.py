"""训练插件组合并后的依赖/禁用矩阵。

原文件验证独立 ``training-agent-optimizer`` 插件（依赖 training-core 与
agent-core）的禁用级联。优化器 2026-12 并入 training-core 后，这些场景已不
存在；这里保留合并后仍需守住的三条边界：
- 已退役插件（training-scheduler / training-agent-optimizer）不再出现在清单依赖里
- 训练 runner 只依赖 training-core，不再依赖已删除插件
- training-core 没有来自训练插件组的前置依赖，可自由启停

宿主自身的依赖检查行为由 ``src/tests`` 的 plugin manager 用例覆盖，这里不
重复造测试。
"""
from src.tests.plugin_modules import plugin_paths_for

from importlib import import_module
from pathlib import Path

import pytest
import yaml
from src.tests.base import BaseTestCase


TRAINING_ROOT = plugin_paths_for(__file__).root.parent


def _plugin_model():
    """返回插件 ORM 模型类，避免模块级导入触发应用未就绪。"""
    return import_module("src.apps.plugin.models").Plugin


def _manifest(plugin_id: str) -> dict:
    """读取指定插件的 plugin.yaml 清单并解析为字典。"""
    path = TRAINING_ROOT / plugin_id / "plugin.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class TestMergedDependencyMatrix(BaseTestCase):
    """合并后训练插件组的依赖边界。"""

    def setUp(self):
        super().setUp()
        self.Plugin = _plugin_model()

    def test_retired_plugins_have_no_manifest(self):
        """验证已退役插件既无清单文件也无残留源码。"""
        for retired in ("training-scheduler", "training-agent-optimizer"):
            root = TRAINING_ROOT / retired
            assert not (root / "plugin.yaml").exists()
            if not root.exists():
                continue
            remaining = [
                path.relative_to(root)
                for entry in root.iterdir()
                if entry.name not in {"venv", "data", "logs", "__pycache__"}
                for path in (entry.rglob("*") if entry.is_dir() else (entry,))
                if path.is_file() and "__pycache__" not in path.relative_to(root).parts
            ]
            assert not remaining, f"{retired} 仍有源码文件: {remaining}"

    def test_core_has_no_training_group_dependencies(self):
        """core 不再依赖任何训练插件，也不依赖已删除的 agent-core。"""
        manifest = _manifest("training-core")
        dep_ids = {
            item["id"] for item in manifest.get("dependencies") or [] if isinstance(item, dict)
        }
        assert "training-scheduler" not in dep_ids
        assert "training-agent-optimizer" not in dep_ids
        assert "agent-core" not in dep_ids

    def test_runner_docker_depends_only_on_core(self):
        """验证 Docker runner 仅依赖 training-core。"""
        manifest = _manifest("training-runner-docker")
        dep_ids = {
            item["id"] for item in manifest.get("dependencies") or [] if isinstance(item, dict)
        }
        assert dep_ids == {"training-core"}

    def test_runner_venv_depends_only_on_core(self):
        """验证 venv runner 仅依赖 training-core。"""
        manifest = _manifest("training-runner-venv")
        dep_ids = {
            item["id"] for item in manifest.get("dependencies") or [] if isinstance(item, dict)
        }
        assert dep_ids == {"training-core"}

    def test_core_disable_is_not_blocked_by_retired_dependents(self):
        """验证已退役依赖者不会阻止 training-core 被禁用。"""
        self.Plugin.objects.update_or_create(
            name="training-core",
            defaults={
                "status": "enabled",
                "version": "0.3.0",
                "manifest": {"id": "training-core", "version": "0.3.0"},
            },
        )
        manager = import_module("src.apps.plugin.core.manager").plugin_manager
        manager._assert_no_enabled_dependents("training-core")
