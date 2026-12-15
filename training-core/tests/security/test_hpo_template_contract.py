"""HPO 模板类型、未知字段及拒绝请求无写入回归。"""
from __future__ import annotations

import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, grant_permissions, post_json


@pytest.mark.parametrize('template', [
    {'ignored': True}, {'code_snapshot_id': 'unused'}, {'retry_policy': {}},
    {'gpu_request': {'count': 1, 'unknown_field': 'x'}},
    {'node_constraint': {'cluster_id': 'unused'}},
    {'node_constraint': {'node_uuids': None}},
    {'repro_bundle_input': {'extra': True}},
    {'args': 'train'}, {'args': [1]}, {'args': None},
    {'env_vars': {'TOKEN': {'plaintext': 'value'}}}, {'env_vars': None},
    {'dataset_version_ids': ['invalid']}, {'secret_refs': [True]},
    {'priority': True}, {'priority': 1.5}, {'timeout_seconds': -1},
    {'gpu_request': {'count': 1.5}}, {'gpu_request': {'min_memory_gb': True}},
    {'gpu_request': {'mig_profile': 1}}, {'entrypoint': ''},
    # E131：entrypoint 与派发信封 _text 同口径前置拒绝（换行/控制符/首尾空白）
    {'entrypoint': 'train.py\n--lr 0.1'}, {'entrypoint': ' train.py'},
    {'entrypoint': 'train.py\x07'}, {'entrypoint': 'train.py '},
    {'env_preset_version_id': 'invalid'}, {'repro_bundle_input': {'seed': 1.5}},
])
def test_invalid_template_rejected(template: dict[str, object]) -> None:
    """任何未消费字段和错误类型必须在持久化前拒绝。"""
    from backend.schemas.hpo import parse_job_template
    from backend.exceptions import TrainingCoreError
    with pytest.raises(TrainingCoreError):
        parse_job_template(template)


def test_valid_template_preserves_draft_and_copies_nested_fields() -> None:
    """合法模板保持实值且不与输入共享可变容器。"""
    from backend.schemas.hpo import parse_job_template
    source = {'entrypoint': 'train.py', 'args': ['--epochs', '2'],
              'gpu_request': {'count': 2, 'kind': 'gpu', 'vendor': 'nvidia', 'min_memory_gb': 24},
              'env_vars': {'MODE': 'test'}, 'priority': 1}
    parsed = parse_job_template(source)
    assert parsed == source
    assert parsed['args'] is not source['args']
    assert parsed['gpu_request'] is not source['gpu_request']
    assert parsed['env_vars'] is not source['env_vars']
    assert parse_job_template({}) == {}


def test_working_dir_blank_and_root_accepted() -> None:
    """E135：working_dir 空串（各 runner 默认工作区）与 '/'（venv 特例）均接受。"""
    from backend.schemas.hpo import parse_job_template
    assert parse_job_template({'working_dir': ''}) == {'working_dir': ''}
    assert parse_job_template({'working_dir': '/'}) == {'working_dir': '/'}
    assert parse_job_template({'working_dir': 'workspace/sub'})['working_dir'] == 'workspace/sub'


def test_entrypoint_single_line_command_accepted() -> None:
    """E131：单行完整启动命令（含内部空白）合法。"""
    from backend.schemas.hpo import parse_job_template
    parsed = parse_job_template({'entrypoint': 'python train.py --lr 0.1; print("ok")'})
    assert parsed['entrypoint'] == 'python train.py --lr 0.1; print("ok")'


@pytest.mark.django_db(transaction=True)
def test_http_rejection_does_not_create_study(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实路由拒绝嵌套未知字段，数据库和创建审计保持不变。"""
    from backend.services import hpo
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(hpo, '_get_plugin', lambda: plugin)
    actor, token = bootstrap_plain_user('hpo-template-owner')
    grant_permissions(actor, ('plugin.training-core.hpo.read', 'plugin.training-core.hpo.write'))
    project = F.make_project(owner_user_id=actor.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=actor.id)
    audit_calls: list[str] = []
    monkeypatch.setattr(hpo, '_emit_hpo_audit', lambda event, *args: audit_calls.append(event))
    Study = F.get_model('HpoStudy')
    initial_count = Study.objects.count()
    for template in ({'entrypoint': 'train.py', 'ignored': True},
                     {'gpu_request': {'count': 1, 'unknown_field': 'x'}},
                     {'priority': 1.5}):
        response = post_json(Client(), f'/api/plugins/training-core/projects/{project.id}/hpo-studies/create',
                             {'experiment_id': str(experiment.id), 'name': 'invalid-template',
                              'search_space': {'lr': {'type': 'const', 'val': 0.1}}, 'job_template': template}, token=token)
        assert response.status_code == 400
        assert response.json()['status'] == 0
        assert Study.objects.count() == initial_count
        assert audit_calls == []
