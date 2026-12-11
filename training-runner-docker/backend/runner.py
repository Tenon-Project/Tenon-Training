"""TrainingRunnerDocker — 完整 RunnerPort 实现。

类本身只做：
- 维持 BasePlugin 生命周期 hooks
- 在 on_load 注册 worker handler（如有）；当前监控走线程，无需 worker
- 把 RunnerPort 7 个方法委托到 ``services.lifecycle`` 纯函数
- 把事件 handler 委托到 ``event_handlers`` 模块

设计注意（sandbox-deferred-import）：
所有 services 子模块的 import 都在方法体内进行；on_load 期间 sandbox 会
拦截 ``@dataclass`` 装饰器对类 ``__dict__`` 的写入，模块顶层不得加载任何
含 dataclass 定义的子模块。参考 ``training-core/backend/scheduler/__init__.py``
中的 shim 模式。
"""
from __future__ import annotations

from src.plugin_sdk import PluginService
from src.plugin_sdk.workload import (
    RUNNER_KIND_DOCKER,
    ExecHandle,
    GpuAllocationForRunner,
    JobSpecForRunner,
    LogChunk,
    PrepHandle,
    ProbeResult,
    RunnerCapability,
)
from src.plugin_sdk import Log


def _current_actor_context() -> dict[str, object]:
    """从可信 invocation 提取最终用户；后台调用保持最小空身份。"""
    from src.plugin_sdk.runtime import get_actor_user_id

    user_id = get_actor_user_id(default=None)
    if type(user_id) is int and user_id > 0:
        return {"user_id": user_id, "is_superuser": False}
    return {}


class TrainingRunnerDocker(PluginService):
    """Docker 训练 runner — 完整实现。

    满足 ``RunnerPort`` Protocol（``@runtime_checkable``），可通过
    ``isinstance(plugin, RunnerPort)`` 校验契约实现。
    """

    KIND = RUNNER_KIND_DOCKER

    plugin_id = "training-runner-docker"
    plugin_name = "Training Runner — Docker"
    version = "0.1.0"
    author = "Tenon"
    description = "Docker 容器训练任务启动器。"

    def on_load(self):
        # 注册 monitor tick 的 worker handler。
        # 这里用闭包 shim：monitor_tick_handler 模块会导入带 dataclass 的子模块，
        # 必须等 sandbox 解除 dataclass 装饰拦截之后再加载。
        self.host_register_worker_handler(
            "training_runner_docker.monitor_tick", self._monitor_tick_shim,
        )
        self.host_register_worker_handler(
            "training_runner_docker.cleanup", self._cleanup_task_shim,
        )
        self.host_register_worker_handler(
            "training_runner_docker.recover_artifact_cleanup", self._artifact_recovery_shim,
        )
        Log.info(
            f"[{self.plugin_id}] 已加载（prepare/launch/signal/probe/cleanup + monitor tick）"
        )

    def _monitor_tick_shim(self, payload):
        from .event_handlers import monitor_tick_handler
        return monitor_tick_handler(self, payload)

    def _artifact_recovery_shim(self, payload):
        from .event_handlers import recover_artifact_cleanup
        return recover_artifact_cleanup(self, payload)

    def _cleanup_task_shim(self, payload):
        """延迟加载并执行终态资源清理 Worker。"""
        from .event_handlers import cleanup_task_handler
        return cleanup_task_handler(self, payload)

    def on_enable(self):
        """启用事件订阅；调度器通过 KIND/manifest 自动发现本 Runner。"""
        Log.info(f"[{self.plugin_id}] 已启用（监听 training.scheduler.job.dispatched）")

    def on_disable(self):
        """停用 Runner；运行时发现会自动排除已卸载插件。"""
        Log.info(f"[{self.plugin_id}] 已禁用")

    # 事件订阅入口：manifest events 把它们绑到该方法名
    def on_scheduler_job_dispatched(self, event):
        # 延迟导入：event_handlers 模块导入了 dataclass DTO，必须在
        # sandbox 解除 dataclass 拦截之后才能加载。
        from .event_handlers import handle_scheduler_job_dispatched
        handle_scheduler_job_dispatched(self, event)

    def on_scheduler_job_cancel_requested(self, event):
        from .event_handlers import handle_scheduler_job_cancel_requested
        handle_scheduler_job_cancel_requested(self, event)

    # RunnerPort 7 个方法
    def capabilities(self) -> RunnerCapability:
        # 当前不声明任何附加能力；gang 调度与迁移能力尚未接入本运行器
        return RunnerCapability(kind=self.KIND, features=frozenset())

    def prepare(
        self,
        job: JobSpecForRunner,
        allocation: GpuAllocationForRunner,
    ) -> PrepHandle:
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_prepare

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_prepare(job, allocation, deps)
        return PrepHandle(handle_id=result.handle_id, runner_kind=self.KIND)

    def launch(self, prep_handle: PrepHandle) -> ExecHandle:
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_launch

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_launch(prep_handle.handle_id, deps)
        return ExecHandle(
            handle_id=result.handle_id,
            runner_kind=self.KIND,
            container_ids=(result.container_id,),
            started_at=result.started_at_ms,
        )

    def signal(self, exec_handle: ExecHandle, signal: str) -> None:
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_signal

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_signal(exec_handle.handle_id, signal, deps)

    def probe(self, exec_handle: ExecHandle) -> ProbeResult:
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_probe

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_probe(exec_handle.handle_id, deps)
        # 终态保证 exit_code 不为 None（DTO __post_init__ 要求）
        state = result["state"]
        exit_code = result.get("exit_code")
        if state in ("completed", "failed", "killed") and exit_code is None:
            exit_code = 0 if state == "completed" else -1
        last_hb = result.get("last_heartbeat")
        if last_hb is not None and not isinstance(last_hb, int):
            try:
                last_hb = int(last_hb)
            except (TypeError, ValueError):
                last_hb = None
        return ProbeResult(
            handle_id=exec_handle.handle_id,
            state=state,
            exit_code=exit_code,
            last_heartbeat=last_hb,
            finished_at=result.get("finished_at"),
        )

    def collect_logs(self, exec_handle: ExecHandle, since_offset: int, stream: str = "stdout") -> LogChunk:
        """收集日志块。支持 stdout/stderr 流选择（A3 修复）。"""
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_collect_logs

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_collect_logs(exec_handle.handle_id, int(since_offset), deps, stream=stream)
        return LogChunk(
            handle_id=exec_handle.handle_id,
            stream=result["stream"],
            offset=int(result["offset"]),
            data=bytes(result["data"]),
        )

    def cleanup(
        self,
        exec_handle: ExecHandle | None = None,
        retain_artifacts: bool = False,
    ) -> None:
        # 无参数时走宿主生命周期清理；有参数时才是 RunnerPort 任务清理。
        if exec_handle is None:
            return super().cleanup()

        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_cleanup

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_cleanup(exec_handle.handle_id, bool(retain_artifacts), deps)


__all__ = ["TrainingRunnerDocker"]
