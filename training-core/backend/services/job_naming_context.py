"""任务名生成所需的上下文收集与回写。

与 ``job_naming``（提示词与 worker 入口）分开，是为了让「读上下文」和「写
名称」各自可单独测试，也避免 worker 入口模块承担数据访问细节。

读侧用 ``JobQueryRepository``（返回完整 ``TrainingJobDTO``），写侧走声明式
数据仓储并带 ``name_source='auto'`` 条件——两者都必须走契约层，不能碰
``job_observability`` 的窄投影（那只有 15 列，不含入口与名称来源）。
"""
from __future__ import annotations

from typing import Optional

from src.plugin_sdk import Log

__all__ = ['apply_generated_name', 'collect_name_context']

_NAME_SOURCE_USER = 'user'


def collect_name_context(job_id: str) -> Optional[dict[str, object]]:
    """收集生成任务名所需的上下文。

    只在任务名仍是自动来源时才返回；用户手填过的名称一律不动。

    Args:
        job_id: 任务 ID。

    Returns:
        上下文键值；任务不存在或用户已命名时返回 None。
    """
    from ..repositories.job_queries import JobQueryRepository

    job = JobQueryRepository(_data()).get(str(job_id))
    if job is None:
        return None
    if job.name_source == _NAME_SOURCE_USER:
        return None

    context: dict[str, object] = {
        'entrypoint': job.entrypoint,
        'args': ' '.join(str(item) for item in (job.args or ())),
    }
    if job.code_snapshot_id:
        context['commit_subject'], context['branch'] = _snapshot_hints(
            str(job.project_id), str(job.code_snapshot_id),
        )
    dataset_ids = list(job.dataset_version_ids or ())
    if dataset_ids:
        context['datasets'] = _dataset_labels(str(job.project_id), dataset_ids)
    return context


def _data():
    """返回插件声明式数据客户端。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件实例不可用')
    return plugin.ctx.data


def _snapshot_hints(project_id: str, snapshot_id: str) -> tuple[str, str]:
    """读取代码快照的提交说明与分支，供提示词使用。

    失败不影响命名主流程：没有提交信息时提示词退化为只看入口与数据集。
    """
    try:
        from ..repositories.code_snapshot_reads import CodeSnapshotReadRepository

        snapshot = CodeSnapshotReadRepository(_data()).get_for_project(project_id, snapshot_id)
    except Exception as exc:
        Log.debug(f'[training-core] 读取代码快照失败 snapshot={snapshot_id}: {type(exc).__name__}')
        return '', ''
    if snapshot is None:
        return '', ''
    return str(snapshot.commit_subject or ''), str(snapshot.branch or snapshot.ref or '')


_DATASET_LABEL_LIMIT = 5


def _dataset_labels(project_id: str, dataset_version_ids: list[object]) -> str:
    """把数据集版本转成「版本号」可读串。

    只有版本号参与提示词：内部 ID 对模型没有信息量，也不该外发。数据集名称
    需额外 join，收益低于成本，故只用版本号标识「用了哪一版数据」。

    提示词最多用到前几个版本，因此只查询前 ``_DATASET_LABEL_LIMIT`` 项：提交期
    允许最多 500 个版本，逐项查询全量会变成 500 次往返。

    Args:
        project_id: 项目 ID；与版本 ID 一起做归属过滤。
        dataset_version_ids: 任务绑定的数据集版本 ID 列表。

    Returns:
        ``、`` 连接的可读串；无可用版本时为空串。
    """
    from ..repositories.dataset_version_reads import DatasetVersionReadRepository

    repository = DatasetVersionReadRepository(_data())
    labels: list[str] = []
    for item in dataset_version_ids[:_DATASET_LABEL_LIMIT]:
        try:
            row = repository.get_for_project(project_id, str(item))
        except ValueError as exc:
            Log.debug(f'[training-core] 数据集版本标识无效 id={item}: {exc}')
            continue
        if row is None:
            continue
        version = str(row.version or '').strip()
        if version:
            labels.append(version)
    return '、'.join(labels)


def apply_generated_name(job_id: str, name: str) -> bool | None:
    """把生成的名称写回任务，仅当名称来源仍为自动。

    条件更新把并发保护放在数据层：用户在生成期间手动改名（``name_source``
    变为 ``user``）时本次更新不会命中，避免覆盖用户输入。

    Args:
        job_id: 任务 ID。
        name: 生成的名称。

    Returns:
        已写入返回 True，用户命名返回 False，派发中或版本冲突返回 None。
    """
    from src.plugin_sdk.data import DataFilter, DataQuery, RecordKey, UpdateRecord
    from src.plugin_sdk.errors import PluginConflictError

    repository = _data().repository('TrainingJob')
    page = repository.list(DataQuery(
        filters=(
            DataFilter('id', 'eq', str(job_id)),
            DataFilter('name_source', 'eq', 'auto'),
        ),
        page_size=1,
    ))
    if not page.records:
        return False
    record = page.records[0]
    if record.fields['state'] in {'allocating', 'dispatching'}:
        return None
    name = name[:200]
    if record.fields['name'] == name:
        return True
    try:
        repository.update(
            RecordKey(record.key.id),
            UpdateRecord({'name': name}),
            expected_version=record.version,
        )
    except PluginConflictError:
        return None
    return True
