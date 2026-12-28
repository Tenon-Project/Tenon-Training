"""训练产物测试：检查点登记与标注、软删除、下载 URL、保留策略清理与 Runner 产物就绪。"""
from __future__ import annotations

import pytest
from django.utils import timezone as dj_timezone
from datetime import timedelta

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


def _submitted_job(user_id: int = 701):
    """构造已提交的训练任务，返回项目/实验/环境与作业四元组。

    Args:
        user_id: 归属用户 ID。

    Returns:
        项目、实验、环境预设版本与作业记录四元组。
    """
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    return project, exp, env, job


@pytest.mark.django_db(transaction=True)
def test_register_checkpoint_artifact_and_list():
    """验证注册检查点产物后列表返回步数投影与上报来源标注。"""
    _, _, _, job = _submitted_job()
    from backend.services import artifacts

    payload = artifacts.register_artifact(
        F.actor(701),
        str(job.id),
        artifact_type='checkpoint',
        name='step-10.pt',
        object_key=f'checkpoints/{job.id}/step-10.pt',
        size_bytes=2048,
        sha256='b' * 64,
        checkpoint={'step': 10, 'metric_name': 'loss', 'metric_value': '0.42', 'is_latest': True},
    )

    assert payload['artifact_type'] == 'checkpoint'
    assert payload['checkpoint']['step'] == 10
    assert payload['checkpoint']['is_latest'] is True
    checkpoints = artifacts.list_checkpoints(F.actor(701), str(job.id))
    assert len(checkpoints) == 1
    assert checkpoints[0]['artifact']['object_key'].endswith('step-10.pt')
    assert checkpoints[0]['display_step'] == 10
    assert checkpoints[0]['step_source'] == 'reported'


@pytest.mark.django_db(transaction=True)
def test_checkpoint_step_projection_retains_record_and_distinguishes_unknown_and_reported_zero():
    """验证检查点步数投影区分文件名推断、未知与上报零值，且不回写数据库。"""
    _, _, _, job = _submitted_job(user_id=742)
    from backend.services import artifacts
    from backend.api.artifacts import _parse_checkpoint

    known_path = 'rl-smoke/sb3_lesson_first_star_regular_92f9631cbb/checkpoints/step_128.zip'
    artifact = F.make_artifact(job=job, metadata={'logical_path': known_path})
    checkpoint = F.make_checkpoint(artifact=artifact, step=0)
    checkpoint.metric_name = ''
    checkpoint.metric_value = None
    checkpoint.save(update_fields=['metric_name', 'metric_value'])
    projected = artifacts.checkpoint_to_response(checkpoint, artifact)
    assert (projected['step'], projected['display_step'], projected['step_source']) == (0, 128, 'filename')
    checkpoint.refresh_from_db()
    assert checkpoint.step == 0
    assert projected['metric_value'] is None

    artifact.metadata_json = {'logical_path': 'some/step_128.zip'}
    projected = artifacts.checkpoint_to_response(checkpoint, artifact)
    assert projected['display_step'] is None
    assert projected['step_source'] == 'unknown'
    artifact.metadata_json = {'logical_path': known_path}
    artifact.source = 'user'
    assert artifacts.checkpoint_to_response(checkpoint, artifact)['display_step'] is None

    assert 'step' not in _parse_checkpoint({'checkpoint': {}})
    explicit_zero = artifacts.register_artifact(
        F.actor(742), str(job.id), artifact_type='checkpoint', name='reported-zero',
        object_key=f'checkpoints/{job.id}/explicit-zero.zip',
        metadata={'logical_path': known_path}, checkpoint={'step': 0},
    )['checkpoint']
    assert (explicit_zero['step'], explicit_zero['display_step'], explicit_zero['step_source']) == (0, 0, 'reported')


@pytest.mark.django_db(transaction=True)
def test_mark_checkpoint_latest_and_best_are_job_local():
    """验证最新/最优检查点标记限定在任务内，重复标记幂等且事件去重。"""
    _, _, _, job = _submitted_job(user_id=702)
    a1 = F.make_artifact(job=job, object_key=f'checkpoints/{job.id}/step-1.pt', created_by_user_id=702)
    a2 = F.make_artifact(job=job, object_key=f'checkpoints/{job.id}/step-2.pt', created_by_user_id=702)
    c1 = F.make_checkpoint(artifact=a1, step=1, is_latest=True)
    c2 = F.make_checkpoint(artifact=a2, step=2, is_latest=False)

    from backend.services import artifacts

    marked = artifacts.mark_checkpoint(F.actor(702), str(c2.id), latest=True, best=True)
    assert marked['is_latest'] is True
    assert marked['is_best'] is True

    Checkpoint = F.get_model('Checkpoint')
    c1.refresh_from_db()
    c2.refresh_from_db()
    assert c1.is_latest is False
    assert c2.is_latest is True
    assert Checkpoint.objects.filter(job_id=job.id, is_latest=True).count() == 1

    replay = artifacts.mark_checkpoint(F.actor(702), str(c2.id), latest=True, best=True)
    assert replay['is_latest'] is True
    assert replay['is_best'] is True
    assert F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=c2.id, event_type='training.checkpoint.marked',
    ).count() == 1

    artifacts.mark_checkpoint(F.actor(702), str(c1.id), latest=True)
    remarked = artifacts.mark_checkpoint(F.actor(702), str(c2.id), latest=True)
    assert remarked['is_latest'] is True
    assert Checkpoint.objects.filter(job_id=job.id, is_latest=True).count() == 1
    assert F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=c2.id, event_type='training.checkpoint.marked',
    ).count() == 2


@pytest.mark.django_db(transaction=True)
def test_delete_artifact_soft_deletes_and_removes_checkpoint():
    """验证产物软删除：任务产出物拒绝单独删除，用户上传产物可注销并级联移除检查点。"""
    from training_core_test_security import bootstrap_plain_user, grant_permissions
    from backend import _get_plugin
    owner, _ = bootstrap_plain_user('checkpoint-delete-owner')
    grant_permissions(owner, ('plugin.training-core.artifact.delete', 'plugin.training-core.job.delete'))
    F.bind_declared_data_context(_get_plugin(), final_user_id=owner.id)
    _, _, _, job = _submitted_job(user_id=owner.id)
    artifact = F.make_artifact(job=job, created_by_user_id=owner.id)
    F.make_checkpoint(artifact=artifact, step=1, is_latest=True)
    from backend.services import artifacts
    from backend.exceptions import Conflict

    with pytest.raises(Conflict, match='任务产出物随任务删除'):
        artifacts.delete_artifact(F.actor(owner.id), str(artifact.id))
    artifact.refresh_from_db()
    assert artifact.deleted is False
    assert F.get_model('Checkpoint').objects.filter(artifact_id=artifact.id).count() == 1
    # 仅独立登记的用户产物允许注销。
    artifact.source = 'user'
    artifact.save(update_fields=['source'])

    deleted = artifacts.delete_artifact(F.actor(owner.id), str(artifact.id))
    assert deleted['deleted'] is True
    artifact.refresh_from_db()
    assert artifact.deleted is True
    assert F.get_model('Checkpoint').objects.filter(artifact_id=artifact.id).count() == 0


@pytest.mark.django_db(transaction=True)
def test_artifact_download_url_uses_presigned_get_and_bounds_expiry(monkeypatch):
    """验证产物下载走预签名 GET 且有效期受限，超限被拒绝。"""
    _, _, _, job = _submitted_job(user_id=710)
    artifact = F.make_artifact(job=job, object_key=f'checkpoints/{job.id}/step-download.pt', created_by_user_id=710)
    from backend.exceptions import ValidationError
    from backend.services import artifacts

    calls = []

    class _Storage:
        """产物存储桩：仅允许探测与预签名下载。"""

        def head(self, key: str):
            """返回对象探测结果，未知对象返回 None。"""
            return {'key': key} if key == artifact.object_key else None

        def presigned_get(self, key: str, *, expires_seconds: int):
            """记录调用并返回预签名下载地址。"""
            calls.append((key, expires_seconds))
            return f'https://s3.test/{key}?expires={expires_seconds}'

    monkeypatch.setattr(artifacts, '_artifact_storage', lambda: _Storage())

    payload = artifacts.get_artifact_download_url(F.actor(710), str(artifact.id), expires_seconds=300)

    assert payload['artifact']['id'] == str(artifact.id)
    assert payload['download_url'].endswith('expires=300')
    assert calls == [(f'checkpoints/{job.id}/step-download.pt', 300)]

    with pytest.raises(ValidationError):
        artifacts.get_artifact_download_url(F.actor(710), str(artifact.id), expires_seconds=30)


@pytest.mark.django_db(transaction=True)
def test_cleanup_latest_only_deletes_non_latest_checkpoint_artifact(monkeypatch):
    """验证 latest_only 保留策略只清理非最新检查点产物，最新与用户产物受保护。"""
    _, _, _, job = _submitted_job(user_id=711)
    old_artifact = F.make_artifact(
        job=job,
        object_key=f'checkpoints/{job.id}/old.pt',
        created_by_user_id=711,
    )
    latest_artifact = F.make_artifact(
        job=job,
        object_key=f'checkpoints/{job.id}/latest.pt',
        created_by_user_id=711,
    )
    old_checkpoint = F.make_checkpoint(artifact=old_artifact, step=1, retention_policy='latest_only')
    latest_checkpoint = F.make_checkpoint(
        artifact=latest_artifact,
        step=2,
        is_latest=True,
        retention_policy='latest_only',
    )
    from backend.services import artifacts

    deleted_keys = []
    monkeypatch.setattr(artifacts, '_delete_object_after_commit', lambda key: deleted_keys.append(key))

    protected = artifacts.cleanup_artifact_retention(limit=10)
    assert protected['deleted'] == 0
    assert protected['candidates'] == 1
    assert deleted_keys == []
    old_artifact.refresh_from_db()
    assert old_artifact.deleted is False
    old_artifact.source = 'user'
    old_artifact.save(update_fields=['source'])
    result = artifacts.cleanup_artifact_retention(limit=10)

    assert result['deleted'] == 1
    assert result['candidates'] == 1
    old_artifact.refresh_from_db()
    latest_artifact.refresh_from_db()
    assert old_artifact.deleted is True
    assert latest_artifact.deleted is False
    assert deleted_keys == [f'checkpoints/{job.id}/old.pt']
    Checkpoint = F.get_model('Checkpoint')
    assert not Checkpoint.objects.filter(id=old_checkpoint.id).exists()
    assert Checkpoint.objects.filter(id=latest_checkpoint.id).exists()
    event = F.get_model('JobOutboxEvent').objects.get(
        event_type='training.artifact.deleted',
        aggregate_id=old_artifact.id,
    )
    assert event.payload_json['reason'] == 'retention_latest_only'


@pytest.mark.django_db(transaction=True)
def test_cleanup_ttl_uses_artifact_metadata_and_supports_dry_run(monkeypatch):
    """验证 TTL 保留策略按元数据过期清理且支持 dry_run 预演。"""
    _, _, _, job = _submitted_job(user_id=712)
    old_artifact = F.make_artifact(
        job=job,
        object_key=f'checkpoints/{job.id}/ttl-old.pt',
        created_by_user_id=712,
        metadata={'retention_ttl_days': 1},
    )
    fresh_artifact = F.make_artifact(
        job=job,
        object_key=f'checkpoints/{job.id}/ttl-fresh.pt',
        created_by_user_id=712,
        metadata={'retention_ttl_days': 1},
    )
    old_checkpoint = F.make_checkpoint(artifact=old_artifact, step=1, retention_policy='ttl')
    F.make_checkpoint(artifact=fresh_artifact, step=2, retention_policy='ttl')
    Checkpoint = F.get_model('Checkpoint')
    Checkpoint.objects.filter(id=old_checkpoint.id).update(created_at=dj_timezone.now() - timedelta(days=2))

    from backend.services import artifacts

    deleted_keys = []
    monkeypatch.setattr(artifacts, '_delete_object_after_commit', lambda key: deleted_keys.append(key))

    dry = artifacts.cleanup_artifact_retention(limit=10, dry_run=True)
    assert dry['deleted'] == 0
    assert dry['candidates'] == 1
    old_artifact.refresh_from_db()
    assert old_artifact.deleted is False

    protected = artifacts.cleanup_artifact_retention(limit=10)
    assert protected['deleted'] == 0
    assert protected['candidates'] == 1
    assert deleted_keys == []
    old_artifact.source = 'user'
    old_artifact.save(update_fields=['source'])
    result = artifacts.cleanup_artifact_retention(limit=10)
    assert result['deleted'] == 1
    old_artifact.refresh_from_db()
    fresh_artifact.refresh_from_db()
    assert old_artifact.deleted is True
    assert fresh_artifact.deleted is False
    assert deleted_keys == [f'checkpoints/{job.id}/ttl-old.pt']


@pytest.mark.django_db(transaction=True)
def test_cleanup_artifacts_handler_rejects_unknown_fields():
    """验证清理处理器拒绝未知字段与非法类型。"""
    from backend.services import artifacts

    result = artifacts.cleanup_artifacts_handler({'limit': 10, 'surprise': True})

    assert result['reason'] == 'unknown_fields'
    assert result['fields'] == ['surprise']

    invalid = artifacts.cleanup_artifacts_handler({'dry_run': 'false'})
    assert invalid['reason'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_resume_checkpoint_must_exist_and_match_project():
    """验证断点续训检查点必须属于源作业所在项目，跨项目被 IDOR 拒绝。"""
    _, _, _, source_job = _submitted_job(user_id=704)
    other_project, _, _, other_job = _submitted_job(user_id=705)
    other_artifact = F.make_artifact(job=other_job, object_key=f'checkpoints/{other_job.id}/step-1.pt', created_by_user_id=705)
    other_checkpoint = F.make_checkpoint(artifact=other_artifact, step=1)

    from backend.exceptions import IDORError
    from backend.services.submission import clone_job

    F.add_member(other_project.id, 704, role='developer')
    with pytest.raises(IDORError):
        clone_job(F.actor(704), str(source_job.id), resume_checkpoint_id=str(other_checkpoint.id))


@pytest.mark.django_db(transaction=True)
def test_model_version_and_evaluation_registration():
    """验证注册模型版本与离线评估并可查询。"""
    _, _, _, job = _submitted_job(user_id=706)
    artifact = F.make_artifact(job=job, artifact_type='model', object_key=f'models/{job.id}/model.bin', created_by_user_id=706)
    from backend.services import artifacts

    model = artifacts.register_model_version(
        F.actor(706),
        str(job.id),
        artifact_id=str(artifact.id),
        version_name='baseline-v1',
        metrics={'accuracy': 0.91},
    )
    assert model['version_name'] == 'baseline-v1'
    evaluation = artifacts.register_evaluation(
        F.actor(706),
        model['id'],
        evaluator='offline-eval',
        dataset_version_id=None,
        metrics={'accuracy': 0.92},
    )
    assert evaluation['metrics']['accuracy'] == 0.92
    assert artifacts.list_evaluations(F.actor(706), model['id'])[0]['id'] == evaluation['id']


@pytest.mark.django_db(transaction=True)
def test_artifact_object_key_rejects_path_traversal():
    """验证产物 object_key 拒绝路径穿越。"""
    _, _, _, job = _submitted_job(user_id=707)
    from backend.exceptions import ValidationError
    from backend.services import artifacts

    with pytest.raises(ValidationError):
        artifacts.register_artifact(
            F.actor(707),
            str(job.id),
            artifact_type='checkpoint',
            name='bad',
            object_key='../secrets/token',
        )


@pytest.mark.django_db(transaction=True)
def test_runner_artifact_ready_registers_log_artifact_idempotently():
    """验证 runner 日志产物就绪事件幂等登记为 log 产物。"""
    _, _, _, job = _submitted_job(user_id=708)
    from src.plugin_sdk.events import PluginEvent
    from backend.services import artifacts

    event = PluginEvent(
        name='runner.exec.artifact_ready',
        source_plugin='training-runner-docker',
        data={
            'handle_id': 'exec-1',
            'job_id': str(job.id),
            'kind': 'log/stdout',
            's3_key': f'jobs/{job.id}/logs/stdout/0.bin',
            'size': 4096,
            'offset': 0,
            'ts': 1710000000000,
        },
    )

    first = artifacts.register_runner_artifact_ready(event)
    second = artifacts.register_runner_artifact_ready(event)

    assert first['registered'] is True
    assert second['registered'] is True
    TrainingArtifact = F.get_model('TrainingArtifact')
    assert TrainingArtifact.objects.filter(job_id=job.id, object_key=f'jobs/{job.id}/logs/stdout/0.bin').count() == 1
    row = TrainingArtifact.objects.get(job_id=job.id)
    assert row.artifact_type == 'log'
    assert row.source == 'runner'
    assert row.created_by_plugin == 'training-runner-docker'
    assert row.metadata_json['kind'] == 'log/stdout'


@pytest.mark.django_db(transaction=True)
def test_runner_artifact_ready_registers_checkpoint_and_strips_plugin_prefix():
    """验证 runner 检查点就绪事件登记并剥离插件路径前缀。"""
    _, _, _, job = _submitted_job(user_id=709)
    from backend.services import artifacts

    result = artifacts.register_runner_artifact_ready({
        'source_plugin': 'training-runner-venv',
        'data': {
            'handle_id': 'exec-2',
            'job_id': str(job.id),
            'kind': 'checkpoint',
            'object_key': f'plugin/training-core/checkpoints/{job.id}/step-9.pt',
            'size_bytes': 1234,
            'sha256': 'd' * 64,
            'step': 9,
            'metric_name': 'accuracy',
            'metric_value': '0.88',
            'is_best': True,
        },
    })

    assert result['registered'] is True
    artifact = result['artifact']
    assert artifact['object_key'] == f'checkpoints/{job.id}/step-9.pt'
    assert artifact['checkpoint']['step'] == 9
    assert artifact['checkpoint']['is_best'] is True


@pytest.mark.django_db(transaction=True)
def test_tensorboard_artifact_registers_event_file_for_ingest(monkeypatch):
    """TensorBoard 产出物登记后必须立即进入统一解析队列。"""
    project, exp, _, job = _submitted_job(user_id=710)
    import backend
    from backend.services import artifacts, tracking

    class _Plugin:
        def host_storage_read(self, _key, *, max_bytes=None):
            return b""

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_Plugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)

    run = tracking.start_run(
        F.actor(710),
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='tensorboard-artifact-run',
    )
    object_key = f'artifacts/{project.id}/{job.id}/{run["id"]}/events.out.tfevents.1.host.0'

    artifact = artifacts.register_artifact(
        F.actor(710),
        str(job.id),
        artifact_type='tensorboard',
        name='events.out.tfevents.1.host.0',
        object_key=object_key,
        size_bytes=328,
        sha256='e' * 64,
        source='sdk',
        metadata={
            'run_id': run['id'],
            'node_uuid': 'node-a',
            'rank': 1,
        },
    )

    TensorBoardEventFile = F.get_model('TensorBoardEventFile')
    event_file = TensorBoardEventFile.objects.get(job_id=job.id, object_key=object_key)
    assert artifact['artifact_type'] == 'tensorboard'
    assert str(event_file.run_id) == run['id']
    assert event_file.node_uuid == 'node-a'
    assert event_file.rank == 1
    assert event_file.size_bytes == 328
    assert event_file.sha256 == 'e' * 64
    assert event_file.status == 'pending'


@pytest.mark.django_db(transaction=True)
def test_tensorboard_event_file_failure_rolls_back_artifact_and_outbox(monkeypatch):
    """验证事件文件写入失败时产物登记与 outbox 事件整体回滚。"""
    _, _, _, job = _submitted_job(user_id=713)
    from src.apps.plugin.core.data_repository import PluginDataRepository
    from backend.services import artifacts

    original_create = PluginDataRepository._create

    def fail_event_file_create(repository, grant, request):
        """桩：TensorBoardEventFile 创建时注入失败。"""
        if grant.name == 'TensorBoardEventFile':
            raise RuntimeError('event file write failed')
        return original_create(repository, grant, request)

    monkeypatch.setattr(PluginDataRepository, '_create', fail_event_file_create)
    object_key = f'artifacts/{job.project_id}/{job.id}/events.out.tfevents.rollback'

    with pytest.raises(RuntimeError, match='event file write failed'):
        artifacts.register_artifact(
            F.actor(713), str(job.id), artifact_type='tensorboard',
            name='events.out.tfevents.rollback', object_key=object_key,
            size_bytes=128, sha256='f' * 64, source='sdk', metadata={},
        )

    assert not F.get_model('TrainingArtifact').objects.filter(
        job_id=job.id, object_key=object_key,
    ).exists()
    assert not F.get_model('TensorBoardEventFile').objects.filter(
        job_id=job.id, object_key=object_key,
    ).exists()
    assert not F.get_model('JobOutboxEvent').objects.filter(
        event_type='training.artifact.registered',
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_runner_artifact_inputs_resolves_venv_code_snapshot_as_service_actor(monkeypatch):
    """venv Runner 取代码归档时必须按受权 service actor 放行。

    回归背景：Runner 没有最终用户身份，构造的是 ``user_id=0`` 的
    ``ActorContext``。若漏标 ``_is_service``，``_require_member`` 会把 0 当成
    非法用户直接抛 ValueError，venv 任务派发永远失败在准备阶段。
    """
    import uuid as uuid_mod

    F.make_user_pool(user_id=7301, total=None)
    project = F.make_project(owner_user_id=7301, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=7301)
    env_version = F.make_env_preset_version(
        project_id=project.id, created_by_id=7301, kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'six==1.16.0',
              'venv_archive_url': 'https://example.test/venv.tar.gz'},
    )
    CodeSnapshot = F.get_model('CodeSnapshot')
    snapshot = CodeSnapshot.objects.create(
        id=uuid_mod.uuid4(),
        project_id=project.id,
        repository_id=None,
        upload_package_id=None,
        source_kind='upload',
        commit_sha='',
        content_hash='c' * 64,
        object_key=f'code-snapshots/{project.id}/source.tar.gz',
        size_bytes=1024,
        branch='',
        ref='source.tar.gz',
        archive_format='tar.gz',
        status='ready',
        error_message='',
        created_by_id=7301,
    )
    from dataclasses import replace as dc_replace

    spec = dc_replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=env_version.id,
        ),
        code_snapshot_id=str(snapshot.id),
        repro_bundle_input={'artifact_outputs': []},
    )
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(7301), spec)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    # 模拟调度器已写入派发绑定，Runner 才能通过 _runner_job 校验。
    handle = f'dispatch-{uuid_mod.uuid4().hex}'
    node_uuid = str(uuid_mod.uuid4())
    TrainingJob.objects.filter(id=job.id).update(
        runner_kind='venv', runner_exec_handle=handle,
        assigned_node_uuids_json=[node_uuid], state='allocating',
    )

    from backend.services import artifact_delivery

    class _Storage:
        """存储桩：返回预签名下载地址。"""

        def presigned_get(self, key: str, *, expires_seconds: int, absolute: bool = False):
            """返回预签名 URL。"""
            return f'https://s3.test/{key}?expires={expires_seconds}'

    class _Plugin:
        """插件桩：转发存储预签名调用。"""

        def host_storage_presigned_get(self, key: str, **kwargs):
            """返回预签名 URL。"""
            return f'https://s3.test/{key}'

    import backend

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_Plugin()))
    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(artifact_delivery, '_artifact_storage', lambda: _Storage())
    # caller_required 装饰器读的是 _auth 模块内的同名函数，两处都要替换。
    from backend.services import _auth

    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'training-runner-venv')
    monkeypatch.setattr(artifact_delivery, '_current_caller_plugin_id', lambda: 'training-runner-venv')

    payload = artifact_delivery.api_runner_artifact_inputs(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    assert payload['files'] == []
    assert payload['code_repo_ref']['snapshot_id'] == str(snapshot.id)
    assert payload['code_repo_ref']['object_key'] == snapshot.object_key
    assert payload['code_repo_ref']['presigned_url'].startswith('https://s3.test/')
