"""Tracking 读取侧服务测试。

覆盖 get_run_detail / get_run_metrics / list_run_metric_names / get_sdk_guide
的真实数据返回与权限隔离。
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid
from contextlib import suppress
from urllib.parse import urlsplit

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_tracking_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _tracking_service():
    """获取 tracking 服务模块。

    Returns:
        backend.services.tracking 模块对象。
    """
    from backend.services import tracking
    return tracking


def _exceptions():
    """惰性获取 backend.exceptions 模块。

    Returns:
        backend.exceptions 模块对象。
    """
    from backend import exceptions
    return exceptions


def _telemetry_point(
    *,
    name: str,
    step: int,
    value: float,
    source: str = 'sdk',
    rank: int = 0,
) -> object:
    """构造通用 TDengine Telemetry Port 返回的训练指标点。"""
    from src.plugin_sdk.telemetry import TelemetryRow

    return TelemetryRow(
        ts=1_725_000_000_000 + step,
        tags=(
            ('plugin_id', 'training-core'),
            ('project_id', 'project-1'),
            ('stream', 'metrics'),
            ('entity_id', 'run-1'),
        ),
        values=(
            ('metric_name', name),
            ('sequence', step),
            ('numeric_value', value),
            ('source', source),
            ('partition', rank),
        ),
    )


class _TelemetryPlugin:
    """记录通用 TDengine 查询并返回预置指标点的宿主端口桩。"""

    def __init__(self, rows: tuple[object, ...], *, raises: bool = False) -> None:
        """初始化预置指标行、失败开关与调用记录。

        Args:
            rows: 预置返回的指标点元组。
            raises: 为 True 时查询抛异常模拟 TDengine 不可用。
        """
        self.rows = rows
        self.raises = raises
        self.calls: list[dict[str, object]] = []

    def host_query_telemetry(
        self,
        actor: object,
        super_table: str,
        *,
        filters: tuple[object, ...],
        time_range: object,
    ) -> tuple[object, ...]:
        """模拟宿主 Telemetry Port 的不可变查询结果。"""
        self.calls.append({
            'actor': actor,
            'super_table': super_table,
            'filters': filters,
            'time_range': time_range,
        })
        if self.raises:
            raise RuntimeError('TDengine unavailable')
        return self.rows


def _submitted_job(user_id: int = 801):
    """创建用户资源池、项目、实验、环境并提交任务。

    Args:
        user_id: 提交者与项目所有者的用户 ID。

    Returns:
        (项目, 实验, 任务) 三元组。
    """
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    return project, exp, TrainingJob.objects.get(id=result.job_id)


def _started_run_with_data(user_id: int = 801):
    """创建带任务的项目并开始 Tracking Run，随后刷入样本指标数据。

    Args:
        user_id: 提交者与项目所有者的用户 ID。

    Returns:
        (项目, 实验, 已开始的 TrackingRun) 三元组。
    """
    project, exp, job = _submitted_job(user_id)
    dataset_version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    actor = F.actor(user_id)
    tracking = _tracking_service()

    started = tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='run-x',
        framework='pytorch',
        params={'lr': 0.01, 'batch_size': 32},
        tags={'stage': 'dev', 'framework': 'torch'},
        input_datasets=[{'dataset_version_id': str(dataset_version.id), 'role': 'train'}],
        issue_token=False,
    )
    tracking.flush_run(
        actor,
        str(started['id']),
        batch_id='b-1',
        metrics=[
            {'name': 'loss', 'value': '0.9', 'step': 1, 'rank': 0},
            {'name': 'loss', 'value': '0.5', 'step': 2, 'rank': 0},
            {'name': 'acc', 'value': '0.7', 'step': 2, 'rank': 0},
        ],
    )
    return project, exp, started


@pytest.mark.django_db(transaction=True)
def test_run_names_use_exact_task_and_attempt_across_read_search_compare_and_reports():
    """验证 run 展示名在列表/详情/搜索/对比/报告中统一解析为任务名+attempt，且历史错误关联不泄漏外部项目名。"""
    from backend.services.experiment_reports import _format_markdown_report
    from backend.services.run_compare import compare_runs
    from backend.services.run_search_executor import search_runs

    project, experiment, job = _submitted_job(804)
    job.name = "目标检测训练"
    job.save(update_fields=["name"])
    tracking = _tracking_service()
    actor = F.actor(804)
    Attempt = F.get_model("TrainingJobAttempt")
    Run = F.get_model("TrackingRun")
    first = Attempt.objects.create(project_id=project.id, experiment_id=experiment.id, job_id=job.id,
                                  attempt_no=1, runner_kind="venv", idempotency_key="presentation-first")
    second = Attempt.objects.create(project_id=project.id, experiment_id=experiment.id, job_id=job.id,
                                   attempt_no=2, runner_kind="venv", idempotency_key="presentation-second")
    auto_name = f"venv:{job.id}"
    one = tracking.start_run(actor, str(project.id), str(experiment.id), job_id=str(job.id),
                             attempt_id=str(first.id), name=auto_name, source="runner")
    two = tracking.start_run(actor, str(project.id), str(experiment.id), job_id=str(job.id),
                             attempt_id=str(second.id), name=auto_name, source="runner")
    named = tracking.start_run(actor, str(project.id), str(experiment.id), name="用户定义运行", source="sdk")
    unnamed = tracking.start_run(actor, str(project.id), str(experiment.id), source="sdk")
    # 历史错误关联绝不能解析出外部项目的名称/attempt。
    foreign_project, foreign_experiment, foreign_job = _submitted_job(805)
    foreign_job.name = "其他项目绝密名称"
    foreign_job.save(update_fields=["name"])
    foreign_attempt = Attempt.objects.create(project_id=foreign_project.id, experiment_id=foreign_experiment.id,
                                             job_id=foreign_job.id, attempt_no=9, runner_kind="venv",
                                             idempotency_key="presentation-foreign")
    foreign_link = Run.objects.create(project_id=project.id, experiment_id=experiment.id, job_id=foreign_job.id,
                                      attempt_id=foreign_attempt.id, name=f"venv:{foreign_job.id}", source="runner")
    results = {r["id"]: r for r in tracking.list_runs(actor, str(project.id))}
    assert one["id"] != two["id"]
    assert [(results[r["id"]]["display_name"], results[r["id"]]["attempt_no"]) for r in (one, two)] == [
        ("目标检测训练", 1), ("目标检测训练", 2)]
    assert results[named["id"]]["display_name"] == "用户定义运行"
    assert results[unnamed["id"]]["display_name"] == ""
    assert results[str(foreign_link.id)]["display_name"] == ""
    assert results[str(foreign_link.id)]["attempt_no"] is None
    detail = tracking.get_run_detail(actor, two["id"])
    assert (detail["display_name"], detail["job_name"], detail["attempt_no"]) == ("目标检测训练", "目标检测训练", 2)
    assert detail["job"]["name"] == "目标检测训练"
    foreign_detail = tracking.get_run_detail(actor, str(foreign_link.id))
    assert foreign_detail["job"] is None and foreign_detail["attempt"] is None
    searched = search_runs(actor, str(project.id), text="目标检测", data=tracking._data())
    assert {r["id"] for r in searched["items"]} == {one["id"], two["id"]}
    assert sorted(r["attempt_no"] for r in searched["items"]) == [1, 2]
    comparison = compare_runs(tracking._data(), actor, str(project.id), run_ids=[one["id"], two["id"]])
    assert [r["id"] for r in comparison["runs"]] == [one["id"], two["id"]]
    report = _format_markdown_report("回归", None, None, comparison, 804)
    assert "目标检测训练 · 第1次" in report and "目标检测训练 · 第2次" in report
    assert "venv:" not in report and "其他项目绝密名称" not in report


@pytest.mark.django_db(transaction=True)
def test_get_run_detail_returns_params_metrics_artifacts_datasets_attempt():
    """验证 run 详情返回参数、标签、指标摘要、任务、输入数据集与 attempt 字段。"""
    project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    detail = tracking.get_run_detail(F.actor(801), str(started['id']))

    assert detail['id'] == started['id']
    assert detail['framework'] == 'pytorch'
    assert {p['key'] for p in detail['params']} == {'lr', 'batch_size'}
    tag_map = {t['key']: t['value'] for t in detail['tags']}
    assert tag_map == {'stage': 'dev', 'framework': 'torch'}
    assert len(detail['metrics_summary']) == 2
    loss_summary = next(m for m in detail['metrics_summary'] if m['name'] == 'loss')
    assert loss_summary['sample_count'] == 2
    assert loss_summary['last_step'] == 2
    assert loss_summary['last_value'] == '0.5'
    assert detail['job'] is not None and detail['job']['id']
    assert len(detail['input_datasets']) == 1
    # 手动创建的 run 不自动绑定 attempt（attempt 由 Runner 经 start_run_for_job 创建）
    assert 'attempt' in detail


@pytest.mark.django_db(transaction=True)
def test_get_run_metrics_returns_downsampled_series_and_filters():
    """验证 run 指标序列按名称过滤返回降采样点，不存在的指标返回空序列。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    payload = tracking.get_run_metrics(F.actor(801), str(started['id']), name='loss')
    assert len(payload['series']) == 1
    series = payload['series'][0]
    assert series['name'] == 'loss'
    assert len(series['points']) == 2
    assert series['points'][-1]['step'] == 2
    # 不存在的指标返回空序列
    empty = tracking.get_run_metrics(F.actor(801), str(started['id']), name='not_present')
    assert empty['series'] == []


@pytest.mark.django_db(transaction=True)
def test_get_run_metrics_prefers_tdengine_points_and_keeps_legacy_samples(monkeypatch: pytest.MonkeyPatch):
    """TDengine 同键点覆盖 PostgreSQL，新旧原始样本连续返回。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    plugin = _TelemetryPlugin((
        _telemetry_point(name='loss', step=2, value=0.4),
        _telemetry_point(name='loss', step=3, value=0.2),
    ))
    monkeypatch.setattr(tracking, '_get_plugin', lambda: plugin)

    payload = tracking.get_run_metrics(F.actor(801), str(started['id']), name='loss')

    assert plugin.calls and plugin.calls[0]['super_table'] == 'st_plugin_metric'
    assert len(payload['series']) == 1
    points = payload['series'][0]['points']
    assert [(point['step'], point['value']) for point in points] == [
        (1, '0.9'),
        (2, '0.4'),
        (3, '0.2'),
    ]


@pytest.mark.django_db(transaction=True)
def test_get_run_metrics_falls_back_to_postgresql_when_tdengine_is_unavailable(monkeypatch: pytest.MonkeyPatch):
    """TDengine 暂不可用时必须继续返回 PostgreSQL 双写样本。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    monkeypatch.setattr(tracking, '_get_plugin', lambda: _TelemetryPlugin((), raises=True))

    payload = tracking.get_run_metrics(F.actor(801), str(started['id']), name='loss')

    assert [(point['step'], point['value']) for point in payload['series'][0]['points']] == [
        (1, '0.9'),
        (2, '0.5'),
    ]


@pytest.mark.django_db(transaction=True)
def test_metric_ingest_persists_postgresql_aggregate_snapshot():
    """新指标写入必须同步更新 PostgreSQL 的可查询聚合快照。"""
    _project, _exp, started = _started_run_with_data(801)
    TrackingMetricAgg = F.get_model('TrackingMetricAgg')
    aggregate = TrackingMetricAgg.objects.get(
        run_id=started['id'],
        name='loss',
        source='sdk',
        rank=0,
    )

    assert aggregate.sample_count == 2
    assert str(aggregate.min_value) == '0.50000000' or str(aggregate.min_value) == '0.5'
    assert str(aggregate.max_value) == '0.90000000' or str(aggregate.max_value) == '0.9'
    assert str(aggregate.avg_value) == '0.70000000' or str(aggregate.avg_value) == '0.7'
    assert aggregate.last_step == 2
    assert str(aggregate.last_value) == '0.50000000' or str(aggregate.last_value) == '0.5'


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
def test_training_tracking_reads_real_tdengine_before_and_after_fallback(settings, monkeypatch, _declared_tracking_plugin):
    """用 Training Core 的写入 Worker 和指标查询验证真实时序库回退。"""
    endpoint = os.getenv('TRAINING_CORE_TEST_TDENGINE_URL')
    if not endpoint:
        pytest.skip('需要显式提供隔离的 TDengine 实例')
    assert urlsplit(endpoint).hostname in {'127.0.0.1', 'localhost'}
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.tdengine import degradation, recovery
    from src.apps.tdengine.client import tdengine_client
    from src.apps.tdengine.models import TelemetryPluginMetric
    from backend.services import tracking_metric_worker

    project, _, run = _started_run_with_data(801)
    host_service = plugin_manager.registry.get_plugin('training-core').sdk_service
    _declared_tracking_plugin.host_query_telemetry = host_service.host_query_telemetry
    _declared_tracking_plugin.host_write_telemetry_metrics = host_service.host_write_telemetry_metrics
    monkeypatch.setattr(_tracking_service(), '_get_plugin', lambda: _declared_tracking_plugin)
    monkeypatch.setattr(tracking_metric_worker, '_get_plugin', lambda: _declared_tracking_plugin)
    monkeypatch.delenv('TDENGINE_URL', raising=False)
    monkeypatch.delenv('TDENGINE_DB', raising=False)
    original = settings.TDENGINE
    database = f'tracking_{uuid.uuid4().hex[:12]}'

    def connect(target: str) -> None:
        """将宿主时序端口连接到本轮目标。"""
        settings.TDENGINE = {**original, 'URL': target, 'DATABASE': database}
        tdengine_client.reconfigure()

    def write(step: int) -> None:
        """通过插件 Worker 上报未进入业务主库快照的原始指标。"""
        result = tracking_metric_worker.write_tracking_metrics({
            'project_id': str(project.id), 'run_id': str(run['id']),
            'samples': [{'name': 'live_only', 'step': step, 'value': '0.25',
                         'source': 'sdk', 'rank': 0, 'timestamp_ms': int(time.time() * 1000)}],
        })
        assert result['written'] == 1

    def steps() -> list[int]:
        """通过 Tracking 服务读取原始指标。"""
        payload = _tracking_service().get_run_metrics(F.actor(801), str(run['id']), name='live_only')
        return [point['step'] for series in payload['series'] for point in series['points']]

    # 记录真实运行时异步执行器打开的数据库连接。
    # 恢复在该边界是同步的，因此返回后由本测试负责其生命周期。
    from django.db.backends.signals import connection_created
    opened = []
    def remember_connection(sender, connection, **kwargs):
        opened.append(connection)
    connection_created.connect(remember_connection, weak=False)
    degradation._cache_clear_degraded()
    try:
        connect(endpoint)
        asyncio.run(tdengine_client._raw_aexecute(f'CREATE DATABASE {database} VGROUPS 1'))
        write(3)
        assert steps() == [3]
        with socket.socket() as unavailable:
            unavailable.bind(('127.0.0.1', 0))
            connect(f'http://127.0.0.1:{unavailable.getsockname()[1]}')
            write(4)
            assert degradation.current_mode().degraded
            assert steps() == [4]
        connect(endpoint)
        assert recovery.run_recovery_job()['migrated'] == {'plugin_metric': 1}
        assert steps() == [3, 4]
        assert not TelemetryPluginMetric.objects.filter(entity_id=str(run['id'])).exists()
    finally:
        degradation._cache_clear_degraded()
        connect(endpoint)
        with suppress(Exception):
            asyncio.run(tdengine_client._raw_aexecute(f'DROP DATABASE IF EXISTS {database}'))
        settings.TDENGINE = original
        tdengine_client.reconfigure()
        # 恢复使用 asgiref 的线程敏感 ORM 执行器；在 pytest 销毁测试库
        # 之前，须在所属线程内关闭该连接。
        from asgiref.sync import sync_to_async
        from django.db import connections
        asyncio.run(sync_to_async(connections.close_all, thread_sensitive=True)())
        connections.close_all()
        connection_created.disconnect(remember_connection)
        # Django 通常禁止跨线程访问连接。这些已完成的执行器任务不再
        # 使用其测试专用包装器。显式允许关闭这些包装器，而非共享
        # 活跃请求。
        for connection in opened:
            if connection.connection is not None:
                connection.inc_thread_sharing()
                try:
                    connection.close()
                finally:
                    connection.dec_thread_sharing()


@pytest.mark.django_db(transaction=True)
def test_list_run_metric_names_returns_distinct_names():
    """验证 run 指标名列表返回去重后的 (name, rank) 组合。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    payload = tracking.list_run_metric_names(F.actor(801), str(started['id']))
    names = {(n['name'], n['rank']) for n in payload['names']}
    assert {('loss', 0), ('acc', 0)} <= names


@pytest.mark.django_db(transaction=True)
def test_list_run_metric_names_merges_tdengine_only_metric(monkeypatch: pytest.MonkeyPatch):
    """仅已写入 TDengine 的新指标也必须出现在前端选择器。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    monkeypatch.setattr(
        tracking,
        '_get_plugin',
        lambda: _TelemetryPlugin((_telemetry_point(name='throughput', step=1, value=12.5),)),
    )

    payload = tracking.list_run_metric_names(F.actor(801), str(started['id']))

    assert ('throughput', 0) in {(item['name'], item['rank']) for item in payload['names']}


@pytest.mark.django_db(transaction=True)
def test_get_sdk_guide_returns_framework_snippets_without_token():
    """验证 SDK 指南返回安装命令、框架片段与环境变量列表且不含明文 token。"""
    project, _exp, _job = _submitted_job(801)
    tracking = _tracking_service()
    guide = tracking.get_sdk_guide(F.actor(801), str(project.id))
    assert guide['project_id'] == str(project.id)
    assert guide['install'].startswith('pip install')
    assert 'pytorch' in guide['frameworks']
    assert 'hf_trainer' in guide['frameworks']
    assert str(project.id) in guide['base_snippet']
    env_names = {e['name'] for e in guide['env_vars']}
    assert {'SM_TRACKING_URI', 'SM_TRACKING_TOKEN', 'SM_RUN_ID'} <= env_names
    # 不得包含任何明文 token
    flat = str(guide)
    assert 'smt_' not in flat and 'token' not in flat.lower().split('tokenname')
    # 框架片段以 project_id 引用
    for snippet in guide['framework_snippets'].values():
        assert str(project.id) in snippet


@pytest.mark.django_db(transaction=True)
def test_non_member_cannot_read_run_detail_or_metrics():
    """验证非项目成员读取 run 详情或指标时被 IDOR 拒绝。"""
    _project, _exp, started = _started_run_with_data(801)
    tracking = _tracking_service()
    other = F.actor(802)
    with pytest.raises(_exceptions().IDORError):
        tracking.get_run_detail(other, str(started['id']))
    with pytest.raises(_exceptions().IDORError):
        tracking.get_run_metrics(other, str(started['id']))


@pytest.mark.django_db(transaction=True)
def test_non_member_cannot_read_sdk_guide():
    """验证非项目成员读取 SDK 指南时被 IDOR 拒绝。"""
    project, _exp, _job = _submitted_job(801)
    tracking = _tracking_service()
    with pytest.raises(_exceptions().IDORError):
        tracking.get_sdk_guide(F.actor(802), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_get_run_detail_unknown_run_returns_not_found():
    """验证查询未知 run ID 返回 NotFound。"""
    tracking = _tracking_service()
    with pytest.raises(_exceptions().NotFound):
        tracking.get_run_detail(F.actor(801), '00000000-0000-0000-0000-000000000000')


@pytest.mark.django_db(transaction=True)
def test_runner_run_projects_real_single_attempt_job_facts_without_mutating_tracking():
    """验证 Runner run 精确投影单 attempt 任务事实（指标/产物/数据集）且不伪造 SDK 行、不泄漏敏感参数。"""
    project, exp, job = _submitted_job(811)
    dataset = F.make_dataset_version(project_id=project.id, created_by_id=811, version='v7')
    job.dataset_version_ids_json = [str(dataset.id)]
    # 参数与环境变量可能包含密钥；它们不是 tracking 参数。
    job.args_json = ['--token=synthetic-secret']
    job.env_vars_json = {'SECRET': 'synthetic-secret'}
    job.save(update_fields=['dataset_version_ids_json', 'args_json', 'env_vars_json'])
    Attempt = F.get_model('TrainingJobAttempt')
    attempt = Attempt.objects.create(project_id=project.id, experiment_id=exp.id, job_id=job.id,
                                     attempt_no=1, runner_kind='venv', idempotency_key='runner-facts-attempt')
    actor = F.actor(811)
    tracking = _tracking_service()
    run = tracking.start_run(actor, str(project.id), str(exp.id), job_id=str(job.id),
                             attempt_id=str(attempt.id), source='runner', issue_token=False)
    metric = F.get_model('TrainingJobMetric')
    metric.objects.create(job_id=job.id, project_id=project.id, name='fitness', step=0, value=0)
    metric.objects.create(job_id=job.id, project_id=project.id, name='acc', step=3, value='0.5')
    terminal = F.make_artifact(job=job, artifact_type='model', created_by_user_id=811)
    removed = F.make_artifact(job=job, artifact_type='log', object_key=f'logs/{job.id}/removed.log')
    removed.deleted = True
    removed.save(update_fields=['deleted'])
    tracking.flush_run(actor, run['id'], batch_id='existing-sdk',
                       metrics=[{'name': 'acc', 'step': 3, 'value': '0.6', 'rank': 0}])
    sample_count = F.get_model('TrackingMetricSample').objects.filter(run_id=run['id']).count()
    detail = tracking.get_run_detail(actor, run['id'])
    assert detail['params'] == [] and detail['tags'] == []
    assert 'synthetic-secret' not in str(detail)
    summary = {item['name']: item for item in detail['metrics_summary']}
    assert summary['fitness']['last_value'] == '0' and summary['fitness']['source'] == 'runner'
    assert summary['acc']['sample_count'] == 1 and summary['acc']['last_value'] == '0.6'
    assert [item['artifact_id'] for item in detail['artifact_refs']] == [str(terminal.id)]
    assert detail['artifact_refs'][0]['source'] == 'job'
    inputs = detail['input_datasets']
    assert len(inputs) == 1 and inputs[0]['dataset_version_id'] == str(dataset.id)
    assert inputs[0]['dataset_id'] == str(dataset.dataset_id) and inputs[0]['version'] == 'v7'
    assert inputs[0]['role'] == 'input' and inputs[0]['source'] == 'job' and inputs[0]['dataset_name']
    points = tracking.get_run_metrics(actor, run['id'], name='fitness', source='runner')['series']
    assert len(points) == 1 and points[0]['points'][0]['step'] == 0
    assert points[0]['points'][0]['value'] == '0' and points[0]['points'][0]['wall_time']
    assert tracking.get_run_metrics(actor, run['id'], name='acc', source='runner')['series'] == []
    assert ('fitness', 0, 'runner') in {(r['name'], r['rank'], r['source'])
                                         for r in tracking.list_run_metric_names(actor, run['id'])['names']}
    assert tracking.get_run_detail(actor, run['id']) == detail
    assert F.get_model('TrackingMetricSample').objects.filter(run_id=run['id']).count() == sample_count
    assert not F.get_model('TrackingArtifactRef').objects.filter(run_id=run['id']).exists()
    assert not F.get_model('TrackingInputDataset').objects.filter(run_id=run['id']).exists()
    with pytest.raises(_exceptions().IDORError):
        tracking.get_run_detail(F.actor(812), run['id'])


@pytest.mark.django_db(transaction=True)
def test_runner_run_never_attributes_ambiguous_multi_attempt_job_facts():
    """验证多 attempt 任务时 Runner run 不归属歧义任务级事实（指标/产物/数据集只认精确 attempt 数据）。"""
    project, exp, job = _submitted_job(813)
    dataset = F.make_dataset_version(project_id=project.id, created_by_id=813)
    job.dataset_version_ids_json = [str(dataset.id)]
    job.save(update_fields=['dataset_version_ids_json'])
    Attempt = F.get_model('TrainingJobAttempt')
    original = Attempt.objects.create(project_id=project.id, experiment_id=exp.id, job_id=job.id,
                                      attempt_no=1, runner_kind='venv', idempotency_key='ambiguous-first')
    Attempt.objects.create(project_id=project.id, experiment_id=exp.id, job_id=job.id,
                           attempt_no=2, runner_kind='venv', idempotency_key='ambiguous-second')
    actor = F.actor(813)
    tracking = _tracking_service()
    run = tracking.start_run(actor, str(project.id), str(exp.id), job_id=str(job.id),
                             attempt_id=str(original.id), source='runner', issue_token=False)
    F.get_model('TrainingJobMetric').objects.create(job_id=job.id, project_id=project.id,
                                                     name='unattributed', step=0, value=1)
    F.make_artifact(job=job, artifact_type='model', created_by_user_id=813)
    tracking.flush_run(actor, run['id'], batch_id='exact-attempt',
                       metrics=[{'name': 'recorded', 'step': 0, 'value': '0', 'rank': 0}])
    detail = tracking.get_run_detail(actor, run['id'])
    assert [m['name'] for m in detail['metrics_summary']] == ['recorded']
    assert detail['artifact_refs'] == [] and detail['input_datasets'] == []
    assert tracking.get_run_metrics(actor, run['id'], name='unattributed')['series'] == []
    assert 'unattributed' not in {m['name'] for m in tracking.list_run_metric_names(actor, run['id'])['names']}
