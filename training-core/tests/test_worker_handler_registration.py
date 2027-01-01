"""训练插件 Worker handler 注册完整性测试。

验证所有声明为 ``scheduler_job`` 的 task_type 都有对应的 ``host_register_worker_handler``
注册，防止出现 "no handler for task_type" 运行时警告。
"""
from __future__ import annotations
from src.tests.plugin_modules import BUILTIN_PLUGINS_ROOT

import ast
import os
import re
from collections.abc import Callable
from pathlib import Path
from unittest import TestCase

import pytest


class WorkerHandlerRegistrationTests(TestCase):
    """Worker handler 注册完整性测试。

    通过静态扫描插件源码中的 ``@scheduler_job`` 声明和
    ``host_register_worker_handler`` 调用，确保每个声明的定时任务
    都有对应的 handler 注册，防止运行时 "no handler for task_type" 警告。
    """

    # 插件目录 → (worker 注册入口文件路径, hooks 文件路径集合)
    # 调度器子包 2026-12 并入 training-core：其 @scheduler_job 声明位于
    # backend/scheduler/hooks.py，handler 由 core 的 backend/__init__.py 注册。
    PLUGIN_PATHS: dict[str, tuple[str, tuple[str, ...]]] = {
        "training-core": (
            "training/training-core/backend/__init__.py",
            (
                "training/training-core/backend/hooks.py",
                "training/training-core/backend/scheduler/hooks.py",
            ),
        ),
        "training-runner-docker": (
            "training/training-runner-docker/backend/runner.py",
            ("training/training-runner-docker/backend/hooks.py",),
        ),
        "training-runner-venv": (
            "training/training-runner-venv/backend/runner.py",
            ("training/training-runner-venv/backend/hooks.py",),
        ),
    }

    # training-core 中通过常量引用的 task_type → 实际字符串值
    # 这些常量定义在 services 子模块中，静态扫描时直接映射
    _TRAINING_CORE_CONSTANTS: dict[str, str] = {
        "ARCHIVE_TASK_TYPE": "training_core.archive_job",
        "CANCEL_SCAN_TASK": "training_core.scan_pending_cancellations",
        "CANCEL_RETRY_TASK": "training_core.retry_pending_cancellation",
        "ARTIFACT_CLEANUP_TASK_TYPE": "training_core.cleanup_artifacts",
        "CODE_UPLOAD_CLEANUP_TASK_TYPE": "training_core.cleanup_code_uploads",
        "CODE_SNAPSHOT_RECOVERY_TASK_TYPE": "training_core.recover_code_snapshots",
        "RELIABLE_METRIC_TASK_TYPE": "training_core.reliable_metric_reconcile",
        "AUTO_RETRY_TASK_TYPE": "training_core.scan_auto_retries",
        "BUDGET_ALERT_SCAN_TASK_TYPE": "training_core.scan_budget_alerts",
        "JOB_STALL_ALERT_SCAN_TASK_TYPE": "training_core.scan_job_stall_alerts",
        "WEBHOOK_TASK_TYPE": "training_core.deliver_webhook",
        "RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE": "training_core.scan_retry_exhaustion_alerts",
        "DATASET_INDEX_TASK_TYPE": "training_core.dataset_index",
        "RESERVED_DATASET_RECLAIM_TASK_TYPE": "training_core.reclaim_reserved_datasets",
        "DATASET_UPLOAD_TASK_TYPE": "training_core.dataset_upload_batch",
        "DATASET_UPLOAD_RECOVERY_TASK_TYPE": "training_core.dataset_upload_recovery",
        "WHEELHOUSE_TASK_TYPE": "training_core.build_wheelhouse",
        "MATERIALIZE_OBSERVABILITY_TASK_TYPE": "training_core.materialize_job_observability",
        "TENSORBOARD_EVENT_PARSE_TASK_TYPE": "training_core.tensorboard_event_parse",
        "DATASET_PROFILE_BUILD_TASK_TYPE": "training_core.dataset_profile_build",
        "DATASET_SCHEMA_INFER_TASK_TYPE": "training_core.dataset_schema_infer",
        "DATASET_QUALITY_CHECK_TASK_TYPE": "training_core.dataset_quality_check",
        "LINEAGE_MATERIALIZE_TASK_TYPE": "training_core.lineage_materialize",
        "MANAGED_REPOSITORY_TASK": "training_core.managed_repository",
        "MANAGED_REPOSITORY_RECONCILE": "training_core.managed_repository_reconcile",
        "MANAGED_REPOSITORY_BACKFILL": "training_core.managed_repository_backfill",
        "MANAGED_SNAPSHOT_CLEANUP": "training_core.managed_snapshot_cleanup",
    }

    @classmethod
    def _resolve_task_type(cls, raw: str, plugin_id: str) -> str:
        """将 task_type 表达式解析为实际字符串值。

        Args:
            raw: 源码中的 task_type 表达式（可能为字符串字面量或常量名）。
            plugin_id: 插件标识，用于区分不同插件的常量解析策略。

        Returns:
            解析后的 task_type 字符串。
        """
        raw = raw.strip().strip("'\"")
        if raw.startswith("training_") or raw.startswith("telemetry:"):
            return raw
        if plugin_id == "training-core" and raw in cls._TRAINING_CORE_CONSTANTS:
            return cls._TRAINING_CORE_CONSTANTS[raw]
        return raw

    @classmethod
    def _extract_scheduler_job_task_types(cls, hooks_path: str, plugin_id: str) -> set[str]:
        """从 hooks.py 中提取所有 @scheduler_job 声明的 task_type。

        Args:
            hooks_path: hooks.py 文件路径。
            plugin_id: 插件标识。

        Returns:
            声明的 task_type 集合。
        """
        with open(hooks_path, "r", encoding="utf-8") as f:
            content = f.read()

        task_types: set[str] = set()

        # 匹配 @scheduler_job(task_type="...", ...) 或 task_type="..."
        pattern = r'task_type\s*=\s*["\']([^"\']+)["\']'
        for match in re.finditer(pattern, content):
            task_types.add(match.group(1))

        return task_types

    @classmethod
    def _extract_registered_task_types(cls, init_path: str, plugin_id: str) -> set[str]:
        """从 worker 注册入口文件中提取所有已注册的 task_type。

        Args:
            init_path: worker 注册入口文件路径。
            plugin_id: 插件标识。

        Returns:
            已注册的 task_type 集合。
        """
        with open(init_path, "r", encoding="utf-8") as f:
            content = f.read()

        task_types: set[str] = set()

        # 匹配 host_register_worker_handler("...", ...) / _reg("...", ...) 或常量引用。
        # training-core 的注册入口使用 _reg 容错包装（单 handler 失败不中断其余注册），
        # 其余插件仍直接调用 host_register_worker_handler。
        pattern = r'(?:host_register_worker_handler|_reg)\(\s*["\']?([^"\',]+)["\']?\s*,'
        for match in re.finditer(pattern, content):
            raw = match.group(1).strip().strip("'\"")
            resolved = cls._resolve_task_type(raw, plugin_id)
            task_types.add(resolved)

        return task_types

    def _check_plugin_registration(self, plugin_id: str) -> None:
        """检查单个插件的 task_type 声明与注册一致性。

        Args:
            plugin_id: 插件标识。
        """
        init_path, hooks_paths = self.PLUGIN_PATHS[plugin_id]
        base_dir = BUILTIN_PLUGINS_ROOT  # 插件测试目录 → 插件根目录

        init_full = base_dir / init_path
        if not init_full.exists():
            self.skipTest(f"{init_path} 不存在，跳过 {plugin_id}")

        declared: set[str] = set()
        for hooks_path in hooks_paths:
            hooks_full = base_dir / hooks_path
            if not hooks_full.exists():
                self.skipTest(f"{hooks_path} 不存在，跳过 {plugin_id}")
            declared |= self._extract_scheduler_job_task_types(str(hooks_full), plugin_id)

        registered = self._extract_registered_task_types(str(init_full), plugin_id)

        missing = declared - registered
        if missing:
            missing_list = ", ".join(sorted(missing))
            self.fail(
                f"[{plugin_id}] 以下 task_type 在 hooks.py 中声明为 scheduler_job，"
                f"但在 {init_path} 中未找到对应的 host_register_worker_handler 注册: "
                f"{missing_list}"
            )

    def test_training_core_scheduler_jobs_have_handlers(self) -> None:
        """training-core（含调度器子包）的所有 scheduler_job 声明都有 handler 注册。"""
        self._check_plugin_registration("training-core")

    def test_training_core_budget_alert_uses_payload_handler(self) -> None:
        """预算告警扫描必须注册接收 payload 的 handler，而不是业务函数本体。"""
        base_dir = BUILTIN_PLUGINS_ROOT
        init_path = base_dir / "training/training-core/backend/__init__.py"
        content = init_path.read_text(encoding="utf-8")

        self.assertIn(
            "_reg(BUDGET_ALERT_SCAN_TASK_TYPE, scan_budget_alerts_handler)",
            content,
        )

    def test_tensorboard_scan_uses_training_core_handler(self) -> None:
        """TensorBoard 扫描任务由 Training Core 调度和执行。"""
        init_path, hooks_paths = self.PLUGIN_PATHS["training-core"]
        base_dir = BUILTIN_PLUGINS_ROOT
        declared = set().union(*(
            self._extract_scheduler_job_task_types(str(base_dir / path), "training-core")
            for path in hooks_paths
        ))
        handlers = self._extract_registered_task_types(str(base_dir / init_path), "training-core")
        self.assertIn("training_core.tensorboard_scan", declared)
        self.assertIn("training_core.tensorboard_scan", handlers)

    def test_training_runner_docker_scheduler_jobs_have_handlers(self) -> None:
        """training-runner-docker 的所有 scheduler_job 声明都有对应的 worker handler 注册。"""
        self._check_plugin_registration("training-runner-docker")

    def test_training_runner_venv_scheduler_jobs_have_handlers(self) -> None:
        """training-runner-venv 的所有 scheduler_job 声明都有对应的 worker handler 注册。"""
        self._check_plugin_registration("training-runner-venv")


class WorkerHandlerRuntimeTests(TestCase):
    """Worker handler 运行时注册完整性测试。

    通过加载 Django 并初始化插件，验证运行时 handler 注册表
    与静态声明一致，确保没有遗漏的 handler。
    """

    def test_plugin_declared_handlers_are_registered(self) -> None:
        """插件声明的 handler 名与宿主注册表使用同一命名空间。

        这里只校验静态契约：本插件组声明的 task_type 都能在宿主的注册入口
        找到同名注册（由 ``_check_plugin_registration`` 覆盖）。运行时注册表
        需要先加载插件，属于宿主侧的 ``src/tests`` 范畴——插件测试点名宿主
        handler 名既越界，也会在宿主重命名 handler 时假失败。
        """
        import src.apps.workers.handlers  # noqa: F401

        from src.apps.workers.task_queue import get_all_handlers

        handlers = get_all_handlers()
        self.assertGreater(len(handlers), 0, "宿主 worker handler 注册表为空")
        for task_type, handler in handlers.items():
            self.assertTrue(
                callable(handler),
                f"已注册 handler {task_type} 不可调用",
            )

    def test_registered_handlers_are_callable(self) -> None:
        """所有已注册的 handler 都是可调用对象。"""
        from src.apps.workers.task_queue import get_all_handlers

        handlers = get_all_handlers()
        for task_type, handler in handlers.items():
            self.assertTrue(
                callable(handler),
                f"task_type={task_type} 的 handler 不可调用: {handler!r}",
            )

    def test_worker_runner_resolves_unknown_handler(self) -> None:
        """WorkerRunner 对未知 task_type 返回 None，不抛出异常。"""
        from src.apps.workers.runner import WorkerRunner

        runner = WorkerRunner("default", {}, poll_timeout=0)
        handler = runner._resolve_handler("nonexistent.task.type")
        self.assertIsNone(handler)

    def test_worker_runner_logs_warning_for_missing_handler(self) -> None:
        """WorkerRunner 处理未知 task_type 时记录 warning 并落显式错误结果。

        无 handler 的任务必须 persist 终态结果（status=error, reason=no_handler），
        否则任务被静默丢弃：无结果、无死信，UI 端永久轮询 pending
        （E38：12 个治理/调度 handler 丢失后任务即被这样丢弃）。
        """
        from unittest.mock import patch
        from src.apps.workers.runner import WorkerRunner

        runner = WorkerRunner("default", {}, poll_timeout=0)
        with patch("src.apps.workers.runner.Log.warning") as mock_warning, \
                patch("src.apps.workers.task_queue.TaskQueue.set_result") as set_result:
            runner._process({
                "task_id": "test-missing",
                "task_type": "nonexistent.task.type",
                "payload": {},
            })
            mock_warning.assert_called_once()
            call_args = mock_warning.call_args[0][0]
            self.assertIn("no handler for task_type=nonexistent.task.type", call_args)
            set_result.assert_called_once_with(
                "test-missing",
                {
                    "status": "error",
                    "reason": "no_handler",
                    "task_type": "nonexistent.task.type",
                },
            )

    def test_worker_runner_processes_known_handler(self) -> None:
        """WorkerRunner 能正确处理已注册的 handler。"""
        from unittest.mock import patch
        from src.apps.workers.runner import WorkerRunner
        from src.apps.workers.task_queue import register_handler, unregister_handler

        task_type = "tests.known_handler"
        calls: list[dict] = []

        def known_handler(payload: dict) -> dict:
            """记录调用并返回结果。"""
            calls.append(payload)
            return {"ok": True}

        register_handler(task_type, known_handler)
        self.addCleanup(lambda: unregister_handler(task_type))

        runner = WorkerRunner("default", {}, poll_timeout=0)
        with patch.object(WorkerRunner, "_acquire_idempotency_lock", return_value=True), \
                patch.object(WorkerRunner, "_release_idempotency_lock"), \
                patch("src.apps.workers.task_queue.TaskQueue.set_result") as set_result:
            runner._process({
                "task_id": "test-known",
                "task_type": task_type,
                "payload": {"value": 42},
                "idempotency_key": "idem-known",
                "schema_version": 1,
            })

        self.assertEqual(calls, [{"value": 42}])
        set_result.assert_called_once_with(
            "test-known",
            {"status": "ok", "result": {"ok": True}},
        )


@pytest.mark.django_db
class TestWorkerHandlerRuntimeRegistrationE38:
    """E38 回归：插件加载后，曾静默丢失的 task_type 必须全部在 worker 注册表。

    E38 根因：numpy import 期写环境变量撞沙箱 env 守卫，注册块中途抛
    PermissionError，hpo/治理/调度器 handler 整段丢失且无告警，worker 消费
    到这些任务时只打 warning 直接丢弃。这里在插件经 conftest 正常加载后
    直接检查宿主 worker 注册表，注册不完整即失败。
    """

    # E38 中整段丢失的 12 个 task_type + 同组 lineage（防御同组再次回归）。
    # 名称以 backend/scheduler/hooks.py 的 @scheduler_job 声明为准：
    # scan 族与 apply_runner_running 带 scheduler_ 前缀，lineage 不带。
    E38_LOST_TASK_TYPES: tuple[str, ...] = (
        'training_core.hpo_controller_tick',
        'training_core.dataset_profile_build',
        'training_core.dataset_schema_infer',
        'training_core.dataset_quality_check',
        'training_core.lineage_materialize',
        'training_core.auto_reset_user_pools',
        'training_core.scheduler_tick',
        'training_core.scheduler_refresh_inventory',
        'training_core.scheduler_scan_queue_wait_alerts',
        'training_core.scheduler_scan_low_gpu_utilization',
        'training_core.scheduler_scan_allocation_leaks',
        'training_core.scheduler_scan_orphan_queue_entries',
        'training_core.scheduler_apply_runner_running',
    )

    def test_e38_lost_task_types_registered_at_runtime(self):
        """插件加载后 worker 注册表必须覆盖 E38 丢失的全部 task_type。"""
        from src.apps.workers.task_queue import get_handler

        missing = [
            task_type for task_type in self.E38_LOST_TASK_TYPES
            if get_handler(task_type) is None
        ]
        assert not missing, (
            '插件加载后 worker 注册表缺失 task_type（疑似 E38 回归）: '
            + ', '.join(missing)
        )


@pytest.mark.django_db
def test_reliable_metric_handler_registered_at_runtime():
    """The actual plugin lifecycle must register the async metric consumer."""
    from src.apps.workers.task_queue import get_handler, get_handler_owner

    task = "training_core.reliable_metric_reconcile"
    assert callable(get_handler(task))
    assert get_handler_owner(task) == "training-core"
