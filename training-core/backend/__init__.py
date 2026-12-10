"""Training Core plugin.

Owns projects/experiments/jobs/datasets/envpresets/archives plus two-tier
resource pool accounting. Cross-plugin contracts (training.* plugin_apis,
scheduler.*/runner.*/approval.decision plugin_hooks) and HTTP routes are
declared via Python Hook decorators in hooks.py and auto-collected by
HookRegistry.collect() (with YAML as fallback).

This class only handles:
  * Worker handlers (outbox publisher, reconciler, archive scanner)
  * Submit-time publisher wiring (realtime + scheduler notification)
"""

from collections.abc import Iterable

from src.plugin_sdk import PluginService
from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginError

# 导入 Hook 与 Guard 执行器声明模块，确保装饰器在模块加载时执行
# HookRegistry.collect() 会扫描子模块发现所有声明
from . import hooks  # noqa: F401
from . import scheduler  # noqa: F401
from .agent_optimizer import hooks as _agent_optimizer_hooks  # noqa: F401

if str(__package__ or "").startswith("plugins."):
    # Guard 装饰器依赖插件加载器注入的插件身份；测试把 backend 作为顶层包
    # 直接导入时不注册，避免把测试模块误判为独立的 Guard 归属。
    from . import guard_handlers  # noqa: F401
    from .agent_optimizer import guard_handlers as _agent_optimizer_guard_handlers  # noqa: F401


# 全局插件实例引用 — service 层通过此引用调用 ctx.object_storage / ctx.temp_storage 等需要插件凭证的 SDK API。
# on_load 时设置；通过 _get_plugin() 暴露给 service 模块（不直接 import 内部 registry）。
_plugin_instance: 'TrainingCore | None' = None


def _get_plugin():
    """供 service 层调用 host_* API：避免直接触碰宿主插件注册表。"""
    return _plugin_instance


def _cancellable_import_handler(plugin, run_import_job):
    """把「用户取消」与「任务失败」分开返回给 Worker。

    Worker 对任何异常都记 ERROR、计入断路器并投递死信队列。取消是用户的
    明确意图，不是故障——如果照常抛错，一次主动取消就会让断路器记一次失败，
    连续取消几次还会把导入能力熔断。

    Args:
        plugin: 插件实例。
        run_import_job: 实际的导入执行函数。

    Returns:
        Worker handler。
    """
    from .exceptions import ImportCancelled

    def _handler(payload: object) -> dict[str, object]:
        try:
            return run_import_job(plugin, payload)
        except ImportCancelled:
            return {'state': 'cancelled', 'reason': 'user_cancelled'}

    return _handler


def _require_plugin():
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core plugin instance is not available')
    return plugin


def publish_domain_event(event_name: str, data=None):
    """通过插件边界发布本领域拥有的事件。"""
    return _require_plugin().publish_event(str(event_name), data or {})


def get_user_summary(user_id: int) -> dict:
    """Resolve a host user snapshot via the public plugin user port."""
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return {}
    return get_user_summaries((normalized_user_id,)).get(normalized_user_id, {})


def get_user_summaries(user_ids: Iterable[int]) -> dict[int, dict]:
    """通过公开 users port 批量解析用户摘要，避免列表序列化逐行跨域调用。"""
    try:
        normalized_ids = tuple(dict.fromkeys(int(user_id) for user_id in user_ids))
    except (TypeError, ValueError):
        return {}
    if not normalized_ids or any(user_id <= 0 for user_id in normalized_ids):
        return {}
    plugin = _get_plugin()
    if plugin is None:
        return {}
    try:
        summaries = plugin.host_get_user_summaries(normalized_ids)
    except PluginError as exc:
        Log.warning(
            f"[training-core] 批量用户摘要解析失败 count={len(normalized_ids)}: {exc}"
        )
        return {}
    if not isinstance(summaries, dict):
        return {}
    result: dict[int, dict] = {}
    for user_id in normalized_ids:
        summary = summaries.get(user_id)
        if isinstance(summary, dict):
            result[user_id] = dict(summary)
    return result


def get_manifest_storage_retention_days(default=None):
    """Return storage.retention_days from this plugin's effective manifest."""
    plugin = _get_plugin()
    if plugin is None:
        return default
    try:
        manifest = plugin._manifest
    except AttributeError:
        manifest = None
    if not manifest:
        try:
            manifest = plugin.sdk_manifest
        except AttributeError:
            manifest = None
    manifest = manifest or {}
    if isinstance(manifest, str):
        import json
        try:
            manifest = json.loads(manifest)
        except (json.JSONDecodeError, TypeError):
            manifest = {}
    storage = manifest.get('storage') if isinstance(manifest, dict) else None
    if isinstance(storage, dict):
        try:
            return int(storage.get('retention_days', default))
        except (TypeError, ValueError):
            return default
    return default


def iter_loaded_plugins():
    """Return loaded plugin instances from the current plugin registry context."""
    plugin = _get_plugin()
    context = plugin.context
    registry = context.registry
    plugins = registry.plugins
    if isinstance(plugins, dict):
        return list(plugins.items())
    return []


def has_runner_for_kind(kind: str) -> bool:
    """Check loaded runner plugins through manifest/capability metadata."""
    kind = str(kind or '').strip()
    if not kind:
        return False
    for _plugin_id, plugin in iter_loaded_plugins():
        plugin_kind = plugin.KIND
        if plugin_kind == kind:
            return True
        try:
            cap = plugin.capabilities()
            if cap.kind == kind:
                return True
        except Exception:
            pass
        manifest = plugin._manifest or {}
        if isinstance(manifest, str):
            import json
            try:
                manifest = json.loads(manifest)
            except (json.JSONDecodeError, TypeError):
                manifest = {}
        if isinstance(manifest, dict) and kind in (manifest.get('provides_runner_kinds') or []):
            return True
    return False


def on_runner_artifact_ready(event):
    from .services.artifacts import on_runner_artifact_ready as _handle
    return _handle(event)


class TrainingCore(PluginService):
    plugin_id = 'training-core'
    plugin_name = 'Training Core'
    version = '0.1.0'
    author = 'Tenon'
    description = '训练任务核心：项目、实验、任务、数据集、环境管理'

    def __init__(self, plugin_id: str = ''):
        super().__init__(plugin_id)

    def on_load(self):
        global _plugin_instance
        _plugin_instance = self
        Log.info(f"[{self.plugin_id}] 加载：注册 worker handler + outbox publisher + 归档订阅")
        self._register_worker_handlers()
        self._wire_submit_publisher()
        self._subscribe_settled_for_archive()
        self._subscribe_training_notifications()

    def on_enable(self):
        """启用后向宿主 Agent 注册训练工具模块（原 optimizer 插件工具）。"""
        Log.info(f"[{self.plugin_id}] 已启用")
        try:
            from .agent_optimizer.operations import build_module_spec

            self.ctx.agent_tools.register(build_module_spec())
            Log.info(f"[{self.plugin_id}] registered Agent tool module")
        except Exception as exc:
            # Agent 集成失败不应阻断插件自身能力。
            Log.warning(f"[{self.plugin_id}] Agent tool module registration failed: {exc}")

    def on_disable(self):
        Log.info(f"[{self.plugin_id}] 已禁用")
        self._clear_publishers()
        try:
            from .agent_optimizer.definitions import MODULE_ID

            self.ctx.agent_tools.unregister(MODULE_ID)
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] Agent tool module unregister failed: {exc}")

    def on_unload(self):
        global _plugin_instance
        Log.info(f"[{self.plugin_id}] 已卸载")
        self._clear_publishers()
        _plugin_instance = None

    def _register_worker_handlers(self):
        try:
            from .services.archive import archive_pending_handler
            from .services.archival import archive_job_handler, ARCHIVE_TASK_TYPE
            from .services.tensorboard_scan import tensorboard_scan_handler
            from .services.tensorboard_ingest_v3 import TENSORBOARD_EVENT_PARSE_TASK_TYPE
            from .services.workers_live_v3 import (
                tensorboard_event_parse_handler_v3,
                tensorboard_session_prepare_handler_v3,
                tensorboard_session_sweep_handler_v3,
                code_snapshot_materialize_handler_v3,
                publish_outbox_events_handler_v3,
                reconcile_job_states_handler_v3,
            )
            from .services.tensorboard_prepare_v3 import TENSORBOARD_SESSION_PREPARE_TASK_TYPE
            from .services.unified_timeline import (
                materialize_unified_timeline_handler,
            )
            from .services.wheelhouse import build_wheelhouse_handler, WHEELHOUSE_TASK_TYPE
            from .services.dataset import (
                DATASET_INDEX_TASK_TYPE,
                RESERVED_DATASET_RECLAIM_TASK_TYPE,
                dataset_index_handler,
                reserved_dataset_reclaim_handler,
            )
            from .services.dataset_upload_operations import TASK_TYPE as DATASET_UPLOAD_TASK_TYPE, RECOVERY_TASK_TYPE as DATASET_UPLOAD_RECOVERY_TASK_TYPE, worker as dataset_upload_worker, recover as dataset_upload_recovery
            from .services.external_tree_import import (
                DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE,
                dataset_external_import_gc_handler,
            )
            from .services.code_snapshot_worker_v3 import (
                CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE,
            )
            from .services.code_delivery import (
                CODE_UPLOAD_CLEANUP_TASK_TYPE,
                cleanup_stale_code_uploads,
            )
            from .services.code_snapshot_recovery import CODE_SNAPSHOT_RECOVERY_TASK_TYPE, reconcile_code_snapshots
            from .services.tracking_metric_worker import (
                TRACKING_METRIC_WRITE_TASK_TYPE,
                write_tracking_metrics,
            )
            from .services.resource_samples_worker import (
                RESOURCE_SAMPLE_TASK_TYPE,
                write_resource_samples,
            )
            from .services.artifacts import ARTIFACT_CLEANUP_TASK_TYPE, cleanup_artifacts_handler
            from .services.outbox_dead_letter_scanner import scan_outbox_dead_letters_handler
            from .services.auto_retry import AUTO_RETRY_TASK_TYPE, scan_auto_retries_handler
            from .services.timeline import (
                MATERIALIZE_OBSERVABILITY_TASK_TYPE,
                materialize_job_observability_handler,
            )
            from .services.project import auto_reset_expired_user_pools
            from .services.notifications import (
                BUDGET_ALERT_SCAN_TASK_TYPE,
                JOB_STALL_ALERT_SCAN_TASK_TYPE,
                RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE,
                WEBHOOK_TASK_TYPE,
                deliver_webhook_handler,
                scan_job_stall_alerts_handler,
                scan_budget_alerts_handler,
                scan_retry_exhaustion_alerts_handler,
            )

            try:
                self.host_register_worker_handler(
                    'training_core.publish_outbox_events',
                    lambda payload: publish_outbox_events_handler_v3(self, payload),
                )
                from .services.job_naming import generate_job_name_handler

                self.host_register_worker_handler(
                    'training_core.generate_job_name',
                    generate_job_name_handler,
                )
                from .services.managed_repositories import (
                    BACKFILL_TASK_TYPE as MANAGED_REPOSITORY_BACKFILL,
                    RECONCILE_TASK_TYPE as MANAGED_REPOSITORY_RECONCILE,
                    TASK_TYPE as MANAGED_REPOSITORY_TASK,
                    backfill as managed_repository_backfill,
                    reconcile as managed_repository_reconcile,
                    worker as managed_repository_worker,
                )
                self.host_register_worker_handler(MANAGED_REPOSITORY_TASK, lambda payload: managed_repository_worker(self, payload))
                self.host_register_worker_handler(MANAGED_REPOSITORY_RECONCILE, lambda payload: managed_repository_reconcile(self, payload))
                self.host_register_worker_handler(MANAGED_REPOSITORY_BACKFILL, lambda payload: managed_repository_backfill(self, payload))
                from .services.managed_snapshot_sources import TASK_TYPE as MANAGED_SNAPSHOT_CLEANUP, reconcile as managed_snapshot_cleanup
                self.host_register_worker_handler(MANAGED_SNAPSHOT_CLEANUP, lambda payload: managed_snapshot_cleanup(self, payload))
                from .services.code_commits import (
                    SYNC_TASK_TYPE as CODE_COMMIT_SYNC_TASK_TYPE,
                    sync_repository_task as code_commit_sync,
                )
                self.host_register_worker_handler(CODE_COMMIT_SYNC_TASK_TYPE, code_commit_sync)
                from .services.dataset_import import (
                    IMPORT_TASK_TYPE as DATASET_IMPORT_TASK_TYPE,
                    run_import_job as dataset_run_import_job,
                )
                # 外部数据集导入要下载数十秒到数分钟，必须由 Worker 承担，
                # 否则 HTTP 调用会撞插件超时并留下 running 的孤儿作业。
                self.host_register_worker_handler(
                    DATASET_IMPORT_TASK_TYPE,
                    _cancellable_import_handler(self, dataset_run_import_job),
                    timeout_seconds=3600,
                )
                self.host_register_worker_handler(
                    'training_core.reconcile_job_states',
                    lambda payload: reconcile_job_states_handler_v3(self, payload),
                )
                self.host_register_worker_handler('training_core.archive_pending', archive_pending_handler)
                self.host_register_worker_handler(ARCHIVE_TASK_TYPE, archive_job_handler)
                self.host_register_worker_handler('training_core.tensorboard_scan', tensorboard_scan_handler)
                self.host_register_worker_handler(
                    TENSORBOARD_EVENT_PARSE_TASK_TYPE,
                    lambda payload: tensorboard_event_parse_handler_v3(self, payload),
                )
                self.host_register_worker_handler(
                    'training_core.tensorboard_session_sweep',
                    lambda payload: tensorboard_session_sweep_handler_v3(self, payload),
                )
                self.host_register_worker_handler(
                    TENSORBOARD_SESSION_PREPARE_TASK_TYPE,
                    lambda payload: tensorboard_session_prepare_handler_v3(self, payload),
                )
                from .services.pipeline import pipeline_reconcile_handler
                self.host_register_worker_handler(
                    'training_core.pipeline_reconcile',
                    pipeline_reconcile_handler,
                )
                self.host_register_worker_handler(
                    'training_core.materialize_unified_timeline',
                    materialize_unified_timeline_handler,
                )
                self.host_register_worker_handler(
                    WHEELHOUSE_TASK_TYPE,
                    build_wheelhouse_handler,
                    timeout_seconds=3600,
                )
                self.host_register_worker_handler(DATASET_INDEX_TASK_TYPE, dataset_index_handler)
                self.host_register_worker_handler(
                    RESERVED_DATASET_RECLAIM_TASK_TYPE,
                    reserved_dataset_reclaim_handler,
                )
                self.host_register_worker_handler(DATASET_UPLOAD_TASK_TYPE, dataset_upload_worker)
                self.host_register_worker_handler(DATASET_UPLOAD_RECOVERY_TASK_TYPE, dataset_upload_recovery)
                self.host_register_worker_handler(
                    DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE,
                    dataset_external_import_gc_handler,
                )
                self.host_register_worker_handler(
                    CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE,
                    lambda payload: code_snapshot_materialize_handler_v3(self, payload),
                )
                self.host_register_worker_handler(
                    CODE_UPLOAD_CLEANUP_TASK_TYPE,
                    cleanup_stale_code_uploads,
                )
                self.host_register_worker_handler(CODE_SNAPSHOT_RECOVERY_TASK_TYPE, reconcile_code_snapshots)
                self.host_register_worker_handler(
                    TRACKING_METRIC_WRITE_TASK_TYPE,
                    write_tracking_metrics,
                )
                self.host_register_worker_handler(
                    RESOURCE_SAMPLE_TASK_TYPE,
                    write_resource_samples,
                )
                self.host_register_worker_handler(ARTIFACT_CLEANUP_TASK_TYPE, cleanup_artifacts_handler)
                self.host_register_worker_handler(AUTO_RETRY_TASK_TYPE, scan_auto_retries_handler)
                self.host_register_worker_handler(
                    MATERIALIZE_OBSERVABILITY_TASK_TYPE,
                    materialize_job_observability_handler,
                )
                self.host_register_worker_handler(WEBHOOK_TASK_TYPE, deliver_webhook_handler)
                self.host_register_worker_handler(BUDGET_ALERT_SCAN_TASK_TYPE, scan_budget_alerts_handler)
                self.host_register_worker_handler(JOB_STALL_ALERT_SCAN_TASK_TYPE, scan_job_stall_alerts_handler)
                self.host_register_worker_handler(
                    RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE,
                    scan_retry_exhaustion_alerts_handler,
                )
                self.host_register_worker_handler(
                    'training_core.scan_outbox_dead_letters',
                    scan_outbox_dead_letters_handler,
                )
                from .services.hpo import hpo_controller_tick_handler
                self.host_register_worker_handler(
                    'training_core.hpo_controller_tick',
                    hpo_controller_tick_handler,
                )
                # 数据治理与 Lineage 的 worker handler
                from .services.dataset_governance import (
                    DATASET_PROFILE_BUILD_TASK_TYPE,
                    dataset_profile_build_handler,
                    DATASET_SCHEMA_INFER_TASK_TYPE,
                    dataset_schema_infer_handler,
                    DATASET_QUALITY_CHECK_TASK_TYPE,
                    dataset_quality_check_handler,
                    LINEAGE_MATERIALIZE_TASK_TYPE,
                    materialize_lineage_handler,
                )
                self.host_register_worker_handler(
                    DATASET_PROFILE_BUILD_TASK_TYPE,
                    dataset_profile_build_handler,
                )
                self.host_register_worker_handler(
                    DATASET_SCHEMA_INFER_TASK_TYPE,
                    dataset_schema_infer_handler,
                )
                self.host_register_worker_handler(
                    DATASET_QUALITY_CHECK_TASK_TYPE,
                    dataset_quality_check_handler,
                )
                self.host_register_worker_handler(
                    LINEAGE_MATERIALIZE_TASK_TYPE,
                    materialize_lineage_handler,
                )
                self.host_register_worker_handler(
                    'training_core.auto_reset_user_pools',
                    auto_reset_expired_user_pools,
                )
                # 调度器并入 core（2026-12）：原 training-scheduler 的 7 个周期
                # 任务 handler 改由 core 实例注册。任务类型必须落在宿主允许的
                # 插件命名空间（training-core./training_core.）内，旧的
                # training_scheduler.* 前缀会被命名空间守卫拒绝。
                from .scheduler import (
                    _allocation_leak_shim,
                    _apply_runner_running_shim,
                    _low_gpu_utilization_shim,
                    _queue_orphan_shim,
                    _queue_wait_alerts_shim,
                    _refresh_inventory_shim,
                    _tick_shim,
                )
                self.host_register_worker_handler('training_core.scheduler_tick', _tick_shim)
                self.host_register_worker_handler(
                    'training_core.scheduler_refresh_inventory',
                    _refresh_inventory_shim,
                )
                self.host_register_worker_handler(
                    'training_core.scheduler_scan_queue_wait_alerts',
                    _queue_wait_alerts_shim,
                )
                self.host_register_worker_handler(
                    'training_core.scheduler_scan_low_gpu_utilization',
                    _low_gpu_utilization_shim,
                )
                self.host_register_worker_handler(
                    'training_core.scheduler_scan_allocation_leaks',
                    _allocation_leak_shim,
                )
                self.host_register_worker_handler(
                    'training_core.scheduler_scan_orphan_queue_entries',
                    _queue_orphan_shim,
                )
                self.host_register_worker_handler(
                    'training_core.scheduler_apply_runner_running',
                    _apply_runner_running_shim,
                )
                # Agent 优化器并入 core（2026-12）：TensorBoard 事件扫描周期任务
                from .agent_optimizer.services.tensorboard_scan import tensorboard_scan_handler

                self.host_register_worker_handler(
                    'training_core.agent_optimizer_tensorboard_scan',
                    tensorboard_scan_handler,
                )
            except PermissionError as exc:
                Log.warning(f"[{self.plugin_id}] worker handler 注册被拒：{exc}")
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler 注册失败: {exc}")

    def _subscribe_settled_for_archive(self):
        try:
            from .services.archival import on_job_settled
            try:
                self.subscribe_event('training.job.settled', on_job_settled)
            except PermissionError as exc:
                Log.warning(f"[{self.plugin_id}] training.job.settled 订阅被拒：{exc}")
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] training.job.settled 订阅安装失败: {exc}")

    def _subscribe_training_notifications(self):
        try:
            from .services.notifications import on_training_event
            for event_name in (
                'training.job.submitted',
                'training.job.state_changed',
                'training.job.cancelled',
                'training.job.settled',
                'training.job.diagnosis.updated',
                'training.job.auto_retry_exhausted',
                'training.scheduler.queue.wait_overdue',
                'training.scheduler.gang.scheduling_failed',
                'training.scheduler.gpu.low_utilization',
                'training.scheduler.gpu.low_utilization_recovered',
                'training.scheduler.gpu_device.state_changed',
            ):
                try:
                    self.subscribe_event(
                        event_name,
                        lambda event_data, _event_name=event_name: on_training_event(_event_name, event_data),
                    )
                except PermissionError as exc:
                    Log.warning(f"[{self.plugin_id}] {event_name} 通知订阅被拒：{exc}")
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] 训练通知订阅安装失败: {exc}")

    def _wire_submit_publisher(self):
        try:
            from .services.submission import (
                register_submit_publisher,
                register_urgent_outbox_dispatcher,
            )

            def _publish(payload):
                try:
                    self._publish_internal_event('training.job.submitted', payload)
                except Exception as exc:
                    Log.warning(f"[{self.plugin_id}] submit publisher 内部事件发布失败: {exc}")

            register_submit_publisher(_publish)

            def _enqueue_outbox(event_id):
                self.host_enqueue_task(
                    'plugin-scheduler',
                    'training_core.publish_outbox_events',
                    {'event_id': str(event_id)},
                    idempotency_key=f'training-core:outbox:{event_id}',
                )

            register_urgent_outbox_dispatcher(_enqueue_outbox)
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] submit publisher 安装失败: {exc}")

    def _clear_publishers(self):
        try:
            from .services.submission import (
                clear_submit_publishers,
                clear_urgent_outbox_dispatchers,
            )
            clear_submit_publishers()
            clear_urgent_outbox_dispatchers()
        except Exception as exc:
            Log.warning(f"[{self.plugin_id}] submit publisher 清理失败: {exc}")

    def on_runner_artifact_ready(self, event):
        return on_runner_artifact_ready(event)


plugin = TrainingCore()
