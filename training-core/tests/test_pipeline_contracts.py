"""流水线步骤契约测试。

测试输入/输出契约的创建、查询、校验行为。
"""
import pytest

from training_core_test_factories import (
    actor,
    bind_declared_worker_plugin,
    get_model,
    make_dispatch_ready_project,
)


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


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestStepContract:
    """步骤契约 CRUD 与校验测试。"""

    def _setup_pipeline_with_step(self, user_id=1):
        """创建含步骤的流水线，返回 (project, pipeline_id, step_id)。"""
        from backend.services.pipeline import create_pipeline, get_pipeline

        project, _, env = make_dispatch_ready_project(user_id)
        result = create_pipeline(
            user_id,
            project_id=str(project.id),
            name='contract-test-pipeline',
            steps=[
                {'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env), 'order_index': 0},
                {'step_key': 'evaluate', 'name': '评估', 'job_spec_json': _spec(env), 'order_index': 1},
            ],
        )
        detail = get_pipeline(result['pipeline_id'])
        step_id = detail['steps'][0]['step_id']
        return project, result['pipeline_id'], step_id

    def test_set_output_contract(self):
        """创建输出契约。"""
        from backend.services.pipeline import set_step_contract

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        result = set_step_contract(
            pipeline_step_id=step_id,
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            contract_type='output',
            name='model_checkpoint',
            schema_json={'type': 'object', 'properties': {'accuracy': {'type': 'number'}}},
            artifact_uri_pattern='s3://bucket/{run_id}/model.pt',
            required=True,
        )
        assert result['contract_type'] == 'output'
        assert result['name'] == 'model_checkpoint'
        assert result['required'] is True

    def test_set_input_contract(self):
        """创建输入契约。"""
        from backend.services.pipeline import set_step_contract

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        result = set_step_contract(
            pipeline_step_id=step_id,
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            contract_type='input',
            name='dataset',
            artifact_uri_pattern='s3://bucket/dataset/',
            required=True,
        )
        assert result['contract_type'] == 'input'

    def test_contract_upsert(self):
        """同步骤同类型同名契约应更新而非重复创建。"""
        from backend.services.pipeline import get_step_contracts, set_step_contract

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        set_step_contract(
            pipeline_step_id=step_id,
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            contract_type='output',
            name='model',
            required=True,
        )
        set_step_contract(
            pipeline_step_id=step_id,
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            contract_type='output',
            name='model',
            required=False,  # 更新为非必须
        )
        contracts = get_step_contracts(step_id, contract_type='output')
        assert len(contracts) == 1
        assert contracts[0]['required'] is False

    def test_invalid_contract_type(self):
        """非法 contract_type 应抛出异常。"""
        from backend.services.pipeline import set_step_contract
        from backend.exceptions import ValidationError

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        with pytest.raises(ValidationError):
            set_step_contract(
                pipeline_step_id=step_id,
                pipeline_id=pipeline_id,
                project_id=str(project.id),
                contract_type='invalid_type',
                name='test',
            )

    def test_empty_contract_name(self):
        """空契约名称应抛出异常。"""
        from backend.services.pipeline import set_step_contract
        from backend.exceptions import ValidationError

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        with pytest.raises(ValidationError):
            set_step_contract(
                pipeline_step_id=step_id,
                pipeline_id=pipeline_id,
                project_id=str(project.id),
                contract_type='output',
                name='',
            )

    def test_get_contracts_by_type(self):
        """按类型过滤契约列表。"""
        from backend.services.pipeline import get_step_contracts, set_step_contract

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=pipeline_id, project_id=str(project.id),
            contract_type='input', name='dataset',
        )
        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=pipeline_id, project_id=str(project.id),
            contract_type='output', name='model',
        )

        inputs = get_step_contracts(step_id, contract_type='input')
        outputs = get_step_contracts(step_id, contract_type='output')
        assert len(inputs) == 1
        assert inputs[0]['name'] == 'dataset'
        assert len(outputs) == 1
        assert outputs[0]['name'] == 'model'

    def test_get_all_contracts(self):
        """获取步骤全部契约（不过滤类型）。"""
        from backend.services.pipeline import get_step_contracts, set_step_contract

        project, pipeline_id, step_id = self._setup_pipeline_with_step()
        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=pipeline_id, project_id=str(project.id),
            contract_type='input', name='dataset',
        )
        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=pipeline_id, project_id=str(project.id),
            contract_type='output', name='model',
        )
        all_contracts = get_step_contracts(step_id)
        assert len(all_contracts) == 2

    def _get_step_run_id(self, run_id, step_id=None):
        """通过 run_id 查询 step_run_id。

        参数:
            run_id: 流水线运行 UUID 字符串
            step_id: 步骤 UUID 字符串（可选，用于精确匹配）

        返回:
            str: step_run UUID 字符串
        """
        PipelineStepRun = get_model('PipelineStepRun')
        if step_id:
            sr = PipelineStepRun.objects.filter(
                pipeline_run_id=run_id, pipeline_step_id=step_id,
            ).first()
        else:
            sr = PipelineStepRun.objects.filter(pipeline_run_id=run_id).first()
        assert sr is not None, '未找到 step_run'
        return str(sr.id)

    def test_validate_contract_output_pass(self):
        """输出满足契约时应通过校验。"""
        from backend.services.pipeline import (
            create_pipeline, get_pipeline, set_step_contract,
            trigger_pipeline_run, validate_contract_output,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='vc-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        detail = get_pipeline(result['pipeline_id'])
        step_id = detail['steps'][0]['step_id']

        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=result['pipeline_id'],
            project_id=str(project.id), contract_type='output',
            name='model', required=True,
        )

        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))
        # entry_steps 包含入口步骤的 UUID 字符串
        step_run_id = self._get_step_run_id(
            run_result['run_id'],
            run_result['entry_steps'][0] if run_result['entry_steps'] else None,
        )

        validation = validate_contract_output(
            step_run_id,
            [{'name': 'model', 'uri': 's3://bucket/model.pt'}],
        )
        assert validation['valid'] is True
        assert validation['errors'] == []

    def test_validate_contract_output_missing_required(self):
        """缺少必须的输出时应校验失败。"""
        from backend.services.pipeline import (
            create_pipeline, get_pipeline, set_step_contract,
            trigger_pipeline_run, validate_contract_output,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='vc-pipeline2',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        detail = get_pipeline(result['pipeline_id'])
        step_id = detail['steps'][0]['step_id']

        set_step_contract(
            pipeline_step_id=step_id, pipeline_id=result['pipeline_id'],
            project_id=str(project.id), contract_type='output',
            name='model', required=True,
        )

        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))
        step_run_id = self._get_step_run_id(
            run_result['run_id'],
            run_result['entry_steps'][0] if run_result['entry_steps'] else None,
        )

        validation = validate_contract_output(
            step_run_id,
            [{'name': 'wrong_artifact', 'uri': 's3://bucket/wrong.pt'}],
        )
        assert validation['valid'] is False
        assert len(validation['errors']) == 1
        assert 'model' in validation['errors'][0]

    def test_validate_contract_no_contracts(self):
        """无契约定义时应通过。"""
        from backend.services.pipeline import (
            create_pipeline, trigger_pipeline_run, validate_contract_output,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='no-contract-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )

        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))
        step_run_id = self._get_step_run_id(
            run_result['run_id'],
            run_result['entry_steps'][0] if run_result['entry_steps'] else None,
        )

        validation = validate_contract_output(step_run_id, [])
        assert validation['valid'] is True
        assert validation['checked_count'] == 0
