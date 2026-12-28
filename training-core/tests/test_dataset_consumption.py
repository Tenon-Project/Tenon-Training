"""数据集消费档案：注册/更新、提交侧命令绑定与调度器投影安全。"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_data_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


def test_manifest_declares_consumption_profile_model_route_and_plugin_apis():
    """验证 manifest 声明消费档案模型、路由与插件 API。"""
    from training_core_manifest_utils import effective_manifest

    manifest = effective_manifest()
    model_names = {item['name'] for item in manifest.get('database_models') or []}
    api_names = {item['name'] for item in manifest.get('plugin_apis') or []}
    route_paths = {item['path'] for item in manifest.get('api_routes') or []}

    assert 'DatasetConsumptionProfile' in model_names
    assert {
        'training.dataset.consumption.register',
        'training.dataset.consumption.list',
    } <= api_names
    assert 'datasets/<uuid:dataset_id>/versions/<uuid:version_id>/consumption-profiles' in route_paths


def _profile_payload(version, **overrides):
    """构造消费档案注册请求体（可用 overrides 覆盖字段）。"""
    payload = {
        'dataset_version_id': str(version.id),
        'provider_plugin_id': 'sample-dataset-provider',
        'template_id': 'object-detection-v1',
        'display_name': 'Object detection',
        'data_entry_path': './data.yaml',
        'entrypoint': 'yolo',
        'args': ['detect', 'train', 'data=/datasets/v1/data.yaml'],
        'environment_requirement': 'ultralytics',
        'validation_summary': {'valid': True, 'classes': 3},
    }
    payload.update(overrides)
    return payload


def _register(actor, version, **overrides):
    """以提供方插件身份注册消费档案并返回结果。"""
    from backend.services.dataset_consumption import api_dataset_register_consumption_profile

    payload = _profile_payload(version, **overrides)
    F.make_host_actor_user(actor.user_id)
    with F.sdk_call_context(caller_plugin_id=payload['provider_plugin_id'], actor_user_id=actor.user_id):
        return api_dataset_register_consumption_profile({'user_id': actor.user_id}, payload)


@pytest.mark.django_db(transaction=True)
def test_register_and_list_consumption_profile_normalizes_entry_path():
    """验证注册归一化 data_entry_path（去掉 ./ 前缀）且列表可查回。"""
    project = F.make_project(owner_user_id=901)
    version = F.make_dataset_version(project_id=project.id, created_by_id=901)

    created = _register(F.actor(901), version)

    assert created['dataset_version_id'] == str(version.id)
    assert created['provider_plugin_id'] == 'sample-dataset-provider'
    assert created['data_entry_path'] == 'data.yaml'
    assert created['args'] == ['detect', 'train', 'data=/datasets/v1/data.yaml']

    from backend.services.dataset_consumption import api_dataset_list_consumption_profiles

    with F.sdk_call_context(caller_plugin_id='sample-dataset-provider', actor_user_id=901):
        listed = api_dataset_list_consumption_profiles({'user_id': 901}, str(version.id))
    assert [item['id'] for item in listed] == [created['id']]


@pytest.mark.django_db(transaction=True)
def test_register_upserts_provider_template_for_dataset_version():
    """验证同提供方同模板重复注册为 upsert：同一档案被更新而非新建。"""
    project = F.make_project(owner_user_id=902)
    version = F.make_dataset_version(project_id=project.id, created_by_id=902)

    first = _register(F.actor(902), version)
    second = _register(
        F.actor(902),
        version,
        display_name='Updated profile',
        entrypoint='python',
        args=['train.py'],
        environment_requirement='',
    )

    assert second['id'] == first['id']
    assert second['display_name'] == 'Updated profile'
    assert second['entrypoint'] == 'python'
    assert second['args'] == ['train.py']


@pytest.mark.django_db(transaction=True)
def test_register_reports_stable_conflict_on_concurrent_insert(monkeypatch):
    """验证并发插入唯一冲突映射为稳定的 Conflict 错误。"""
    project = F.make_project(owner_user_id=906)
    version = F.make_dataset_version(project_id=project.id, created_by_id=906)

    from src.plugin_sdk.errors import PluginConflictError
    from backend.exceptions import Conflict
    from backend.services import dataset_consumption

    def raise_concurrent_conflict(_repository, _draft):
        """注入唯一约束冲突。"""
        raise PluginConflictError('unique collision')

    monkeypatch.setattr(
        dataset_consumption.DatasetConsumptionRepository,
        'register',
        raise_concurrent_conflict,
    )
    with pytest.raises(Conflict, match='并发注册冲突'):
        _register(F.actor(906), version)


@pytest.mark.django_db(transaction=True)
def test_submit_rejects_consumption_profile_without_any_dataset():
    """选了消费模板却没选数据集必须拒绝。

    放行会让任务带着空输入进入运行期，只能由训练脚本在容器里报错退出
    （E2E 实测：`dataset yaml not found; entries=[]` 然后 exit 2），
    用户看到的是「提交成功 + 正常状态流转 + 最终失败」。
    """
    user_id = 911
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(
        project_id=project.id, created_by_id=user_id,
    )
    version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    profile = _register(F.actor(user_id), version)
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=environment.id,
            dataset_version_ids=(),
        ),
        dataset_consumption_profile_id=profile['id'],
    )

    from backend.exceptions import ValidationError
    from backend.services.submission import SubmissionService

    with pytest.raises(ValidationError) as error:
        SubmissionService.submit(F.actor(user_id), spec)
    assert error.value.code == 'training.dataset_required'


@pytest.mark.django_db(transaction=True)
def test_submit_uses_profile_command_not_client_supplied_entrypoint():
    """验证提交使用档案命令而非客户端 entrypoint/args（防命令注入）。"""
    user_id = 903
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user_id,
        spec={'requirements_text': 'ultralytics==8.3.0\n'},
    )
    version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    profile = _register(F.actor(user_id), version)
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=environment.id,
            dataset_version_ids=(version.id,),
        ),
        dataset_consumption_profile_id=profile['id'],
        entrypoint='rm',
        args=('-rf', '/'),
    )

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(user_id), spec)
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.entrypoint == 'yolo'
    assert job.args_json == ['detect', 'train', 'data=/datasets/v1/data.yaml']


@pytest.mark.django_db(transaction=True)
def test_submit_appends_safe_training_options_without_overriding_profile_data():
    """验证追加安全训练选项时保留档案 data 参数，丢弃不安全位置参数。"""
    user_id = 908
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user_id,
        spec={'requirements_text': 'ultralytics==8.3.0\n'},
    )
    version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    profile = _register(F.actor(user_id), version)
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=environment.id,
            dataset_version_ids=(version.id,),
        ),
        dataset_consumption_profile_id=profile['id'],
        entrypoint='ignored-client-entrypoint',
        args=(
            'model=yolov8n.yaml',
            'epochs=1',
            'device=cpu',
            'data=/tmp/client-controlled.yaml',
            '--unsafe-positional',
        ),
    )

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(user_id), spec)
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.entrypoint == 'yolo'
    assert job.args_json == [
        'detect',
        'train',
        'data=/datasets/v1/data.yaml',
        'model=yolov8n.yaml',
        'epochs=1',
        'device=cpu',
    ]


@pytest.mark.django_db(transaction=True)
def test_scheduler_job_get_returns_presigned_dataset_files_without_storage_keys(monkeypatch):
    """验证调度器投影返回数据集文件的预签名 URL，不透出 object_key。"""
    user_id = 907
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    blob_hash = 'e' * 64
    F.get_model('DatasetFile').objects.create(
        id=uuid.uuid4(),
        version_id=version.id,
        path='data.yaml',
        blob_hash=blob_hash,
        size_bytes=42,
        mime_type='application/yaml',
        is_symlink=False,
        link_target='',
    )
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=experiment.id,
        env_version_id=environment.id,
        dataset_version_ids=(version.id,),
    )

    from backend.services.submission import SubmissionService

    submitted = SubmissionService.submit(F.actor(user_id), spec)
    storage_plugin = F.bind_declared_data_context(
        F.bind_sdk_context(SimpleNamespace())
    )
    def presign_for_node(key: str, *, expires_seconds: int, absolute: bool) -> str:
        """验证调度器拿到远端节点可用的下载地址。"""
        assert absolute
        return f'https://objects.invalid/{key}?ttl={expires_seconds}'

    storage_plugin.host_storage_presigned_get = presign_for_node
    import backend
    monkeypatch.setattr(backend, '_get_plugin', lambda: storage_plugin)

    from backend.services.job_query import api_job_get

    with F.sdk_call_context(caller_plugin_id='training-scheduler'):
        payload = api_job_get(
            {
                'user_id': 0,
                'service_caller_plugin_id': 'training-scheduler',
            },
            submitted.job_id,
        )

    assert payload['dataset_version_refs'] == [{
        'version_id': str(version.id),
        'content_hash': version.content_hash,
        'files': [{
            'path': 'data.yaml',
            'sha256': blob_hash,
            'size_bytes': 42,
            'presigned_url': f'https://objects.invalid/cas/{blob_hash[:2]}/{blob_hash}?ttl=600',
        }],
    }]
    assert 'object_key' not in repr(payload['dataset_version_refs'])


@pytest.mark.django_db(transaction=True)
def test_submit_rejects_profile_not_bound_to_selected_dataset_version():
    """验证消费档案未绑定所选数据集版本时被 IDORError 拒绝。"""
    user_id = 904
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user_id,
        spec={'requirements_text': 'ultralytics\n'},
    )
    selected_version = F.make_dataset_version(project_id=project.id, created_by_id=user_id, content_hash='b' * 64)
    other_version = F.make_dataset_version(project_id=project.id, created_by_id=user_id, content_hash='c' * 64)
    profile = _register(F.actor(user_id), other_version)
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=environment.id,
            dataset_version_ids=(selected_version.id,),
        ),
        dataset_consumption_profile_id=profile['id'],
    )

    from backend.exceptions import IDORError
    from backend.services.submission import SubmissionService

    with pytest.raises(IDORError):
        SubmissionService.submit(F.actor(user_id), spec)


@pytest.mark.django_db(transaction=True)
def test_submit_rejects_incompatible_environment_before_job_creation():
    """验证环境依赖不满足时在创建作业前拒绝（environment_incompatible）。"""
    user_id = 905
    F.make_user_pool(user_id=user_id, total='100')
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    environment = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user_id,
        spec={'requirements_text': 'torch==2.5.0\n'},
    )
    version = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    profile = _register(F.actor(user_id), version)
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=environment.id,
            dataset_version_ids=(version.id,),
        ),
        dataset_consumption_profile_id=profile['id'],
    )

    from backend.exceptions import ValidationError
    from backend.services.submission import SubmissionService

    with pytest.raises(ValidationError) as exc_info:
        SubmissionService.submit(F.actor(user_id), spec)
    assert exc_info.value.code == 'training.environment_incompatible'
    assert F.get_model('TrainingJob').objects.count() == 0
