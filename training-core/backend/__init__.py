"""Training Core 插件。

拥有项目/实验/任务/数据集/环境预设/归档与两级资源池核算。跨插件契约
（training.* plugin_apis、scheduler.*/runner.*/approval.decision plugin_hooks）
与 HTTP 路由通过 hooks.py 中的 Python Hook 装饰器声明，由
HookRegistry.collect() 自动收集（YAML 作为回退）。

本类只负责：
  * Worker handler（outbox 发布、对账、归档扫描）
  * 提交时 publisher 接线（实时 + 调度器通知）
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
        """Worker handler：把用户取消转为 cancelled 结果而非异常。"""
        try:
            return run_import_job(plugin, payload)
        except ImportCancelled:
            return {'state': 'cancelled', 'reason': 'user_cancelled'}

    return _handler


def _require_plugin():
    """返回全局插件实例；未加载时抛 RuntimeError。"""
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core plugin instance is not available')
    return plugin


def publish_domain_event(event_name: str, data=None):
    """通过插件边界发布本领域拥有的事件。"""
    return _require_plugin().publish_event(str(event_name), data or {})


def get_user_summary(user_id: int) -> dict:
    """通过公开插件用户端口解析单个宿主用户快照。"""
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return {}
    return get_user_summaries((normalized_user_id,)).get(normalized_user_id, {})


def get_user_summaries(user_ids: Iterable[int], *, presentation_only: bool = True) -> dict[int, dict]:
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
        summaries = plugin.host_get_user_summaries(normalized_ids, presentation_only=presentation_only)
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
    missing = tuple(user_id for user_id in normalized_ids if not result.get(user_id))
    try:
        for start in range(0, len(missing), 500):
            response = plugin.ctx.users.get_display_names(user_ids=missing[start:start + 500])
            for row in response.users:
                result[row.user_id] = {'display_name': row.display_name}
    except (AttributeError, PluginError):
        pass
    return result


def get_manifest_storage_retention_days(default=None):
    """从本插件生效清单读取 storage.retention_days。"""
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
    """从当前插件注册表上下文返回已加载的插件实例。"""
    plugin = _get_plugin()
    context = plugin.context
    registry = context.registry
    plugins = registry.plugins
    if isinstance(plugins, dict):
        return list(plugins.items())
    return []


def has_runner_for_kind(kind: str) -> bool:
    """通过 manifest/能力元数据检查是否加载了对应类型的 runner 插件。"""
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
    """模块级转发：Runner 产出物就绪事件。"""
    from .services.artifacts import on_runner_artifact_ready as _handle
    return _handle(event)


class TrainingCore(PluginService):
    """Training Core 插件服务：worker handler 注册与提交 publisher 接线。"""

    plugin_id = 'training-core'
    plugin_name = 'Training Core'
    version = '0.3.2'
    author = 'Tenon'
    description = '训练项目、实验、任务、数据集、环境、调度与 Agent 工具'

    def __init__(self, plugin_id: str = ''):
        """初始化插件服务并透传插件 ID。"""
        super().__init__(plugin_id)

    def resolve_handler(self, handler_name: str):
        """解析 worker handler：Agent 工具模块特判，其余走父类。"""
        if handler_name == "build_agent_tool_module":
            from .agent_optimizer.operations import build_module_spec

            return build_module_spec
        return super().resolve_handler(handler_name)

    def on_load(self):
        """加载：记录全局实例、注册 worker handler 并接线提交 publisher。"""
        global _plugin_instance
        _plugin_instance = self
        Log.info(f"[{self.plugin_id}] 加载：注册 worker handler + outbox publisher")
        self._register_worker_handlers()
        self._wire_submit_publisher()

    def on_enable(self):
        """启用：仅记录日志。"""
        Log.info(f"[{self.plugin_id}] 已启用")

    def on_disable(self):
        """禁用：清理提交 publisher。"""
        Log.info(f"[{self.plugin_id}] 已禁用")
        self._clear_publishers()

    def on_unload(self):
        """卸载：清理 publisher 并释放全局实例引用。"""
        global _plugin_instance
        Log.info(f"[{self.plugin_id}] 已卸载")
        self._clear_publishers()
        _plugin_instance = None

    def _register_worker_handlers(self):
        """注册全部 worker handler。

        单个 handler 注册失败只记录失败清单并继续，避免一个失败点
        （如第三方依赖 import 期副作用被沙箱拒绝）连带丢失后续全部
        handler 且无告警。
        """
        failed: list = []

        def _reg(task_type: str, handler, timeout_seconds: int | None = None, *, lane: str = "") -> None:
            """注册单个 worker handler；失败只记入清单不中断。"""
            try:
                if timeout_seconds is None:
                    self.host_register_worker_handler(task_type, handler)
                else:
                    self.host_register_worker_handler(task_type, handler, timeout_seconds=timeout_seconds, **({"lane": lane} if lane else {}))
            except Exception as exc:
                failed.append(task_type)
                Log.error(f"[{self.plugin_id}] worker handler 注册失败 {task_type}: {type(exc).__name__}: {exc}")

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
            from .services.reliable_metric_worker import RELIABLE_METRIC_TASK_TYPE, reconcile_reliable_metrics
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
                def publish_training_outbox_worker(payload):
                    return publish_outbox_events_handler_v3(self, payload)
                _reg('training_core.publish_outbox_events',publish_training_outbox_worker)
                from .services.workers_live_v3 import cleanup_reliable_output_batches_handler_v3
                def cleanup_training_output_batches_worker(payload):
                    return cleanup_reliable_output_batches_handler_v3(self,payload)
                _reg("training_core.cleanup_reliable_output_batches",cleanup_training_output_batches_worker)

                from .scheduler.services.cancellation_reconcile import (
                    SCAN_TASK as CANCEL_SCAN_TASK, RETRY_TASK as CANCEL_RETRY_TASK,
                    scan_pending_cancellations, retry_pending_cancellation,
                )
                _reg(CANCEL_SCAN_TASK, lambda payload: scan_pending_cancellations(self, payload))
                _reg(CANCEL_RETRY_TASK, lambda payload: retry_pending_cancellation(self, payload),
                     timeout_seconds=900)

                from .services.job_naming import apply_job_name_handler, generate_job_name_handler

                _reg('training_core.apply_job_name', apply_job_name_handler)

                _reg(
                    'training_core.generate_job_name',
                    generate_job_name_handler,
                )
                from .services.project_deletion_saga import reconcile as project_deletion_reconcile
                _reg('training_core.project_deletion_reconcile', lambda payload: project_deletion_reconcile(self, payload))
                from .services.managed_repositories import (
                    BACKFILL_TASK_TYPE as MANAGED_REPOSITORY_BACKFILL,
                    RECONCILE_TASK_TYPE as MANAGED_REPOSITORY_RECONCILE,
                    TASK_TYPE as MANAGED_REPOSITORY_TASK,
                    backfill as managed_repository_backfill,
                    reconcile as managed_repository_reconcile,
                    worker as managed_repository_worker,
                )
                _reg(MANAGED_REPOSITORY_TASK, lambda payload: managed_repository_worker(self, payload))
                _reg(MANAGED_REPOSITORY_RECONCILE, lambda payload: managed_repository_reconcile(self, payload))
                _reg(MANAGED_REPOSITORY_BACKFILL, lambda payload: managed_repository_backfill(self, payload))
                from .repositories.storage_accounting import StorageAccountingRepository
                _reg('training_core.workspace_storage_metering',
                     lambda payload: StorageAccountingRepository(self.ctx.data).migrate_workspace_allocations(payload))
                from .services.managed_native_repository import MEMBER_TASK, PROJECT_TASK, member_worker, project_worker
                _reg(MEMBER_TASK, lambda payload: member_worker(self, payload))
                _reg(PROJECT_TASK, lambda payload: project_worker(self, payload))
                from .services.managed_snapshot_sources import TASK_TYPE as MANAGED_SNAPSHOT_CLEANUP, reconcile as managed_snapshot_cleanup
                _reg(MANAGED_SNAPSHOT_CLEANUP, lambda payload: managed_snapshot_cleanup(self, payload))
                from .services.code_commits import (
                    SYNC_TASK_TYPE as CODE_COMMIT_SYNC_TASK_TYPE,
                    sync_repository_task as code_commit_sync,
                )
                _reg(CODE_COMMIT_SYNC_TASK_TYPE, code_commit_sync)
                from .services.dataset_import import (
                    IMPORT_TASK_TYPE as DATASET_IMPORT_TASK_TYPE,
                    run_import_job as dataset_run_import_job,
                )
                # 外部数据集导入要下载数十秒到数分钟，必须由 Worker 承担，
                # 否则 HTTP 调用会撞插件超时并留下 running 的孤儿作业。
                _reg(
                    DATASET_IMPORT_TASK_TYPE,
                    _cancellable_import_handler(self, dataset_run_import_job),
                    timeout_seconds=3600,
                )
                _reg(
                    'training_core.reconcile_job_states',
                    lambda payload: reconcile_job_states_handler_v3(self, payload),
                )
                _reg('training_core.archive_pending', archive_pending_handler)
                _reg(ARCHIVE_TASK_TYPE, archive_job_handler)
                _reg('training_core.tensorboard_scan', tensorboard_scan_handler)
                _reg(
                    TENSORBOARD_EVENT_PARSE_TASK_TYPE,
                    lambda payload: tensorboard_event_parse_handler_v3(self, payload),
                )
                _reg(
                    'training_core.tensorboard_session_sweep',
                    lambda payload: tensorboard_session_sweep_handler_v3(self, payload),
                )
                _reg(
                    TENSORBOARD_SESSION_PREPARE_TASK_TYPE,
                    lambda payload: tensorboard_session_prepare_handler_v3(self, payload),
                )
                from .services.pipeline import pipeline_reconcile_handler
                _reg(
                    'training_core.pipeline_reconcile',
                    pipeline_reconcile_handler,
                )
                _reg(
                    'training_core.materialize_unified_timeline',
                    materialize_unified_timeline_handler,
                )
                _reg(
                    WHEELHOUSE_TASK_TYPE,
                    build_wheelhouse_handler,
                    timeout_seconds=3600,
                )
                _reg(DATASET_INDEX_TASK_TYPE, dataset_index_handler)
                from .services.dataset_runner_archive import (
                    TASK_TYPE as DATASET_ARCHIVE_TASK, QUEUE as DATASET_ARCHIVE_QUEUE,
                    GC_TASK_TYPE as DATASET_ARCHIVE_GC_TASK, GC_QUEUE as DATASET_ARCHIVE_GC_QUEUE,
                    worker as dataset_archive_worker, sweep_gc as dataset_archive_gc,
                    enqueue_gc as dataset_archive_enqueue_gc,
                )
                _reg(DATASET_ARCHIVE_TASK, dataset_archive_worker, timeout_seconds=3600, lane=DATASET_ARCHIVE_QUEUE)
                _reg(DATASET_ARCHIVE_GC_TASK, dataset_archive_gc, timeout_seconds=300, lane=DATASET_ARCHIVE_GC_QUEUE)
                _reg("training_core.dataset_runner_archive_gc_enqueue", dataset_archive_enqueue_gc)
                _reg(
                    RESERVED_DATASET_RECLAIM_TASK_TYPE,
                    reserved_dataset_reclaim_handler,
                )
                _reg(DATASET_UPLOAD_TASK_TYPE, dataset_upload_worker)
                _reg(DATASET_UPLOAD_RECOVERY_TASK_TYPE, dataset_upload_recovery)
                _reg(
                    DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE,
                    dataset_external_import_gc_handler,
                )
                _reg(
                    CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE,
                    lambda payload: code_snapshot_materialize_handler_v3(self, payload),
                )
                _reg(
                    CODE_UPLOAD_CLEANUP_TASK_TYPE,
                    cleanup_stale_code_uploads,
                )
                _reg(CODE_SNAPSHOT_RECOVERY_TASK_TYPE, reconcile_code_snapshots)
                _reg(RELIABLE_METRIC_TASK_TYPE, reconcile_reliable_metrics, timeout_seconds=60)
                _reg(
                    TRACKING_METRIC_WRITE_TASK_TYPE,
                    write_tracking_metrics,
                )
                _reg(
                    RESOURCE_SAMPLE_TASK_TYPE,
                    write_resource_samples,
                )
                _reg(ARTIFACT_CLEANUP_TASK_TYPE, cleanup_artifacts_handler)
                _reg(AUTO_RETRY_TASK_TYPE, scan_auto_retries_handler)
                _reg(
                    MATERIALIZE_OBSERVABILITY_TASK_TYPE,
                    materialize_job_observability_handler,
                )
                _reg(WEBHOOK_TASK_TYPE, deliver_webhook_handler)
                _reg(BUDGET_ALERT_SCAN_TASK_TYPE, scan_budget_alerts_handler)
                _reg(JOB_STALL_ALERT_SCAN_TASK_TYPE, scan_job_stall_alerts_handler)
                _reg(
                    RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE,
                    scan_retry_exhaustion_alerts_handler,
                )
                _reg(
                    'training_core.scan_outbox_dead_letters',
                    scan_outbox_dead_letters_handler,
                )
            except Exception as exc:
                Log.error(f"[{self.plugin_id}] worker handler 注册失败（主块）: {exc}")
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler 注册失败（主块 import）: {exc}")

        # hpo / 治理 / 调度器分组独立注册：主块 import 失败时仍要完成这些
        # handler 的注册，避免单个失败点连带丢失后续全部 handler 且无告警。
        try:
            from .services.hpo import hpo_controller_tick_handler
            _reg('training_core.hpo_controller_tick', hpo_controller_tick_handler)
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler 注册失败（hpo）: {exc}")

        try:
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
            from .services.project import auto_reset_expired_user_pools
            _reg(
                DATASET_PROFILE_BUILD_TASK_TYPE,
                dataset_profile_build_handler,
            )
            _reg(
                DATASET_SCHEMA_INFER_TASK_TYPE,
                dataset_schema_infer_handler,
            )
            _reg(
                DATASET_QUALITY_CHECK_TASK_TYPE,
                dataset_quality_check_handler,
            )
            _reg(
                LINEAGE_MATERIALIZE_TASK_TYPE,
                materialize_lineage_handler,
            )
            _reg(
                'training_core.auto_reset_user_pools',
                auto_reset_expired_user_pools,
            )
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler 注册失败（治理/血缘/池重置）: {exc}")

        try:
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
                _execute_cycle_shim,
            )
            _reg('training_core.execute_cycle', _execute_cycle_shim, timeout_seconds=3600, lane="plugin-execution")
            _reg('training_core.scheduler_tick', _tick_shim)
            _reg(
                'training_core.scheduler_refresh_inventory',
                _refresh_inventory_shim,
            )
            _reg(
                'training_core.scheduler_scan_queue_wait_alerts',
                _queue_wait_alerts_shim,
            )
            _reg(
                'training_core.scheduler_scan_low_gpu_utilization',
                _low_gpu_utilization_shim,
            )
            _reg(
                'training_core.scheduler_scan_allocation_leaks',
                _allocation_leak_shim,
            )
            _reg(
                'training_core.scheduler_scan_orphan_queue_entries',
                _queue_orphan_shim,
            )
            _reg(
                'training_core.scheduler_apply_runner_running',
                _apply_runner_running_shim,
            )
        except Exception as exc:
            Log.error(f"[{self.plugin_id}] worker handler 注册失败（调度器 shim）: {exc}")

        if failed:
            Log.error(
                f"[{self.plugin_id}] worker handler 注册不完整，缺失 {len(failed)} 个: "
                + ', '.join(failed)
            )

    def _wire_submit_publisher(self):
        """接线提交 publisher：内部事件发布与紧急 outbox 派发。"""
        try:
            from .services.submission import (
                register_submit_publisher,
                register_urgent_outbox_dispatcher,
            )

            def _publish(payload):
                """发布 training.job.submitted 内部事件；失败仅告警。"""
                try:
                    self._publish_internal_event('training.job.submitted', payload)
                except Exception as exc:
                    Log.warning(f"[{self.plugin_id}] submit publisher 内部事件发布失败: {exc}")

            register_submit_publisher(_publish)

            def _enqueue_outbox(event_id):
                """把 outbox 事件入队到 plugin-scheduler 通道。"""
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
        """清理提交 publisher 与紧急 outbox 派发器。"""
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
        """插件实例方法：转发 Runner 产出物就绪事件。"""
        return on_runner_artifact_ready(event)


plugin = TrainingCore()
