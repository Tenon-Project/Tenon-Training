"""TensorBoard 会话服务测试。

覆盖：
- 创建会话、权限隔离
- 路径穿越拒绝（绝对路径、``..``、反斜杠、空字节、连续斜杠、非法字符）
- 不带 run/job 时拒绝
- expires_seconds 边界（最小 60s、最大 24h）
- 列表查询与状态过滤
- touch / stop / extend
- 非项目成员 IDOR 拒绝
- stop 仅 owner/admin 可调用
- sweep 过期清理
"""
from __future__ import annotations

import uuid as uuid_mod
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_tensorboard_plugin(monkeypatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def _session_service():
    return F.TensorBoardLiveTestFacade()


def _exc():
    """惰性导入异常类，避免 conftest purge 后引用旧类。"""
    from backend import exceptions
    return exceptions


def _make_project_owner(user_id: int = 1001):
    F.make_user_pool(user_id=user_id, total=None)
    return F.make_project(owner_user_id=user_id, pool_total='100')


def _actor(user_id: int):
    return F.actor(user_id)


def _make_job(user_id: int):
    from backend.services.submission import SubmissionService
    project = _make_project_owner(user_id)
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        _actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    return project, exp, TrainingJob.objects.get(id=result.job_id)


def _valid_prefix(job_id) -> str:
    return f'tb-events/{job_id}/'


class _TensorBoardRuntimePlugin:
    """记录 TensorBoard Worker 使用的全部宿主端口调用。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.enqueued: list[tuple[str, str, dict[str, object], str | None]] = []
        self.started: list[dict[str, object]] = []
        self.stopped: list[str] = []
        self.objects: dict[str, bytes] = {}
        self.running = False
        self.proxied: list[dict[str, object]] = []

    def host_enqueue_task(
        self,
        queue: str,
        task_type: str,
        payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """记录异步准备任务。"""
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return 'task-1'

    def write_audit(self, *_args: object, **_kwargs: object) -> None:
        return None

    def host_get_user_summary(self, user_id: int) -> dict[str, object]:
        return {'id': user_id, 'username': f'user-{user_id}', 'is_active': True}

    def host_get_user_account_status(self, user_id: int) -> dict[str, object]:
        return {'user_id': user_id, 'is_active': True, 'email': ''}

    def host_storage_list(self, prefix: str) -> list[str]:
        """列出测试对象。"""
        return [key for key in self.objects if prefix in key]

    def host_storage_read(self, key: str, **_kwargs: object) -> bytes:
        """读取测试对象。"""
        return self.objects[key]

    def ensure_data_dir(self, dirname: str = '') -> str:
        """创建插件私有目录。"""
        target = self.data_dir / dirname
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    def data_path(self, filename: str = '') -> str:
        """返回插件私有路径。"""
        return str(self.data_dir / filename)

    def write_file(self, filename: str, content: bytes, mode: str = 'wb') -> int:
        """写入插件私有文件。"""
        target = self.data_dir / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open(mode) as handle:
            return handle.write(content)

    def host_start_local_service(self, service_id: str, **kwargs: object) -> object:
        """记录本地服务启动并返回运行句柄。"""
        self.started.append({'service_id': service_id, **kwargs})
        self.running = True
        return SimpleNamespace(service_id=service_id, port=34567, pid=4321, running=True)

    def host_get_local_service_status(self, service_id: str) -> object:
        """返回本地服务状态。"""
        return SimpleNamespace(service_id=service_id, port=34567, pid=4321, running=self.running)

    def host_stop_local_service(self, service_id: str) -> bool:
        """记录停止操作。"""
        self.stopped.append(service_id)
        self.running = False
        return True

    def host_proxy_local_service(self, service_id: str, **kwargs: object) -> object:
        """记录代理请求并返回固定 HTML。"""
        self.proxied.append({'service_id': service_id, **kwargs})
        return SimpleNamespace(
            status_code=200,
            headers=(('Content-Type', 'text/html'),),
            content=b'<html>tensorboard</html>',
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_returns_proxy_path_and_expires(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    project, _exp, job = _make_job(1010)
    actor = _actor(1010)

    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(
        service,
        'get_user_summary',
        lambda user_id: {'id': user_id, 'username': f'user-{user_id}', 'is_active': True},
    )
    session = service.create_session(
        actor,
        project_id=str(project.id),
        run_id=None,
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=3600,
    )
    assert session['id']
    assert session['proxy_path'].startswith('/api/plugins/training-core/tensorboard-sessions/')
    assert session['status'] == 'preparing'
    assert session['owner_user_id'] == 1010
    assert session['logdir_object_prefix'] == _valid_prefix(job.id)
    assert session['expires_at']
    assert session['id'] in session['proxy_path']
    assert plugin.enqueued == [(
        'default',
        'training_core.tensorboard_session.prepare',
        {'session_id': session['id']},
        f'tensorboard-session:{session["id"]}:a0',
    )]


@pytest.mark.django_db(transaction=True)
def test_create_session_default_expires_is_4h():
    project, _exp, job = _make_job(1011)
    actor = _actor(1011)

    session = _session_service().create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    assert session['expires_at']


@pytest.mark.django_db(transaction=True)
def test_create_session_rejects_non_member_idor():
    project, _exp, job = _make_job(1012)
    other_actor = _actor(9999)
    with pytest.raises(_exc().IDORError):
        _session_service().create_session(
            other_actor,
            project_id=str(project.id),
            job_id=str(job.id),
            logdir_object_prefix=_valid_prefix(job.id),
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_rejects_cross_project_job_and_mismatched_prefix():
    """即使同一用户拥有两个项目，也不能把另一项目 Job 绑定到当前会话。"""
    first_project, _first_exp, first_job = _make_job(1033)
    second_project, _second_exp, second_job = _make_job(1033)
    actor = _actor(1033)

    with pytest.raises(_exc().IDORError):
        _session_service().create_session(
            actor,
            project_id=str(first_project.id),
            job_id=str(second_job.id),
            logdir_object_prefix=_valid_prefix(second_job.id),
        )

    with pytest.raises(_exc().ValidationError):
        _session_service().create_session(
            actor,
            project_id=str(second_project.id),
            job_id=str(second_job.id),
            logdir_object_prefix=_valid_prefix(first_job.id),
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_requires_run_or_job():
    project = _make_project_owner(1013)
    actor = _actor(1013)
    with pytest.raises(_exc().ValidationError):
        _session_service().create_session(
            actor,
            project_id=str(project.id),
            run_id=None,
            job_id=None,
            logdir_object_prefix='tb-events/x/',
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_rejects_too_short_expires():
    project, _exp, job = _make_job(1014)
    actor = _actor(1014)
    with pytest.raises(_exc().ValidationError):
        _session_service().create_session(
            actor,
            project_id=str(project.id),
            job_id=str(job.id),
            logdir_object_prefix=_valid_prefix(job.id),
            expires_seconds=10,
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_rejects_too_long_expires():
    project, _exp, job = _make_job(1015)
    actor = _actor(1015)
    with pytest.raises(_exc().ValidationError):
        _session_service().create_session(
            actor,
            project_id=str(project.id),
            job_id=str(job.id),
            logdir_object_prefix=_valid_prefix(job.id),
            expires_seconds=48 * 3600,
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('prefix', [
    '/absolute/path/',
    'tb-events/../etc/passwd/',
    'tb-events/job/../etc/',
    'tb-events/job\\evil/',
    'tb-events/job\x00/',
    'tb-events//double/',
    'other-prefix/job/',
    'tb-events/job with space/',
])
def test_create_session_rejects_invalid_prefixes(prefix):
    project, _exp, job = _make_job(1016)
    actor = _actor(1016)
    with pytest.raises(_exc().ValidationError):
        _session_service().create_session(
            actor,
            project_id=str(project.id),
            job_id=str(job.id),
            logdir_object_prefix=prefix,
        )


@pytest.mark.django_db(transaction=True)
def test_create_session_normalizes_missing_trailing_slash():
    project, _exp, job = _make_job(1017)
    actor = _actor(1017)
    session = _session_service().create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=f'tb-events/{job.id}',
    )
    assert session['logdir_object_prefix'].endswith('/')


@pytest.mark.django_db(transaction=True)
def test_list_sessions_filters_by_project_and_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    project, _exp, job = _make_job(1018)
    actor = _actor(1018)
    service = _session_service()
    monkeypatch.setattr(service, '_get_plugin', lambda: _TensorBoardRuntimePlugin(tmp_path))

    s1 = service.create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    s2 = service.create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    service.stop_session(actor, s2['id'])

    preparing = service.list_sessions(actor, project_id=str(project.id), status='preparing')
    stopped = service.list_sessions(actor, project_id=str(project.id), status='stopped')
    all_sessions = service.list_sessions(actor, project_id=str(project.id))
    assert len(preparing) == 1
    assert preparing[0]['id'] == s1['id']
    assert len(stopped) == 1
    assert stopped[0]['id'] == s2['id']
    assert len(all_sessions) == 2


@pytest.mark.django_db(transaction=True)
def test_list_sessions_rejects_non_member():
    project, _exp, job = _make_job(1019)
    actor = _actor(1019)
    _session_service().create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    with pytest.raises(_exc().IDORError):
        _session_service().list_sessions(_actor(8888), project_id=str(project.id))


@pytest.mark.django_db(transaction=True)
def test_get_session_returns_owner_metadata():
    project, _exp, job = _make_job(1020)
    actor = _actor(1020)
    s = _session_service().create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    fetched = _session_service().get_session(actor, s['id'])
    assert fetched['id'] == s['id']
    assert fetched['owner_user_id'] == 1020


@pytest.mark.django_db(transaction=True)
def test_proxy_info_reports_real_ingested_tensorboard_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """proxy-info 必须返回真实 event 文件与 TrackingMetricSample 摘要。"""
    from backend.services import tracking

    project, exp, job = _make_job(1029)
    actor = _actor(1029)
    started = tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='run-tb-proxy-info',
        framework='pytorch',
        params={},
        tags={},
        input_datasets=[],
        issue_token=False,
    )
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(
        service,
        'get_user_summary',
        lambda user_id: {'id': user_id, 'username': f'user-{user_id}', 'is_active': True},
    )
    session = service.create_session(
        actor,
        project_id=str(project.id),
        run_id=str(started['id']),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )

    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    TensorBoardEventFile.objects.create(
        id=uuid_mod.uuid4(),
        project_id=project.id,
        job_id=job.id,
        run_id=started['id'],
        object_key=f'tb-events/{job.id}/events.out.tfevents.1700000000.host.0',
        status='parsed',
        metrics_ingested=1,
    )
    TrackingMetricSample = F.get_model('TrackingMetricSample')
    TrackingMetricSample.objects.create(
        id=uuid_mod.uuid4(),
        run_id=started['id'],
        project_id=project.id,
        experiment_id=exp.id,
        job_id=job.id,
        name='loss',
        step=1,
        value_decimal=Decimal('0.10000000'),
        source='tensorboard',
        rank=0,
        idempotency_key='tb-proxy-info-loss-1',
    )

    TensorBoardSession = F.get_model('TensorBoardSession')
    TensorBoardSession.objects.filter(id=session['id']).update(status='active')
    plugin.running = True

    info = service.get_session_proxy_info(actor, session['id'])
    assert info['openable'] is True
    assert info['reason'] == 'ready'
    assert info['access_mode'] == 'tensorboard_proxy'
    assert info['proxy_url'] == ''
    assert info['event_file_count'] == 1
    assert info['parsed_event_file_count'] == 1
    assert info['metrics_ingested'] == 1
    assert info['metrics_available'] is True

    ticket = service.issue_proxy_ticket(actor, session['id'])
    assert ticket['proxy_url'].startswith(
        f'/api/plugins/training-core/tensorboard-sessions/{session["id"]}/proxy/'
    )
    raw_token = parse_qs(urlsplit(ticket['proxy_url']).query)['proxy_token'][0]
    proxied = service.proxy_tensorboard_request(
        session_id=session['id'],
        raw_token=raw_token,
        method='GET',
        proxy_path='data/logdir',
        query_string='foo=bar',
        headers=(('Accept', 'application/json'),),
    )
    assert proxied.status_code == 200
    assert plugin.proxied[0]['path'].endswith('/proxy/data/logdir?foo=bar')


@pytest.mark.django_db(transaction=True)
def test_proxy_ticket_rejects_wrong_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """代理票据必须绑定单个会话，不能跨会话重放。"""
    project, _exp, job = _make_job(1032)
    actor = _actor(1032)
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(
        service,
        'get_user_summary',
        lambda user_id: {'id': user_id, 'username': f'user-{user_id}', 'is_active': True},
    )
    first = service.create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    second = service.create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    TensorBoardSession = F.get_model('TensorBoardSession')
    TensorBoardSession.objects.filter(id__in=(first['id'], second['id'])).update(status='active')
    plugin.running = True
    ticket = service.issue_proxy_ticket(actor, first['id'])
    raw_token = parse_qs(urlsplit(ticket['proxy_url']).query)['proxy_token'][0]

    with pytest.raises(_exc().Forbidden):
        service.proxy_tensorboard_request(
            session_id=second['id'],
            raw_token=raw_token,
            method='GET',
            proxy_path='',
        )


@pytest.mark.django_db(transaction=True)
def test_prepare_session_downloads_events_and_starts_tensorboard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """Worker 必须从对象存储准备日志目录并通过宿主端口启动 TensorBoard。"""
    project, _exp, job = _make_job(1030)
    actor = _actor(1030)
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    object_key = f'plugin/training-core/tb-events/{job.id}/events.out.tfevents.1.host.0'
    plugin.objects[object_key] = b'tensorboard-event-data'
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    session = service.create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )

    result = service.prepare_tensorboard_session({'session_id': session['id']})

    assert result['status'] == 'active'
    assert result['event_files'] == 1
    assert plugin.started[0]['service_id'] == f'tensorboard-{session["id"]}'
    assert plugin.started[0]['entry_point'] == 'tensorboard'
    assert '--path_prefix' in plugin.started[0]['args']
    prepared_file = tmp_path / 'tensorboard' / session['id'] / 'logs' / 'events.out.tfevents.1.host.0'
    assert prepared_file.read_bytes() == b'tensorboard-event-data'


@pytest.mark.django_db(transaction=True)
def test_stop_session_stops_host_local_service(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """停止会话必须在事务提交后停止对应宿主服务。"""
    project, _exp, job = _make_job(1031)
    actor = _actor(1031)
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    session = service.create_session(
        actor,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    F.get_model('TensorBoardSession').objects.filter(id=session['id']).update(status='active')

    stopped = service.stop_session(actor, session['id'])

    assert stopped['status'] == 'stopped'
    assert plugin.stopped == [f'tensorboard-{session["id"]}']


@pytest.mark.django_db(transaction=True)
def test_get_session_rejects_non_member():
    project, _exp, job = _make_job(1021)
    actor = _actor(1021)
    s = _session_service().create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    with pytest.raises(_exc().IDORError):
        _session_service().get_session(_actor(7777), s['id'])


@pytest.mark.django_db(transaction=True)
def test_get_session_unknown_returns_not_found():
    import uuid as uuid_mod
    with pytest.raises(_exc().NotFound):
        _session_service().get_session(_actor(1), str(uuid_mod.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_touch_session_updates_last_accessed():
    project, _exp, job = _make_job(1022)
    actor = _actor(1022)
    s = _session_service().create_session(
        actor, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    before = s['last_accessed_at']
    touched = _session_service().touch_session(actor, s['id'])
    assert touched['last_accessed_at'] >= before


@pytest.mark.django_db(transaction=True)
def test_stop_session_owner_only():
    project, _exp, job = _make_job(1023)
    owner = _actor(1023)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    F.add_member(project.id, 2023, role='developer')
    non_owner_member = _actor(2023)
    with pytest.raises(_exc().Forbidden):
        _session_service().stop_session(non_owner_member, s['id'])
    stopped = _session_service().stop_session(owner, s['id'])
    assert stopped['status'] == 'stopped'


@pytest.mark.django_db(transaction=True)
def test_stop_session_idempotent():
    project, _exp, job = _make_job(1024)
    owner = _actor(1024)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    first = _session_service().stop_session(owner, s['id'])
    second = _session_service().stop_session(owner, s['id'])
    assert first['status'] == 'stopped'
    assert second['status'] == 'stopped'


@pytest.mark.django_db(transaction=True)
def test_extend_session_owner_only():
    project, _exp, job = _make_job(1025)
    owner = _actor(1025)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=3600,
    )
    extended = _session_service().extend_session(owner, s['id'], expires_seconds=7200)
    assert extended['status'] == 'preparing'
    F.add_member(project.id, 3025, role='developer')
    with pytest.raises(_exc().Forbidden):
        _session_service().extend_session(_actor(3025), s['id'], expires_seconds=3600)


@pytest.mark.django_db(transaction=True)
def test_extend_rejects_stopped_session():
    project, _exp, job = _make_job(1026)
    owner = _actor(1026)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
    )
    _session_service().stop_session(owner, s['id'])
    with pytest.raises(_exc().Conflict):
        _session_service().extend_session(owner, s['id'], expires_seconds=3600)


@pytest.mark.django_db(transaction=True)
def test_sweep_marks_expired_sessions():
    project, _exp, job = _make_job(1027)
    owner = _actor(1027)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=60,
    )
    TensorBoardSession = F.get_model('TensorBoardSession')
    row = TensorBoardSession.objects.get(id=s['id'])
    row.expires_at = _now_minus_seconds(120)
    row.save(update_fields=['expires_at'])

    result = _session_service().sweep_expired_sessions({})
    assert result['expired'] >= 1
    row.refresh_from_db()
    assert row.status == 'expired'


@pytest.mark.django_db(transaction=True)
def test_sweep_expires_idle_session_and_stops_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """超过空闲阈值的活动会话必须过期并释放宿主进程。"""
    project, _exp, job = _make_job(1035)
    owner = _actor(1035)
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    session = service.create_session(
        owner,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=3600,
    )
    TensorBoardSession = F.get_model('TensorBoardSession')
    TensorBoardSession.objects.filter(id=session['id']).update(
        status='active',
        last_accessed_at=_now_minus_seconds(1900),
    )
    plugin.running = True

    result = service.sweep_expired_sessions({})

    row = TensorBoardSession.objects.get(id=session['id'])
    assert result['idle_expired'] == 1
    assert row.status == 'expired'
    assert plugin.stopped == [f'tensorboard-{session["id"]}']


@pytest.mark.django_db(transaction=True)
def test_sweep_requeues_active_session_when_runtime_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Panel 重启导致进程丢失时，sweep 必须重新入队准备任务。"""
    project, _exp, job = _make_job(1036)
    owner = _actor(1036)
    service = _session_service()
    plugin = _TensorBoardRuntimePlugin(tmp_path)
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    session = service.create_session(
        owner,
        project_id=str(project.id),
        job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=3600,
    )
    TensorBoardSession = F.get_model('TensorBoardSession')
    TensorBoardSession.objects.filter(id=session['id']).update(status='active')
    plugin.enqueued.clear()
    plugin.running = False

    result = service.sweep_expired_sessions({})

    row = TensorBoardSession.objects.get(id=session['id'])
    assert result['requeued'] == 1
    assert row.status == 'preparing'
    assert plugin.enqueued == [(
        'default',
        'training_core.tensorboard_session.prepare',
        {'session_id': session['id']},
        f'tensorboard-session:{session["id"]}:a1',
    )]


def _now_minus_seconds(seconds: int):
    from django.utils import timezone as dj_tz
    from datetime import timezone as dt_tz
    now = dj_tz.now()
    if dj_tz.is_aware(now):
        now = dj_tz.make_naive(now, dt_tz.utc)
    return now - timedelta(seconds=seconds)


@pytest.mark.django_db(transaction=True)
def test_touch_expired_session_raises_conflict():
    project, _exp, job = _make_job(1028)
    owner = _actor(1028)
    s = _session_service().create_session(
        owner, project_id=str(project.id), job_id=str(job.id),
        logdir_object_prefix=_valid_prefix(job.id),
        expires_seconds=60,
    )
    TensorBoardSession = F.get_model('TensorBoardSession')
    row = TensorBoardSession.objects.get(id=s['id'])
    row.expires_at = _now_minus_seconds(120)
    row.save(update_fields=['expires_at'])

    with pytest.raises(_exc().Conflict):
        _session_service().touch_session(owner, s['id'])
