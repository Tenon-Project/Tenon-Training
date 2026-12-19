"""训练插件 API 注册完整性测试。

验证插件声明的 ``@plugin_api`` 都有对应的实现，且被调用的 plugin_api
都有声明，防止运行时 "插件未注册 API" 错误。

调度器子包 2026-12 并入 training-core：调度器的 ``@plugin_api`` 声明位于
``backend/scheduler/hooks.py``，进程内调用改为 ``call_training_core``（显式
注册表查找），注册表键即 ``backend/scheduler/__init__.py`` 中的函数表。
"""
from __future__ import annotations
from src.tests.plugin_modules import BUILTIN_PLUGINS_ROOT

import ast
import json
import re
from pathlib import Path
from unittest import TestCase

import yaml


class PluginApiRegistrationTests(TestCase):
    """Plugin API 注册完整性测试。

    通过静态扫描插件源码中的 ``@plugin_api`` 声明和 ``call_plugin_api`` 调用，
    确保每个声明的 API 都有实现，每个调用的 API 都有声明，
    防止运行时 "插件未注册 API" 错误。
    """

    PLUGIN_PATHS: dict[str, str] = {
        "training-workspace": "training/training-workspace/backend",
        "training-cvat": "training/training-cvat/backend",
        "training-runner-docker": "training/training-runner-docker/backend",
        "training-runner-venv": "training/training-runner-venv/backend",
    }

    # training-core 的 plugin_api 声明分散在主 hooks 与调度器子包 hooks。
    TRAINING_CORE_HOOK_FILES: tuple[str, ...] = (
        "training/training-core/backend/hooks.py",
        "training/training-core/backend/scheduler/hooks.py",
    )
    TRAINING_CORE_SCHEDULER_DIR = "training/training-core/backend/scheduler"
    TRAINING_CORE_AGENT_DIR = "training/training-core/backend/agent_optimizer"
    TRAINING_CORE_SCHEDULER_REGISTRY = "training/training-core/backend/inprocess_api.py"

    @classmethod
    def _root(cls) -> Path:
        return BUILTIN_PLUGINS_ROOT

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

        pattern = r"""@plugin_api\(\s*name\s*=\s*['"]([^'"]+)['"]"""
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

        for path in Path(plugin_dir).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "call_plugin_api" not in source:
                continue
            tree = ast.parse(source, filename=str(path))
            constants = {
                node.targets[0].id: node.value.value
                for node in tree.body
                if isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or len(node.args) < 2:
                    continue
                if not isinstance(node.func, (ast.Attribute, ast.Name)):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                if name not in {"call_plugin_api", "call_plugin_api_delegated"}:
                    continue
                values = [
                    arg.value if isinstance(arg, ast.Constant) else
                    constants.get(arg.id) if isinstance(arg, ast.Name) else None
                    for arg in node.args[:2]
                ]
                target, operation = values
                if isinstance(target, str) and isinstance(operation, str):
                    calls.setdefault(target, set()).add(operation)

        return calls

    @classmethod
    def _inprocess_core_registry(cls) -> set[str]:
        """从进程内注册表（``backend/inprocess_api.py``）提取已注册 API 名称。"""
        registry_path = cls._root() / cls.TRAINING_CORE_SCHEDULER_REGISTRY
        source = registry_path.read_text(encoding="utf-8")
        names = set(re.findall(r"'(training\.[a-z0-9_.]+)':\s", source))
        if not names:
            raise AssertionError("进程内 API 注册表未找到")
        return names

    @classmethod
    def _inprocess_core_calls(cls, directory: str, names: tuple[str, ...]) -> set[str]:
        called: set[str] = set()
        for path in (cls._root() / directory).rglob("*.py"):
            parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(parsed):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else ""
                )
                argument = node.args[0]
                if name in names and isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    called.add(argument.value)
        return called

    def test_training_core_plugin_apis_are_declared(self) -> None:
        """training-core（含调度器子包）的 plugin_api 声明都有函数实现。"""
        declared, location = self._declared_core_apis()
        self.assertTrue(declared, "training-core 未找到任何 plugin_api 声明")

        for api_name in sorted(declared):
            hooks_path = location[api_name]
            content = hooks_path.read_text(encoding="utf-8")
            api_pattern = rf"""@plugin_api\(\s*name\s*=\s*['"]{re.escape(api_name)}['"][^)]*\)\n(?:@[^\n]+\n)*def\s+(\w+)"""
            if not re.search(api_pattern, content):
                self.fail(
                    f"{hooks_path.name} 的 plugin_api '{api_name}' 声明后未找到对应的函数实现"
                )

    def test_scheduler_inprocess_core_calls_are_registered(self) -> None:
        """调度器子包的进程内 core 调用必须命中显式注册表。"""
        registry = self._inprocess_core_registry()
        called = self._inprocess_core_calls(self.TRAINING_CORE_SCHEDULER_DIR, ("call_training_core",))
        self.assertTrue(called, "调度器子包未找到 call_training_core 调用")
        missing = called - registry
        if missing:
            self.fail(
                f"调度器子包调用了未注册的 training-core 内部 API: {', '.join(sorted(missing))}"
            )

    def test_agent_inprocess_core_calls_are_registered(self) -> None:
        called = self._inprocess_core_calls(self.TRAINING_CORE_AGENT_DIR, ("call_core_api", "_call_core"))
        self.assertTrue(called, "Agent 工具子包未找到进程内 core 调用")
        self.assertEqual(called - self._inprocess_core_registry(), set())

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
        """区分直接调用、动态授权、进程内注册和公开接口契约。"""
        from training_core_manifest_utils import effective_manifest

        declared, _ = self._declared_core_apis()
        published = {api["name"] for api in effective_manifest()["plugin_apis"] if api.get("handler")}
        self.assertFalse(declared - published, "接口未绑定到运行时处理函数")
        referenced = self._inprocess_core_registry()
        referenced.update(self._inprocess_core_calls("training/training-core/backend/api", ("_call_scheduler",)))
        referenced.update(self._inprocess_core_calls(self.TRAINING_CORE_SCHEDULER_DIR, ("call_training_core",)))
        referenced.update(self._inprocess_core_calls(self.TRAINING_CORE_AGENT_DIR, ("call_core_api", "_call_core")))
        prefix = "plugin.api:training-core."
        for plugin_dir in self.PLUGIN_PATHS.values():
            backend = self._root() / plugin_dir
            if not backend.exists():
                continue
            referenced.update(self._extract_plugin_api_calls(str(backend)).get("training-core", set()))
            manifest = yaml.safe_load((backend.parent / "plugin.yaml").read_text(encoding="utf-8"))
            for grant in manifest["permissions"]:
                permission = grant["permission"] if isinstance(grant, dict) else grant
                if permission.startswith(prefix) and "*" not in permission:
                    self.assertIn(permission.removeprefix(prefix), declared)
                    referenced.add(permission.removeprefix(prefix))

        core = self._root() / "training/training-core"
        upload = core / "backend/services"
        referenced.update(self._extract_plugin_api_calls(str(upload)).get("training-core", set()))
        contracts = set()
        for path in (core / "contracts/plugin-api").glob("*.schema.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            contracts.update(item["name"] for item in payload.get("plugin_api", [payload]))
        public_queries = {
            "training.experiment.get",
            "scheduler.queue.snapshot",
            "scheduler.alloc.list",
            "scheduler.resource_pool.assignment_options",
        }
        self.assertEqual(declared - referenced - contracts, public_queries)
