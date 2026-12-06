from src.plugin_sdk import PluginService
from src.plugin_sdk import Log

try:
    from . import hooks as _hooks  # noqa: F401
except ImportError:
    if str(__package__ or "").startswith("plugins."):
        raise
    _hooks = None


def _tensorboard_scan_shim(payload):
    from .services.tensorboard_scan import tensorboard_scan_handler
    return tensorboard_scan_handler(payload)


def _approval_callback_shim(payload):
    from .services.approval_callback import approval_callback_handler
    return approval_callback_handler(payload)


class TrainingAgentOptimizer(PluginService):
    plugin_id = "training-agent-optimizer"
    plugin_name = "Training Agent Optimizer"
    version = "0.1.0"
    author = "Tenon"
    description = "Agent 训练任务监控、只读 HPO 建议与有界写入"

    def on_load(self):
        Log.info(f"[{self.plugin_id}] loaded")
        self._register_worker_handlers()

    def _register_worker_handlers(self):
        try:
            self.host_register_worker_handler(
                'training_agent_optimizer.tensorboard_scan',
                _tensorboard_scan_shim,
            )
            self.host_register_worker_handler(
                'training_agent_optimizer.approval_callback',
                _approval_callback_shim,
            )
        except PermissionError as exc:
            Log.warning(f"[{self.plugin_id}] worker handler registration denied: {exc}")
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler registration failed: {exc}")

    def on_enable(self):
        """启用后向宿主 Agent 注册工具模块，并挂审批回调周期任务。

        工具模块走 `ctx.agent_tools`（声明式系统服务 `agent_tools`），
        不再调用已删除的 agent-core 插件。
        """
        from .operations import build_module_spec

        try:
            self.ctx.agent_tools.register(build_module_spec())
            Log.info(f"[{self.plugin_id}] registered Agent tool module")
        except Exception as exc:
            # Agent 集成失败不应阻断插件自身能力。
            Log.warning(f"[{self.plugin_id}] Agent tool module registration failed: {exc}")

        try:
            self.host_register_scheduler_job(
                job_id="training-agent-optimizer-approval-callback",
                schedule={"interval_seconds": 30},
                task_type="training_agent_optimizer.approval_callback",
                payload={},
                single_instance=True,
            )
            Log.info(f"[{self.plugin_id}] registered approval callback scheduler job")
        except PermissionError as exc:
            Log.warning(f"[{self.plugin_id}] scheduler job registration denied: {exc}")
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] scheduler job registration failed: {exc}")

    def on_disable(self):
        """禁用后注销 Agent 工具模块与审批回调周期任务。"""
        try:
            self.ctx.agent_tools.unregister(self.plugin_id)
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] Agent tool module unregister failed: {exc}")

        try:
            self.host_unregister_scheduler_job(
                "training-agent-optimizer-approval-callback",
            )
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] scheduler job unregister failed: {exc}")


plugin = TrainingAgentOptimizer()
