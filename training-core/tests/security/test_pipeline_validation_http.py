"""流水线校验与创建/更新接口的权限门、载荷校验与零副作用测试。"""

from __future__ import annotations

import uuid
import importlib
from types import SimpleNamespace

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, post_json


@pytest.fixture(autouse=True)
def _bind_declared_data_runtime(monkeypatch):
    """把两套后端模块的插件入口替换为暴露声明数据 ctx 的假插件。"""
    canonical = importlib.import_module('plugins.training-core.backend')
    backend = importlib.import_module('backend')
    live = canonical._get_plugin() or backend._get_plugin()
    declared = F.bind_declared_data_context(F.bind_sdk_context(F.DeclaredWorkerPlugin()))

    class DeclaredDataPorts:
        """把声明数据 ctx 与真实插件其余能力组合在一起的适配器。"""

        ctx = SimpleNamespace(data=declared.ctx.data)
        context = ctx

        def __getattr__(self, name):
            """未覆写的属性一律转发给真实插件实例。"""
            return getattr(live, name)

    plugin = DeclaredDataPorts()
    monkeypatch.setattr(canonical, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)


def _setup():
    """准备两个项目、对应流水线与三类权限层级的用户。

    Returns:
        (测试客户端, 管理员令牌, 只读令牌, 无权限令牌, 流水线 ID 列表) 五元组。
    """
    admin, admin_token = bootstrap_super_admin('pipeline-validation-http-admin')
    reader, reader_token = bootstrap_plain_user('pipeline-validation-http-reader')
    denied, denied_token = bootstrap_plain_user('pipeline-validation-http-denied')
    grant_permissions(reader, ('plugin.training-core.pipeline.read',))
    client = Client(raise_request_exception=False)
    pipelines = []
    for suffix in ('a', 'b'):
        project = post_json(client, '/api/plugins/training-core/projects/create',
                            {'name': f'validation-http-{suffix}', 'pool_total_gpu_hours': 0}, token=admin_token)
        assert project.status_code == 201, project.content
        project_id = project.json()['data']['id']
        pipeline = post_json(client, f'/api/plugins/training-core/projects/{project_id}/pipelines/create',
                             {'name': 'Saved pipeline', 'steps': [{'step_key': 'train', 'name': 'Train'}], 'edges': []}, token=admin_token)
        assert pipeline.status_code == 201, pipeline.content
        pipelines.append(pipeline.json()['data']['pipeline_id'])
        if suffix == 'a':
            F.add_member(project_id, reader.id, role='viewer')
            F.add_member(project_id, denied.id, role='viewer')
    return client, admin_token, reader_token, denied_token, pipelines


def _snapshot():
    """采集流水线相关表的当前全量行，用于断言零副作用。

    Returns:
        以表名为键、行字典列表为值的快照映射。
    """
    return {
        name: list(F.get_model(name).objects.order_by('id').values())
        for name in ('Pipeline', 'PipelineStep', 'PipelineEdge', 'PipelineConditional', 'JobOutboxEvent', 'TrainingUnifiedTimelineEvent')
    }


@pytest.mark.django_db(transaction=True)
def test_pipeline_cross_project_denials_use_error_envelope_without_writes():
    """跨项目访问流水线读写与血缘端点统一返回 IDOR 错误信封且不产生写入。"""
    client, _, _, _, pipelines = _setup()
    attacker, token = bootstrap_plain_user('pipeline-cross-project-envelope')
    grant_permissions(attacker, ('plugin.training-core.pipeline.read', 'plugin.training-core.pipeline.write', 'plugin.training-core.pipeline.run'))
    pipeline_id = pipelines[0]
    project_id = str(F.get_model('Pipeline').objects.get(id=pipeline_id).project_id)
    base = '/api/plugins/training-core'
    before = _snapshot()
    for path in (f'{base}/projects/{project_id}/pipelines', f'{base}/pipelines/{pipeline_id}', f'{base}/pipelines/{pipeline_id}/lineage'):
        response = client.get(path, HTTP_AUTHORIZATION=f'Bearer {token}')
        assert response.status_code == 403, response.content
        assert response.json()['status'] == 0
        assert response.json()['code'] == 'training.idor'
        assert 'data' not in response.json()
    for path in (f'{base}/projects/{project_id}/pipelines/create', f'{base}/pipelines/{pipeline_id}/update', f'{base}/pipelines/{pipeline_id}/delete', f'{base}/pipelines/{pipeline_id}/run'):
        response = post_json(client, path, {}, token=token)
        assert response.status_code == 403, response.content
        assert response.json()['status'] == 0
        assert response.json()['code'] == 'training.idor'
    assert _snapshot() == before


@pytest.mark.django_db(transaction=True)
def test_pipeline_validation_roles_scope_and_no_persistence():
    """校验接口区分管理员与只读权限、拒绝跨项目 ID，且不落库。"""
    client, admin, reader, denied, pipelines = _setup()
    path = f'/api/plugins/training-core/pipelines/{pipelines[0]}/validate'
    before = _snapshot()
    draft = {'name': 'Unsaved draft', 'steps': [], 'edges': []}
    for token in (admin, reader, reader):
        response = post_json(client, path, draft, token=token)
        assert response.status_code == 200, response.content
        body = response.json()
        assert body['status'] == 1
        assert body['data']['pipeline_id'] == pipelines[0]
        assert body['data']['is_valid'] is False
        assert body['data']['ready_to_run'] is False
        assert body['data']['errors'] == [{'code': 'no_steps'}]
    saved = post_json(client, path, {}, token=reader)
    assert saved.status_code == 200, saved.content
    assert saved.json()['data']['step_count'] == 1
    assert saved.json()['data']['is_valid'] is True
    assert saved.json()['data']['ready_to_run'] is False
    assert saved.json()['data']['warnings'][0]['code'] == 'step_incomplete'
    for token, resource, expected in (
        (denied, pipelines[0], 403),
        (reader, pipelines[1], 403),
        (reader, str(uuid.uuid4()), 404),
    ):
        response = post_json(client, f'/api/plugins/training-core/pipelines/{resource}/validate', {}, token=token)
        assert response.status_code == expected, response.content
        assert response.json()['status'] == 0
        assert 'pipeline_id' not in response.json().get('data', {})
    assert _snapshot() == before


@pytest.mark.django_db(transaction=True)
def test_pipeline_validation_rejects_malformed_drafts_without_writes():
    """畸形的名称、步骤、边与未知字段一律 400 且不产生写入。"""
    client, admin, _, _, pipelines = _setup()
    path = f'/api/plugins/training-core/pipelines/{pipelines[0]}/validate'
    before = _snapshot()
    for payload in (
        {'name': 3}, {'description': []}, {'name': ''}, {'name': 'x' * 201},
        {'description': 'x' * 5001}, {'name': None}, {'steps': None}, {'edges': None},
        {'steps': 'train'}, {'edges': {}}, {'unexpected': True},
        {'edges': [{'from_step_key': 'train', 'to_step_key': 3}]},
        {'edges': [{'from_step_key': 'train', 'to_step_key': 'next', 'unexpected': True}]},
        {'steps': [{'step_key': 'train', 'unexpected': True}]},
        {'steps': [{'step_key': 'train', 'retry_limit': -1}]},
    ):
        response = post_json(client, path, payload, token=admin)
        assert response.status_code == 400, (payload, response.status_code, response.content)
        assert response.json()['status'] == 0
        assert response.json()['code'].startswith('training.')
    assert _snapshot() == before


@pytest.mark.django_db(transaction=True)
def test_pipeline_artifact_bindings_validate_without_saving_or_dispatching():
    """产物绑定校验依赖关系与路径安全，全程不落库、不派发任务。"""
    client, admin, reader, denied, pipelines = _setup()
    base = f'/api/plugins/training-core/pipelines/{pipelines[0]}'
    validate = f'{base}/validate'
    before = _snapshot()
    jobs_before = F.get_model('TrainingJob').objects.count()
    runs_before = F.get_model('PipelineRun').objects.count()
    spec = {
        'env_preset_version_id': str(uuid.uuid4()),
        'entrypoint': 'python run.py', 'gpu_request': {'count': 1, 'vendor': 'nvidia'},
    }
    output = {'name': 'best-weights', 'path': 'weights/best.pt', 'type': 'model'}
    binding = {'from_step_key': 'train', 'output_name': 'best-weights', 'path': 'weights/best.pt'}

    def draft(*, inputs=(binding,), outputs=(output,), dependency=True):
        """构造含两个步骤与可选依赖边的流水线草稿。"""
        return {
            'steps': [
                {'step_key': 'train', 'job_spec_json': {**spec, 'outputs': list(outputs)}},
                {'step_key': 'evaluate', 'job_spec_json': {**spec, 'inputs': list(inputs)}},
            ],
            'edges': [{'from_step_key': 'train', 'to_step_key': 'evaluate'}] if dependency else [],
        }

    for token in (admin, reader):
        response = post_json(client, validate, draft(), token=token)
        assert response.status_code == 200, response.content
        data = response.json()['data']
        assert data['is_valid'] is True
        assert data['ready_to_run'] is True
        assert data['warnings'] == []

    for payload, code in (
        (draft(dependency=False), 'artifact_source_not_dependency'),
        (draft(inputs=({**binding, 'from_step_key': 'evaluate'},)), 'artifact_source_not_dependency'),
        (draft(inputs=({**binding, 'from_step_key': 'unknown'},)), 'artifact_source_not_dependency'),
        (draft(outputs=()), 'artifact_output_not_declared'),
    ):
        response = post_json(client, validate, payload, token=reader)
        assert response.status_code == 200, response.content
        assert response.json()['data']['errors'] == [{
            'code': code, 'step_key': 'evaluate',
            'from_step_key': payload['steps'][1]['job_spec_json']['inputs'][0]['from_step_key'],
            'output_name': 'best-weights',
        }]

    for payload in (
        draft(outputs=({'name': 'only-name'},)),
        draft(outputs=({**output, 'required': 'true'},)),
        draft(outputs=({**output, 'type': 'unknown'},)),
        draft(outputs=({**output, 'object_key': 'artifacts/foreign'},)),
        draft(outputs=(output, {**output, 'path': 'other.pt'})),
        draft(outputs=(output,) * 65),
        draft(inputs=({**binding, 'artifact_id': str(uuid.uuid4())},)),
        draft(inputs=(binding, binding)),
        draft(inputs=(binding, {**binding, 'path': 'weights'})),
        *(draft(outputs=({**output, 'path': path},))
          for path in ('../best.pt', '/best.pt', 'weights/*.pt', 'weights//best.pt', 'C:\\best.pt')),
    ):
        response = post_json(client, validate, payload, token=admin)
        assert response.status_code == 400, (payload, response.content)
        assert response.json()['status'] == 0
        assert response.json()['code'].startswith('training.')

    for path, token in ((validate, denied), (f'/api/plugins/training-core/pipelines/{pipelines[1]}/validate', reader)):
        response = post_json(client, path, draft(), token=token)
        assert response.status_code == 403, response.content

    update = post_json(client, f'{base}/update', draft(dependency=False), token=admin)
    assert update.status_code == 400, update.content
    assert _snapshot() == before
    assert F.get_model('TrainingJob').objects.count() == jobs_before
    assert F.get_model('PipelineRun').objects.count() == runs_before


@pytest.mark.django_db(transaction=True)
def test_pipeline_create_update_reject_malformed_payloads_without_writes():
    """流水线创建与更新的畸形载荷一律 400 且不产生写入。"""
    client, admin, _, _, pipelines = _setup()
    project = post_json(client, '/api/plugins/training-core/projects/create',
                        {'name': 'validation-http-create', 'pool_total_gpu_hours': 0}, token=admin)
    assert project.status_code == 201, project.content
    project_id = project.json()['data']['id']
    before = _snapshot()
    create_path = f'/api/plugins/training-core/projects/{project_id}/pipelines/create'
    update_path = f'/api/plugins/training-core/pipelines/{pipelines[0]}/update'
    for path, payload in (
        (create_path, {'name': 3, 'steps': []}),
        (create_path, {'name': '', 'steps': []}),
        (create_path, {'name': 'ok', 'steps': 'train'}),
        (create_path, {'name': 'ok', 'steps': [{'step_key': 'train', 'retry_limit': -1}]}),
        (create_path, {'name': 'ok', 'steps': [{'step_key': 3}]}),
        (update_path, {'name': 3}),
        (update_path, {'steps': None}),
        (update_path, {'edges': [{'from_step_key': 1, 'to_step_key': 'x'}]}),
        (update_path, {'name': 'x' * 201}),
    ):
        response = post_json(client, path, payload, token=admin)
        assert response.status_code == 400, (path, payload, response.status_code, response.content)
        assert response.json()['status'] == 0
        assert response.json()['code'].startswith('training.')
    assert _snapshot() == before


@pytest.mark.django_db(transaction=True)
def test_conditional_edge_priority_type_errors_return_400():
    """条件边的优先级只接受整数，字符串、None 与布尔一律 400。"""
    client, admin, _, _, pipelines = _setup()
    pipeline_id = pipelines[0]
    update = post_json(client, f'/api/plugins/training-core/pipelines/{pipeline_id}/update',
                       {'steps': [{'step_key': 'train', 'name': 'Train'}, {'step_key': 'evaluate', 'name': 'Evaluate'}],
                        'edges': [{'from_step_key': 'train', 'to_step_key': 'evaluate'}]}, token=admin)
    assert update.status_code == 200, update.content
    detail = client.get(f'/api/plugins/training-core/pipelines/{pipeline_id}', HTTP_AUTHORIZATION=f'Bearer {admin}')
    assert detail.status_code == 200, detail.content
    step_ids = {step['step_key']: step['step_id'] for step in detail.json()['data']['steps']}
    path = f'/api/plugins/training-core/pipelines/{pipeline_id}/conditionals/set'
    before = _snapshot()
    for payload in (
        {'from_step_id': step_ids['train'], 'to_step_id': step_ids['evaluate'], 'priority': 'high'},
        {'from_step_id': step_ids['train'], 'to_step_id': step_ids['evaluate'], 'priority': None},
        {'from_step_id': step_ids['train'], 'to_step_id': step_ids['evaluate'], 'priority': True},
    ):
        response = post_json(client, path, payload, token=admin)
        assert response.status_code == 400, (payload, response.status_code, response.content)
        assert response.json()['status'] == 0
        assert response.json()['code'] == 'training.validation_error'
    assert _snapshot() == before
