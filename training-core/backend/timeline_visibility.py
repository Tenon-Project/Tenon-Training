"""Exact technical outbox records; not job lifecycle transitions."""

from src.plugin_sdk.data import DataFilter, DataPredicate


TECHNICAL_EVENT_LABELS = {
    'training.job.reliable_log.committed': '可靠日志分块已提交',
    'training.job.guarded_platform_log.committed': '平台日志分块已提交',
    'training.job.guarded_platform_log.write_intent': '平台日志写入记录',
    'training.job.guarded_artifact.write_intent': '制品分块写入记录',
    'training.job.guarded_archive.write_intent': '归档写入意图',
    'training.job.guarded_object.tombstone': '对象存储回收标记',
    'training.job.storage_cleanup_requested': '存储清理请求',
    'runner.exec.log_chunk': '日志采集记录',
}
TECHNICAL_EVENT_TYPES = tuple(sorted(TECHNICAL_EVENT_LABELS))
PROJECTION_EVENT_TYPES = ('training.job.timeline.recorded', 'training.job.diagnosis.updated')


def ordinary_technical_outbox():
    """Delivery failures must remain visible in the core timeline."""
    return DataPredicate.all_of(
        DataFilter('event_type', 'in', TECHNICAL_EVENT_TYPES),
        DataFilter('failure_count', 'eq', 0),
        DataFilter('dead_lettered_at', 'is_null', True),
    )


def ordinary_technical_unified():
    """Hide existing informational projections without deleting them."""
    return DataPredicate.all_of(
        DataFilter('event_type', 'in', TECHNICAL_EVENT_TYPES),
        DataFilter('status', 'in', ('info', 'success')),
    )
