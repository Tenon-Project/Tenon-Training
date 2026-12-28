"""数据集画像列表投影的字段契约与样本数透出校验。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from django.test import Client
from src.plugin_sdk.data import PageDTO, RecordDTO, RecordKey
import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin, get_with_token


def test_selected_profile_id_comes_from_record_key(monkeypatch):
    """行主键取自 RecordKey 而非字段字典，select 只请求非主键列。"""
    from backend.services import dataset as service
    record = RecordDTO(RecordKey('94802e79-a693-4351-9603-b4a8975eaca1'),
                       {'dataset_version_id': 'version', 'summary_json': {'sample_count': 7}, 'created_at': None})
    repository = Mock()
    repository.list.return_value = PageDTO((record,), 1, 1, 500)
    monkeypatch.setattr(service, '_data', lambda: SimpleNamespace(repository=lambda model: repository))
    rows = service._all_selected_rows('DatasetProfile', (), ('id', 'dataset_version_id', 'summary_json', 'created_at'))
    assert rows[0]['id'] == str(record.key.id)
    assert rows[0]['summary_json'] == {'sample_count': 7}
    assert repository.list.call_args.args[0].select == ('dataset_version_id', 'summary_json', 'created_at')


@pytest.mark.parametrize('fields', [{}, {'summary_json': {}, 'unexpected': 'private'}, {'id': 'forged', 'summary_json': {}}])
def test_selected_projection_still_rejects_missing_or_extra_fields(monkeypatch, fields):
    """投影字段缺失或含多余字段时拒绝，防止未声明数据混入响应。"""
    from backend.services import dataset as service
    from backend.exceptions import ValidationError
    repository = Mock()
    repository.list.return_value = PageDTO((RecordDTO(RecordKey('94802e79-a693-4351-9603-b4a8975eaca1'), fields),), 1, 1, 500)
    monkeypatch.setattr(service, '_data', lambda: SimpleNamespace(repository=lambda model: repository))
    with pytest.raises(ValidationError, match='列表字段无效'):
        service._all_selected_rows('DatasetProfile', (), ('id', 'summary_json'))


@pytest.mark.django_db(transaction=True)
def test_version_http_with_completed_profile_returns_true_sample_count(monkeypatch):
    """已完成画像时版本列表 HTTP 透出真实样本数与数据集 ID。"""
    F.bind_declared_worker_plugin(monkeypatch)
    user, token = bootstrap_super_admin(username='profile-projection-http')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='0')
    from backend.services import dataset as service
    version = service.create_dataset(F.actor(user.id), project_id=str(project.id), name='Profile projection',
                                     version='v1', content_hash='ab' * 32)
    F.get_model('DatasetProfile').objects.create(id=uuid.uuid4(), dataset_version_id=version.id,
        project_id=project.id, profile_hash='cd' * 32, summary_json={'sample_count': 7}, status='completed', created_by_id=user.id)
    response = get_with_token(Client(), f'/api/plugins/training-core/projects/{project.id}/datasets/{version.dataset_id}/versions', token=token)
    assert response.status_code == 200, response.content
    rows = response.json()['data']['list']
    assert len(rows) == 1
    assert rows[0]['sample_count'] == 7
    assert rows[0]['dataset_id'] == str(version.dataset_id)
