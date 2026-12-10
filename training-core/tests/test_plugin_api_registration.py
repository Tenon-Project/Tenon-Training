"""训练插件 API 注册完整性测试。

验证插件声明的 ``@plugin_api`` 都有对应的实现，且被调用的 plugin_api
都有声明，防止运行时 "插件未注册 API" 错误。

调度器子包 2026-12 并入 training-core：调度器的 ``@plugin_api`` 声明位于
``backend/scheduler/hooks.py``，进程内调用改为 ``call_training_core``（显式
注册表查找），注册表键即 ``backend/scheduler/__init__.py`` 中的函数表。
"""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from unittest import TestCase


class PluginApiRegistrationTests(TestCase):
    """Plugin API 注册完整性测试。

    通过静态扫描插件源码中的 ``@plugin_api`` 声明和 ``call_plugin_api`` 调用，
    确保每个声明的 API 都有实现，每个调用的 API 都有声明，
    防止运行时 "插件未注册 API" 错误。
    """

    PLUGIN_PATHS: dict[str, str] = {
        "training-agent-optimizer": "training/training-agent-optimizer/backend",
        "training-runner-docker": "training/training-runner-docker/backend",
        "training-runner-venv": "training/training-runner-venv/backend",
    }

    # training-core 的 plugin_api 声明分散在主 hooks 与调度器子包 hooks。
    TRAINING_CORE_HOOK_FILES: tuple[str, ...] = (
        "training/training-core/backend/hooks.py",
        "training/training-core/backend/scheduler/hooks.py",
    )
    TRAINING_CORE_SCHEDULER_DIR = "training/training-core/backend/scheduler"
    TRAINING_CORE_SCHEDULER_REGISTRY = "training/training-core/backend/scheduler/__init__.py"

    @classmethod
    def _root(cls) -> Path:
        return Path(__file__).resolve().parents[3]

    def _declared_core_apis(self) -> tuple[set[str], dict[str, Path]]:
        """返回 core 两处 hooks 声明的 API 集合与各自的文件路径。"""
        declared: set[str] = set()
        location: dict[str, Path] = {}
        for relative in self.TRAINING_CORE_HOOK_FILES:
            path = self._root() / relative
            if not path.exists():
                continue
            names = self._extract_plugin_api_declarations(str(path))
            declared.update(names)
            for name in names:
                location.setdefault(name, path)
        return declared, location

    @classmethod
    def _extract_plugin_api_declarations(cls, hooks_path: str) -> set[str]:
        """从 hooks.py 中提取所有 @plugin_api 声明。

        Args:
            hooks_path: hooks.py 文件路径。

        Returns:
            声明的 API 名称集合。
        """
        with open(hooks_path, "r", encoding="utf-8") as f:
            content = f.read()

        pattern = r'@plugin_api\(name="([^"]+)"'
        return set(re.findall(pattern, content))

    @classmethod
    def _extract_plugin_api_calls(cls, plugin_dir: str) -> dict[str, set[str]]:
        """从插件目录中提取所有 call_plugin_api 调用。

        Args:
            plugin_dir: 插件 backend 目录路径。

        Returns:
            {target_plugin_id: {api_name, ...}} 字典。
        """
        calls: dict[str, set[str]] = {}

        for root, _, files in os.walk(plugin_dir):
            for file in files:
                if not file.endswith(".py"):
                    continue
                file_path = os.path.join(root, file)
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        content = f.read()
                except (OSError, IOError):
                    continue

                # Match call_plugin_api("plugin_id", "api_name", ...)
                pattern = r'call_plugin_api\(\s*"([^"]+)"\s*,\s*"([^"]+)"'
                for match in re.finditer(pattern, content):
                    target_plugin = match.group(1)
                    api_name = match.group(2)
                    if target_plugin not in calls:
                        calls[target_plugin] = set()
                    calls[target_plugin].add(api_name)

        return calls

    @classmethod
    def _inprocess_core_registry(cls) -> set[str]:
        """从调度器包 ``call_training_core`` 的函数表提取已注册 API 名称。"""
        registry_path = cls._root() / cls.TRAINING_CORE_SCHEDULER_REGISTRY
        tree = ast.parse(registry_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not isinstance(node.value, ast.Dict):
                continue
            keys = {
                key.value
                for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
            if keys and all(name.startswith("training.") for name in keys):
                return keys
        raise AssertionError("调度器进程内 API 注册表未找到")

    @classmethod
    def _inprocess_core_calls(cls) -> set[str]:
        """扫描调度器子包中的 ``call_training_core("training.x", ...)`` 调用。"""
        scheduler_dir = cls._root() / cls.TRAINING_CORE_SCHEDULER_DIR
        called: set[str] = set()
        pattern = r'call_training_core\(\s*["\'](training\.[^"\']+)["\']'
        for root, _, files in os.walk(scheduler_dir):
            for file in files:
                if not file.endswith(".py"):
                    continue
                path = os.path.join(root, file)
                try:
                    content = Path(path).read_text(encoding="utf-8")
                except OSError:
                    continue
                called.update(re.findall(pattern, content))
        return called

    def test_training_core_plugin_apis_are_declared(self) -> None:
        """training-core（含调度器子包）的 plugin_api 声明都有函数实现。"""
        declared, location = self._declared_core_apis()
        self.assertTrue(declared, "training-core 未找到任何 plugin_api 声明")

        for api_name in sorted(declared):
            hooks_path = location[api_name]
            content = hooks_path.read_text(encoding="utf-8")
            api_pattern = rf'@plugin_api\(name="{re.escape(api_name)}"[^)]*\)\n(?:@[^\n]+\n)*def\s+(\w+)'
            if not re.search(api_pattern, content):
                self.fail(
                    f"{hooks_path.name} 的 plugin_api '{api_name}' 声明后未找到对应的函数实现"
                )

    def test_scheduler_inprocess_core_calls_are_registered(self) -> None:
        """调度器子包的进程内 core 调用必须命中显式注册表。"""
        registry = self._inprocess_core_registry()
        called = self._inprocess_core_calls()
        self.assertTrue(called, "调度器子包未找到 call_training_core 调用")
        missing = called - registry
        if missing:
            self.fail(
                f"调度器子包调用了未注册的 training-core 内部 API: {', '.join(sorted(missing))}"
            )

    def test_training_agent_optimizer_calls_have_declarations(self) -> None:
        """training-agent-optimizer 调用的 training-core API 都有声明。"""
        agent_dir = self._root() / self.PLUGIN_PATHS["training-agent-optimizer"]
        if not agent_dir.exists():
            self.skipTest(f"{agent_dir} 不存在")
        declared, _location = self._declared_core_apis()

        calls = self._extract_plugin_api_calls(str(agent_dir))
        called_from_agent = calls.get("training-core", set())

        missing = called_from_agent - declared
        if missing:
            missing_list = ", ".join(sorted(missing))
            self.fail(
                f"training-agent-optimizer 调用了以下 training-core API，"
                f"但 training-core 未声明对应的 @plugin_api: {missing_list}"
            )

    def test_all_plugin_api_calls_have_declarations(self) -> None:
        """所有插件调用的 training-core API 都有声明。"""
        declared, _location = self._declared_core_apis()
        all_called: set[str] = set()

        for plugin_dir in self.PLUGIN_PATHS.values():
            plugin_path = self._root() / plugin_dir
            if not plugin_path.exists():
                continue
            calls = self._extract_plugin_api_calls(str(plugin_path))
            all_called.update(calls.get("training-core", set()))

        missing = all_called - declared
        if missing:
            missing_list = ", ".join(sorted(missing))
            self.fail(
                f"以下 training-core API 被其他插件调用，但未被声明: {missing_list}"
            )

    def test_training_core_declared_apis_have_callers(self) -> None:
        """training-core 声明的 plugin_api 至少有一个调用方（可选检查）。

        本测试仅作为信息性检查，不强制要求所有声明的 API 都必须被调用。
        有些 API 是公开接口，供外部使用。
        """
        declared, _location = self._declared_core_apis()
        all_called = self._inprocess_core_calls()

        for plugin_dir in self.PLUGIN_PATHS.values():
            plugin_path = self._root() / plugin_dir
            if not plugin_path.exists():
                continue
            calls = self._extract_plugin_api_calls(str(plugin_path))
            all_called.update(calls.get("training-core", set()))

        # 仅记录未调用的 API，不失败
        unused = declared - all_called
        if unused:
            import warnings
            unused_list = ", ".join(sorted(unused))
            warnings.warn(
                f"以下 training-core plugin_api 未被其他插件调用（可能是公开接口）: {unused_list}",
                UserWarning,
            )
