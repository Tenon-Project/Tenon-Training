"""训练插件 API 注册完整性测试。

验证插件声明的 ``@plugin_api`` 都有对应的实现，且被调用的 plugin_api
都有声明，防止运行时 "插件未注册 API" 错误。
"""
from __future__ import annotations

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
        "training-core": "training/training-core/backend/hooks.py",
        "training-scheduler": "training/training-scheduler/backend",
        "training-agent-optimizer": "training/training-agent-optimizer/backend",
        "training-runner-docker": "training/training-runner-docker/backend",
        "training-runner-venv": "training/training-runner-venv/backend",
    }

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

                # Match call_training_core("api_name", ...) in training-scheduler
                if "training-scheduler" in plugin_dir:
                    pattern2 = r'call_training_core\(\s*["\'](training\.[^"\']+)["\']'
                    for match in re.finditer(pattern2, content):
                        api_name = match.group(1)
                        target_plugin = "training-core"
                        if target_plugin not in calls:
                            calls[target_plugin] = set()
                        calls[target_plugin].add(api_name)

        return calls

    def test_training_core_plugin_apis_are_declared(self) -> None:
        """training-core 的所有 plugin_api 声明都是有效的。"""
        hooks_path = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-core"]
        if not hooks_path.exists():
            self.skipTest(f"{hooks_path} 不存在")

        declared = self._extract_plugin_api_declarations(str(hooks_path))

        # 验证每个声明的 API 都有对应的函数实现
        with open(hooks_path, "r", encoding="utf-8") as f:
            content = f.read()

        for api_name in declared:
            # 检查是否有对应的函数定义
            func_pattern = rf'def\s+\w+\s*\([^)]*\)\s*(?:->\s*\w+\s*)?:\s*$'
            # 简化：检查 @plugin_api 后面是否有函数定义
            api_pattern = rf'@plugin_api\(name="{re.escape(api_name)}"[^)]*\)\n(?:@[^\n]+\n)*def\s+(\w+)'
            match = re.search(api_pattern, content)
            if not match:
                self.fail(
                    f"training-core 的 plugin_api '{api_name}' 声明后未找到对应的函数实现"
                )

    def test_training_scheduler_calls_have_declarations(self) -> None:
        """training-scheduler 调用的 training-core API 都有声明。"""
        scheduler_dir = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-scheduler"]
        training_core_hooks = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-core"]

        if not scheduler_dir.exists():
            self.skipTest(f"{scheduler_dir} 不存在")
        if not training_core_hooks.exists():
            self.skipTest(f"{training_core_hooks} 不存在")

        calls = self._extract_plugin_api_calls(str(scheduler_dir))
        called_from_scheduler = calls.get("training-core", set())

        declared = self._extract_plugin_api_declarations(str(training_core_hooks))

        missing = called_from_scheduler - declared
        if missing:
            missing_list = ", ".join(sorted(missing))
            self.fail(
                f"training-scheduler 调用了以下 training-core API，"
                f"但 training-core 未声明对应的 @plugin_api: {missing_list}"
            )

    def test_training_agent_optimizer_calls_have_declarations(self) -> None:
        """training-agent-optimizer 调用的 training-core API 都有声明。"""
        agent_dir = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-agent-optimizer"]
        training_core_hooks = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-core"]

        if not agent_dir.exists():
            self.skipTest(f"{agent_dir} 不存在")
        if not training_core_hooks.exists():
            self.skipTest(f"{training_core_hooks} 不存在")

        calls = self._extract_plugin_api_calls(str(agent_dir))
        called_from_agent = calls.get("training-core", set())
        declared = self._extract_plugin_api_declarations(str(training_core_hooks))

        missing = called_from_agent - declared
        if missing:
            missing_list = ", ".join(sorted(missing))
            self.fail(
                f"training-agent-optimizer 调用了以下 training-core API，"
                f"但 training-core 未声明对应的 @plugin_api: {missing_list}"
            )

    def test_all_plugin_api_calls_have_declarations(self) -> None:
        """所有插件调用的 training-core API 都有声明。"""
        training_core_hooks = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-core"]
        if not training_core_hooks.exists():
            self.skipTest(f"{training_core_hooks} 不存在")

        declared = self._extract_plugin_api_declarations(str(training_core_hooks))
        all_called: set[str] = set()

        for plugin_id, plugin_dir in self.PLUGIN_PATHS.items():
            if plugin_id == "training-core":
                continue
            plugin_path = Path(__file__).resolve().parents[3] / plugin_dir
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
        training_core_hooks = Path(__file__).resolve().parents[3] / self.PLUGIN_PATHS["training-core"]
        if not training_core_hooks.exists():
            self.skipTest(f"{training_core_hooks} 不存在")

        declared = self._extract_plugin_api_declarations(str(training_core_hooks))
        all_called: set[str] = set()

        for plugin_id, plugin_dir in self.PLUGIN_PATHS.items():
            if plugin_id == "training-core":
                continue
            plugin_path = Path(__file__).resolve().parents[3] / plugin_dir
            if not plugin_path.exists():
                continue
            calls = self._extract_plugin_api_calls(str(plugin_path))
            all_called.update(calls.get("training-core", set()))

        # 仅记录未调用的 API，不失败
        unused = declared - all_called
        if unused:
            # 使用 warning 而不是 fail，因为有些 API 是公开接口
            import warnings
            unused_list = ", ".join(sorted(unused))
            warnings.warn(
                f"以下 training-core plugin_api 未被其他插件调用（可能是公开接口）: {unused_list}",
                UserWarning,
            )
