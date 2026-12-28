"""流水线 CRUD、Manifest、前端冒烟测试。

测试 list/update/delete 服务和流水线的 manifest + 前端声明。
"""
import json
from pathlib import Path

import pytest

from training_core_test_factories import (
    actor,
    bind_declared_worker_plugin,
    get_model,
    make_dispatch_ready_project,
)
from training_core_manifest_utils import effective_manifest


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    bind_declared_worker_plugin(monkeypatch)


def _spec(env) -> dict:
    """可真实派发的步骤 job spec（含环境版本引用）。"""
    return {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}


class TestPhaseHManifest:
    """流水线 manifest 声明测试。"""

    @pytest.fixture(scope='class')
    @classmethod
    def manifest(cls):
        """整个类共享一份生效后的插件 manifest。

        Returns:
            dict: 聚合了路由、权限、模型、调度任务与前端声明的 manifest。
        """
        return effective_manifest()

    def test_phase_h_routes_declared(self, manifest):
        """流水线路由应在 manifest 中声明。"""
        all_routes = {
            (item.get('path', ''), tuple(item.get('methods') or ()))
            for item in manifest.get('api_routes') or []
        }
        expected = {
            ('pipelines/<uuid:pipeline_id>/update', ('POST',)),
            ('pipelines/<uuid:pipeline_id>/validate', ('POST',)),
            ('pipelines/<uuid:pipeline_id>/delete', ('POST',)),
            ('projects/<uuid:project_id>/pipeline-runs', ('GET',)),
            ('pipelines/<uuid:pipeline_id>/lineage', ('GET',)),
            ('pipelines/<uuid:pipeline_id>/steps/<uuid:step_id>/contracts', ('GET',)),
            ('pipelines/<uuid:pipeline_id>/steps/<uuid:step_id>/contracts/set', ('POST',)),
            ('pipelines/<uuid:pipeline_id>/conditionals', ('GET',)),
            ('pipelines/<uuid:pipeline_id>/conditionals/set', ('POST',)),
        }
        missing = expected - all_routes
        assert not missing, f'缺少流水线路由: {sorted(missing)}'

    def test_phase_h_permissions_declared(self, manifest):
        """流水线权限应在 manifest 中声明。"""
        items = manifest.get('permission_items') or []
        perms = {item['permission'] for item in items}
        assert 'pipeline.read' in perms
        assert 'pipeline.write' in perms

    def test_phase_h_models_declared(self, manifest):
        """流水线模型应在 manifest 中声明。"""
        models = manifest.get('database_models') or []
        model_names = {m['name'] for m in models}

        assert 'PipelineCacheEntry' in model_names
        assert 'PipelineStepContract' in model_names
        assert 'PipelineConditional' in model_names

    def test_phase_h_scheduler_job_declared(self, manifest):
        """流水线调度任务应在 manifest 中声明。"""
        jobs = manifest.get('scheduler_jobs') or []
        task_types = [j.get('task_type', '') for j in jobs]
        assert 'training_core.pipeline_reconcile' in task_types

    def test_phase_h_frontend_components_declared(self, manifest):
        """流水线前端组件应在 manifest 中声明。"""
        frontend = manifest.get('frontend') or []
        names = {f.get('name', '') for f in frontend}

        assert 'TrainingPipelineList' in names
        assert 'TrainingPipelineEditor' in names
        assert 'TrainingPipelineRunDetail' in names


class TestPhaseHFrontendSmoke:
    """流水线前端文件与 i18n 冒烟测试。"""

    _FRONTEND_DIR = Path(__file__).resolve().parents[1] / 'frontend'
    _I18N_DIR = _FRONTEND_DIR / 'i18n'

    def test_phase_h_frontend_pages_exist_and_use_endpoints(self):
        """流水线前端页面应存在并使用 endpoints。"""
        files = [
            'TrainingPipelineList.vue',
            'TrainingPipelineEditor.vue',
            'TrainingPipelineRunDetail.vue',
        ]
        for fname in files:
            fpath = self._FRONTEND_DIR / fname
            assert fpath.exists(), f'前端文件不存在: {fname}'
            content = fpath.read_text()
            assert 'trainingEndpoints' in content, f'{fname} 未使用 trainingEndpoints'
            assert 'useTrainingApi' in content, f'{fname} 未使用 useTrainingApi'
            assert 'useTrainingI18n' in content, f'{fname} 未使用 useTrainingI18n'

    def test_phase_h_frontend_i18n_keys_present(self):
        """流水线前端 i18n 键应存在。"""
        for locale_file in ['zh-CN.json', 'en-US.json', 'en.json']:
            fpath = self._I18N_DIR / locale_file
            assert fpath.exists(), f'i18n 文件不存在: {locale_file}'
            data = json.loads(fpath.read_text())
            pipelines = data.get('training_core', {}).get('pipelines', {})

            required_keys = [
                'title', 'create', 'run', 'delete',
                'dagGraph', 'contracts', 'conditionals',
                'lineage', 'runDetail', 'cancelRun',
            ]
            for key in required_keys:
                assert key in pipelines, f'{locale_file} 缺少 pipelines.{key}'

    def test_phase_h_endpoints_defined(self):
        """流水线端点应在 trainingEndpoints.ts 中定义。"""
        fpath = self._FRONTEND_DIR / 'composables' / 'trainingEndpoints.ts'
        assert fpath.exists()
        content = fpath.read_text()
        assert 'pipelines:' in content
        assert 'lineage' in content
        assert 'runCancel' in content
        assert 'contracts' in content
        assert 'setContract' in content
        assert 'conditionals' in content
        assert 'setConditional' in content


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPipelineCRUD:
    """流水线 list/update/delete 服务测试。"""

    def test_list_pipelines(self):
        """列出项目内流水线。"""
        from backend.services.pipeline import create_pipeline, list_pipelines

        project, _, env = make_dispatch_ready_project(1)
        create_pipeline(1, project_id=str(project.id), name='p1', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])
        create_pipeline(1, project_id=str(project.id), name='p2', steps=[{'step_key': 'b', 'name': 'B', 'job_spec_json': _spec(env)}])

        result = list_pipelines(1, project_id=str(project.id))
        assert len(result) == 2
        names = {p['name'] for p in result}
        assert 'p1' in names
        assert 'p2' in names
        for pipeline in result:
            assert pipeline['updated_at']
            assert pipeline['step_count'] == 1
            assert pipeline['trigger_mode'] == 'manual'
            assert pipeline['latest_run_state'] is None
            assert pipeline['latest_run_at'] is None
            assert pipeline['owner_name'] == 'user-1'
            assert pipeline['ready_to_run'] is False

    def test_list_pipelines_idor(self):
        """非项目成员不能列出流水线。"""
        from backend.services.pipeline import create_pipeline, list_pipelines
        from backend.exceptions import IDORError

        project, _, env = make_dispatch_ready_project(1)
        create_pipeline(1, project_id=str(project.id), name='p1', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        with pytest.raises(IDORError):
            list_pipelines(999, project_id=str(project.id))

    def test_pipeline_detail_keeps_latest_run_after_history_grows(self):
        """流水线累积多次运行后，详情与列表仍能正确投影最近一次运行。"""
        from backend.services.pipeline import create_pipeline, get_pipeline, list_pipelines, trigger_pipeline_run

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1,
            project_id=str(project.id),
            name='history-projection',
            steps=[{'step_key': 'train', 'name': 'Train', 'job_spec_json': _spec(env)}],
        )

        trigger_pipeline_run(1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))
        trigger_pipeline_run(1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        detail = get_pipeline(result['pipeline_id'])
        assert detail['latest_run_state'] == 'running'
        assert detail['latest_run_at']
        listed = list_pipelines(1, project_id=str(project.id))
        assert listed[0]['latest_run_state'] == 'running'

    def test_list_pipelines_project_not_found(self):
        """不存在的项目应抛出异常。"""
        from backend.services.pipeline import list_pipelines
        from backend.exceptions import NotFound

        with pytest.raises(NotFound):
            list_pipelines(1, project_id=str(__import__('uuid').uuid4()))

    def test_update_pipeline_name(self):
        """更新流水线名称。"""
        from backend.services.pipeline import create_pipeline, get_pipeline, update_pipeline

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='old', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        update_pipeline(1, pipeline_id=result['pipeline_id'], name='new-name')
        detail = get_pipeline(result['pipeline_id'])
        assert detail['name'] == 'new-name'

    def test_update_pipeline_description(self):
        """更新流水线描述。"""
        from backend.services.pipeline import create_pipeline, get_pipeline, update_pipeline

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        update_pipeline(1, pipeline_id=result['pipeline_id'], description='updated desc')
        detail = get_pipeline(result['pipeline_id'])
        assert detail['description'] == 'updated desc'

    def test_update_pipeline_steps(self):
        """更新流水线步骤（替换全部）。"""
        from backend.services.pipeline import create_pipeline, get_pipeline, update_pipeline

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        update_pipeline(
            1, pipeline_id=result['pipeline_id'],
            steps=[
                {'step_key': 'x', 'name': 'X', 'job_spec_json': _spec(env), 'order_index': 0},
                {'step_key': 'y', 'name': 'Y', 'job_spec_json': _spec(env), 'order_index': 1},
            ],
            edges=[{'from_step_key': 'x', 'to_step_key': 'y'}],
        )
        detail = get_pipeline(result['pipeline_id'])
        assert len(detail['steps']) == 2
        step_keys = {s['step_key'] for s in detail['steps']}
        assert step_keys == {'x', 'y'}

    def test_update_pipeline_preserves_contracts_and_conditionals_by_step_key(self):
        """编辑器保存新版本时，未删除的步骤治理配置不能被清空。"""
        from backend.services.pipeline import (
            create_pipeline,
            get_conditionals,
            get_step_contracts,
            set_conditional_edge,
            set_step_contract,
            update_pipeline,
        )

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1,
            project_id=str(project.id),
            name='p',
            steps=[
                {'step_key': 'prepare', 'name': 'Prepare', 'job_spec_json': _spec(env)},
                {'step_key': 'train', 'name': 'Train', 'job_spec_json': _spec(env)},
            ],
            edges=[{'from_step_key': 'prepare', 'to_step_key': 'train'}],
        )
        detail = __import__('backend.services.pipeline', fromlist=['get_pipeline']).get_pipeline(result['pipeline_id'])
        step_by_key = {step['step_key']: step['step_id'] for step in detail['steps']}
        set_step_contract(
            pipeline_step_id=step_by_key['prepare'], pipeline_id=result['pipeline_id'],
            project_id=str(project.id), contract_type='output', name='features',
        )
        set_conditional_edge(
            pipeline_id=result['pipeline_id'], from_step_id=step_by_key['prepare'],
            to_step_id=step_by_key['train'], condition_type='on_success', priority=1,
        )

        update_pipeline(
            1,
            pipeline_id=result['pipeline_id'],
            steps=[
                {'step_key': 'prepare', 'name': 'Prepare v2', 'job_spec_json': _spec(env)},
                {'step_key': 'train', 'name': 'Train v2', 'job_spec_json': _spec(env)},
            ],
            edges=[{'from_step_key': 'prepare', 'to_step_key': 'train'}],
        )
        updated = __import__('backend.services.pipeline', fromlist=['get_pipeline']).get_pipeline(result['pipeline_id'])
        updated_by_key = {step['step_key']: step['step_id'] for step in updated['steps']}
        contracts = get_step_contracts(updated_by_key['prepare'])
        conditionals = get_conditionals(result['pipeline_id'])
        assert [item['name'] for item in contracts] == ['features']
        assert len(conditionals) == 1
        assert conditionals[0]['from_step_id'] == updated_by_key['prepare']
        assert conditionals[0]['to_step_id'] == updated_by_key['train']

    def test_pipeline_nested_job_spec_rejects_unknown_fields(self):
        """步骤任务配置只接受声明过的字段，避免把任意 JSON 写入运行契约。"""
        from backend.exceptions import UnknownFieldError
        from backend.serializers import parse_pipeline_job_spec

        with pytest.raises(UnknownFieldError):
            parse_pipeline_job_spec({'unexpected_runtime_flag': True})

    def test_validate_pipeline_definition_returns_machine_readable_readiness(self):
        """校验结果以机器可读结构返回：非法步骤缺失时给出告警码但不阻止 DAG。"""
        from backend.services.pipeline import create_pipeline, validate_pipeline_definition

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='p',
            steps=[{'step_key': 'train', 'name': 'Train', 'job_spec_json': _spec(env)}],
        )
        validation = validate_pipeline_definition(1, pipeline_id=result['pipeline_id'])
        assert validation['is_valid'] is True
        assert validation['ready_to_run'] is False
        assert validation['warnings'][0]['code'] == 'step_incomplete'

    def test_validate_pipeline_definition_uses_step_keys_for_dag_edges(self):
        """编辑器草稿的 from/to_step_key 应按稳定 key 校验，而不是误报循环。"""
        from backend.services.pipeline import create_pipeline, validate_pipeline_definition

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1,
            project_id=str(project.id),
            name='p-key-dag',
            steps=[
                {'step_key': 'prepare', 'name': 'Prepare', 'job_spec_json': _spec(env)},
                {'step_key': 'train', 'name': 'Train', 'job_spec_json': _spec(env)},
                {'step_key': 'evaluate', 'name': 'Evaluate', 'job_spec_json': _spec(env)},
            ],
            edges=[
                {'from_step_key': 'prepare', 'to_step_key': 'train'},
                {'from_step_key': 'train', 'to_step_key': 'evaluate'},
            ],
        )
        validation = validate_pipeline_definition(1, pipeline_id=result['pipeline_id'])
        assert validation['is_valid'] is True
        assert validation['edge_count'] == 2
        assert not any(issue['code'] == 'cycle' for issue in validation['errors'])

    def test_superuser_pipeline_access_does_not_require_project_membership(self):
        """系统管理员访问项目流水线时不应被项目成员表挡住。"""
        from backend.services.pipeline import create_pipeline, list_pipelines

        project, _, env = make_dispatch_ready_project(1)
        create_pipeline(1, project_id=str(project.id), name='p-admin', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])
        rows = list_pipelines(999, project_id=str(project.id), actor_is_superuser=True)
        assert [row['name'] for row in rows] == ['p-admin']

    def test_update_pipeline_empty_name(self):
        """空名称应抛出异常。"""
        from backend.services.pipeline import create_pipeline, update_pipeline
        from backend.exceptions import ValidationError

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        with pytest.raises(ValidationError):
            update_pipeline(1, pipeline_id=result['pipeline_id'], name='')

    def test_update_pipeline_idor(self):
        """非项目成员不能更新流水线。"""
        from backend.services.pipeline import create_pipeline, update_pipeline
        from backend.exceptions import IDORError

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        with pytest.raises(IDORError):
            update_pipeline(999, pipeline_id=result['pipeline_id'], name='hacked')

    def test_delete_pipeline(self):
        """删除流水线。"""
        from backend.services.pipeline import create_pipeline, delete_pipeline, get_pipeline
        from backend.exceptions import NotFound

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        delete_pipeline(1, pipeline_id=result['pipeline_id'])
        with pytest.raises(NotFound):
            get_pipeline(result['pipeline_id'])

    def test_delete_pipeline_idor(self):
        """非项目成员不能删除流水线。"""
        from backend.services.pipeline import create_pipeline, delete_pipeline
        from backend.exceptions import IDORError

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])

        with pytest.raises(IDORError):
            delete_pipeline(999, pipeline_id=result['pipeline_id'])

    def test_delete_pipeline_not_found(self):
        """删除不存在的流水线应抛出异常。"""
        from backend.services.pipeline import delete_pipeline
        from backend.exceptions import NotFound

        with pytest.raises(NotFound):
            delete_pipeline(1, pipeline_id=str(__import__('uuid').uuid4()))

    def test_pipeline_create_and_delete_emit_dedicated_audit_actions(self, monkeypatch):
        """E143：create/delete 使用独立审计 action，delete 不复用 updated。"""
        from backend.services import pipeline as pipeline_service
        from backend.services.pipeline import create_pipeline, delete_pipeline

        actions: list[tuple[str, str]] = []
        monkeypatch.setattr(
            pipeline_service, '_emit_pipeline_audit',
            lambda action, user_id, content: actions.append((action, str(content))),
        )
        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='audit-p',
            steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}],
        )

        delete_pipeline(1, pipeline_id=result['pipeline_id'])

        created = [item for item in actions if item[0] == 'training.pipeline.created']
        deleted = [item for item in actions if item[0] == 'training.pipeline.deleted']
        assert len(created) == 1 and 'audit-p' in created[0][1]
        assert len(deleted) == 1 and 'audit-p' in deleted[0][1]
        assert not any(
            '删除' in content for action, content in actions if action == 'training.pipeline.updated'
        )


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPipelineRunsList:
    """流水线运行列表测试。"""

    def test_list_pipeline_runs(self):
        """列出项目内流水线运行。"""
        from backend.services.pipeline import (
            create_pipeline, list_pipeline_runs, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])
        trigger_pipeline_run(1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        runs = list_pipeline_runs(1, project_id=str(project.id))
        assert len(runs) == 1
        assert runs[0]['state'] == 'running'

    def test_list_pipeline_runs_empty(self):
        """无运行时返回空列表。"""
        from backend.services.pipeline import list_pipeline_runs

        project, _, _ = make_dispatch_ready_project(1)
        runs = list_pipeline_runs(1, project_id=str(project.id))
        assert runs == []

    def test_list_pipeline_runs_idor(self):
        """非项目成员不能列出运行。"""
        from backend.services.pipeline import (
            create_pipeline, list_pipeline_runs, trigger_pipeline_run,
        )
        from backend.exceptions import IDORError

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(1, project_id=str(project.id), name='p', steps=[{'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env)}])
        trigger_pipeline_run(1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        with pytest.raises(IDORError):
            list_pipeline_runs(999, project_id=str(project.id))
