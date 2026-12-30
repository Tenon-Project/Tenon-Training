"""Best-effort, coalesced wake after durable scheduler-relevant state changes."""
from src.plugin_sdk import Log


def wake_execution_cycle(plugin=None):
    """Wake the existing dispatch lane; periodic ticks recover failed enqueues."""
    try:
        if plugin is None:
            from .. import _require_plugin
            plugin = _require_plugin()
        return plugin.host_enqueue_task(
            "plugin-execution", "training_core.execute_cycle", {},
            coalesce_key="scheduler-cycle",
        )
    except Exception as exc:
        Log.warning(f"[training-scheduler] immediate wake deferred to periodic tick: {type(exc).__name__}")
        return None
