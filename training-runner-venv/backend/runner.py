"""TrainingRunnerVenv — 以延迟导入 services 的方式实现 RunnerPort。"""
from __future__ import annotations

from src.plugin_sdk import PluginService
from src.plugin_sdk.workload import (
    RUNNER_KIND_VENV,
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


class TrainingRunnerVenv(PluginService):
    """Venv 训练 Runner 插件：运行时满足 RunnerPort 契约。"""

    KIND = RUNNER_KIND_VENV

    plugin_id = "training-runner-venv"
    plugin_name = "Training Runner — Venv"
    version = "0.1.4"
    author = "Tenon"
    description = "Venv 训练任务启动器。"

    def on_load(self):
        """注册 monitor tick、cleanup 与制品恢复三个 worker handler。"""
        self.host_register_worker_handler(
            "training_runner_venv.monitor_tick", self._monitor_tick_shim,
        )
        self.host_register_worker_handler("training_runner_venv.cleanup", self._cleanup_task_shim, lane="plugin-cleanup")
        self.host_register_worker_handler(
            "training_runner_venv.recover_artifact_cleanup", self._artifact_recovery_shim,
        )
        Log.info(
            f"[{self.plugin_id}] venv runner 已加载（prepare/launch/signal/probe/cleanup + monitor tick）"
        )

    def _monitor_tick_shim(self, payload):
        """worker handler 转发：monitor tick（延迟导入避免加载期环依赖）。"""
        from .event_handlers import monitor_tick_handler
        return monitor_tick_handler(self, payload)

    def _artifact_recovery_shim(self, payload):
        """worker handler 转发：制品清理恢复。"""
        from .event_handlers import recover_artifact_cleanup
        return recover_artifact_cleanup(self, payload)

    def _cleanup_task_shim(self, payload):
        """worker handler 转发：任务清理（独立 cleanup lane）。"""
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

    def on_scheduler_job_dispatched(self, event):
        """处理调度器派发事件：转发到事件处理模块。"""
        from .event_handlers import handle_scheduler_job_dispatched
        handle_scheduler_job_dispatched(self, event)

    def on_scheduler_job_cancel_requested(self, event):
        """处理调度器取消请求事件：转发到事件处理模块。"""
        from .event_handlers import handle_scheduler_job_cancel_requested
        handle_scheduler_job_cancel_requested(self, event)

    def on_node_state_changed(self, payload: object):
        """处理节点插件状态回传。"""
        from .node_actions import handle_state_changed

        return handle_state_changed(self, payload)

    def on_node_output(self, payload: object):
        """处理节点插件输出回传。"""
        from .node_actions import handle_output

        return handle_output(self, payload)

    def capabilities(self) -> RunnerCapability:
        """声明 Runner 能力集（无附加特性）。"""
        return RunnerCapability(kind=self.KIND, features=frozenset())

    def prepare(
        self,
        job: JobSpecForRunner,
        allocation: GpuAllocationForRunner,
    ) -> PrepHandle:
        """构建 venv 任务的 prepare 状态并返回 PrepHandle。"""
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_prepare

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_prepare(job, allocation, deps)
        return PrepHandle(handle_id=result.handle_id, runner_kind=self.KIND)

    def launch(self, prep_handle: PrepHandle) -> ExecHandle:
        """从 PrepHandle 启动训练进程并返回 ExecHandle。"""
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_launch

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_launch(prep_handle.handle_id, deps)
        return ExecHandle(
            handle_id=result.handle_id,
            runner_kind=self.KIND,
            container_ids=(result.process_id,),
            started_at=result.started_at_ms,
        )

    def signal(self, exec_handle: ExecHandle, signal: str) -> None:
        """向训练进程发送 TERM/KILL/PAUSE/RESUME 信号。"""
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_signal

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_signal(exec_handle.handle_id, signal, deps)

    def probe(self, exec_handle: ExecHandle) -> ProbeResult:
        """探测训练进程状态并归一为 ProbeResult。"""
        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_probe

        deps = _build_lifecycle_deps(self, _current_actor_context())
        result = do_probe(exec_handle.handle_id, deps)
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
        """清理训练任务：无参数走宿主生命周期，有参数走 RunnerPort 任务清理。"""
        # 无参数时走宿主生命周期清理；有参数时才是 RunnerPort 任务清理。
        if exec_handle is None:
            return super().cleanup()

        from .event_handlers import _build_lifecycle_deps
        from .services.lifecycle import do_cleanup

        deps = _build_lifecycle_deps(self, _current_actor_context())
        do_cleanup(exec_handle.handle_id, bool(retain_artifacts), deps)


__all__ = ["TrainingRunnerVenv"]
