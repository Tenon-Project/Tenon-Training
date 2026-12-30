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
    version = "0.1.1"
    author = "Tenon"
    description = "Docker 容器训练任务启动器。"

    def on_load(self):
        """插件加载钩子：注册 monitor tick、cleanup 与制品回收 worker handler。"""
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
        """延迟加载 monitor tick worker 处理（规避沙箱 dataclass 拦截）。"""
        from .event_handlers import monitor_tick_handler
        return monitor_tick_handler(self, payload)

    def _artifact_recovery_shim(self, payload):
        """延迟加载制品清理恢复 worker 处理。"""
        from .event_handlers import recover_artifact_cleanup
        return recover_artifact_cleanup(self, payload)

    def _cleanup_task_shim(self, payload):
        """延迟加载并执行终态资源清理 Worker。"""
        from .event_handlers import cleanup_task_handler
        return cleanup_task_handler(self, payload)

    def on_enable(self):
        """启用事件订阅；调度器通过 KIND/manifest 自动发现本 Runner。"""
        from src.plugin_sdk.schedule_demand import wake_schedule_demand
        wake_schedule_demand()
        Log.info(f"[{self.plugin_id}] 已启用（监听 training.scheduler.job.dispatched）")

    def on_disable(self):
        """停用 Runner；运行时发现会自动排除已卸载插件。"""
        Log.info(f"[{self.plugin_id}] 已禁用")

    # 事件订阅入口：manifest events 把它们绑到该方法名
    def on_scheduler_job_dispatched(self, event):
        """处理调度器任务派发事件，委托 event_handlers 执行派发编排。"""
        # 延迟导入：event_handlers 模块导入了 dataclass DTO，必须在
        # sandbox 解除 dataclass 拦截之后才能加载。
        from .event_handlers import handle_scheduler_job_dispatched
        handle_scheduler_job_dispatched(self, event)

    def on_scheduler_job_cancel_requested(self, event):
        """处理调度器任务取消请求事件，委托 event_handlers 执行取消。"""
        from .event_handlers import handle_scheduler_job_cancel_requested
        handle_scheduler_job_cancel_requested(self, event)

    # RunnerPort 7 个方法
    def capabilities(self) -> RunnerCapability:
        """声明 runner 能力集（当前不声明附加能力）。"""
        # 当前不声明任何附加能力；gang 调度与迁移能力尚未接入本运行器
        return RunnerCapability(kind=self.KIND, features=frozenset())

    def prepare(
        self,
        job: JobSpecForRunner,
        allocation: GpuAllocationForRunner,
    ) -> PrepHandle:
        """旧 RunnerPort prepare 入口；Docker 新任务必须走正式 V3 派发。

        Raises:
            DockerDispatchError: 总是拒绝直接调用。
        """
        from .services.lifecycle import DockerDispatchError
        raise DockerDispatchError("Docker 新任务必须通过正式 V3 派发")

    def launch(self, prep_handle: PrepHandle) -> ExecHandle:
        """旧 RunnerPort launch 入口；Docker 新任务必须走正式 V3 派发。

        Raises:
            DockerDispatchError: 总是拒绝直接调用。
        """
        from .services.lifecycle import DockerDispatchError
        raise DockerDispatchError("Docker 新任务必须通过正式 V3 派发")

    def signal(self, exec_handle: ExecHandle, signal: str) -> None:
        """向训练容器发送信号，委托 lifecycle.do_signal。

        Args:
            exec_handle: 执行句柄。
            signal: 信号名（TERM/KILL/PAUSE/RESUME）。
        """
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_signal

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_signal(exec_handle.handle_id, signal, deps)

    def probe(self, exec_handle: ExecHandle) -> ProbeResult:
        """探测执行状态并归一为 ProbeResult（终态保证 exit_code 非 None）。

        Args:
            exec_handle: 执行句柄。

        Returns:
            含状态、退出码、心跳与完成时间的探测结果。
        """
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
        """清理执行资源；无参调用走宿主生命周期清理，有参走任务清理。

        Args:
            exec_handle: 可选执行句柄；None 表示宿主生命周期清理。
            retain_artifacts: 是否保留制品。
        """
        # 无参数时走宿主生命周期清理；有参数时才是 RunnerPort 任务清理。
        if exec_handle is None:
            return super().cleanup()

        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_cleanup

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_cleanup(exec_handle.handle_id, bool(retain_artifacts), deps)


__all__ = ["TrainingRunnerDocker"]
