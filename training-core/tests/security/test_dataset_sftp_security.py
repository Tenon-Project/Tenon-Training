"""training-core 数据集 SFTP 上传的安全边界测试。"""
from __future__ import annotations

import pytest

import training_core_test_factories as F
from backend.dtos import ActorContext
from backend.exceptions import Forbidden, IDORError, UpstreamUnavailable
from backend.services import dataset as ds
from backend.services import dataset_upload_operations as operations
from src.plugin_sdk.errors import PluginPermissionError, PluginUnavailableError

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def project_dataset():
    """创建项目与预留数据集，返回 (owner_actor, project_id, dataset_id)。"""
    owner = ActorContext(user_id=1001)
    project = F.make_project(owner_user_id=owner.user_id, pool_total='100')
    dataset = ds.reserve_dataset(owner, project_id=str(project.id), name='sftp-security')
    return owner, str(project.id), dataset['id']


def _bind_plugin(monkeypatch, methods: dict[str, object]):
    """把 worker 形态的插件绑定为 training-core 当前实例并挂载 fake 方法。"""
    bound = F.bind_declared_worker_plugin(monkeypatch)
    for name, handler in methods.items():
        monkeypatch.setattr(bound, name, handler, raising=False)
    return bound


def test_sftp_prepare_rejects_non_member_before_host_call(project_dataset, monkeypatch):
    """非项目成员不能签发 SFTP 凭据，且不会调用宿主能力。"""
    _owner, project_id, dataset_id = project_dataset
    calls: list[str] = []

    def issue(prefix: str, **_kwargs: object) -> dict[str, object]:
        """记录被调用的前缀，用于断言宿主能力没有被触发。"""
        calls.append(prefix)
        return {}

    _bind_plugin(monkeypatch, {'host_sftp_issue_upload': issue})
    outsider = ActorContext(user_id=2002)
    with pytest.raises(IDORError, match='不是项目成员'):
        ds.prepare_upload(
            outsider, project_id=project_id, dataset_id=dataset_id,
            version='v1', upload_type='sftp',
        )
    assert calls == []


def test_sftp_prepare_maps_unavailable_and_permission_errors(project_dataset, monkeypatch):
    """宿主不可用/未授权映射为 503/403，而不是 500 或静默成功。"""
    owner, project_id, dataset_id = project_dataset

    class UnavailablePlugin:
        """模拟宿主 SFTP 能力暂不可用的桩插件。"""

        def host_sftp_issue_upload(self, prefix, **kwargs):
            """抛出插件不可用错误，验证被映射为上游不可用。"""
            raise PluginUnavailableError('SFTP 上传暂不可用')

    unavailable_plugin = UnavailablePlugin()
    _bind_plugin(monkeypatch, {'host_sftp_issue_upload': unavailable_plugin.host_sftp_issue_upload})
    with pytest.raises(UpstreamUnavailable) as unavailable:
        ds.prepare_upload(owner, project_id=project_id, dataset_id=dataset_id,
                          version='v1', upload_type='sftp')
    assert unavailable.value.code == 'training.sftp_unavailable'

    class ForbiddenPlugin:
        """模拟宿主上传能力未授权的桩插件。"""

        def host_sftp_issue_upload(self, prefix, **kwargs):
            """抛出插件权限错误，验证被映射为需审批的拒绝。"""
            raise PluginPermissionError('host.sftp.upload 未授权')

    forbidden_plugin = ForbiddenPlugin()
    _bind_plugin(monkeypatch, {'host_sftp_issue_upload': forbidden_plugin.host_sftp_issue_upload})
    with pytest.raises(Forbidden, match='审批'):
        ds.prepare_upload(owner, project_id=project_id, dataset_id=dataset_id,
                          version='v1', upload_type='sftp')


def test_sftp_status_requires_project_membership(project_dataset, monkeypatch):
    """非成员读取 SFTP 状态同样被拒绝。"""
    _owner, project_id, _dataset_id = project_dataset

    class FakePlugin:
        """始终报告 SFTP 可用的桩插件。"""

        def host_sftp_status(self, *, public_host=''):
            """返回可用状态，用于验证成员校验先于宿主调用。"""
            return {'available': True}

    fake = FakePlugin()
    _bind_plugin(monkeypatch, {'host_sftp_status': fake.host_sftp_status})
    with pytest.raises(IDORError, match='不是项目成员'):
        ds.sftp_status(ActorContext(user_id=2002), project_id=project_id)


def test_sftp_commit_request_is_bound_to_project(project_dataset, monkeypatch):
    """非成员不能创建 SFTP 提交操作。"""
    _owner, project_id, dataset_id = project_dataset
    _bind_plugin(monkeypatch, {})
    with pytest.raises(IDORError, match='不是项目成员'):
        operations.request_sftp_commit(
            ActorContext(user_id=2002),
            project_id=project_id,
            dataset_id=dataset_id,
            version='v1',
        )


def test_sftp_commit_process_rejects_other_actor(project_dataset, monkeypatch):
    """worker 处理时复核最终用户，不能由其他用户代执行。"""
    owner, project_id, dataset_id = project_dataset
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    monkeypatch.setattr(plugin, 'host_check_user_permission', lambda *_: True, raising=False)
    pending = operations.request_sftp_commit(
        owner, project_id=project_id, dataset_id=dataset_id, version='v1',
    )
    monkeypatch.setattr(operations, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(operations, 'get_actor_user_id', lambda **_: 2002)
    monkeypatch.setattr(operations, 'get_invocation_project_ids', lambda: (project_id,))
    with pytest.raises(IDORError, match='身份不匹配'):
        operations.process({'operation_id': pending['operation_id']})
    F.get_model('DatasetUploadOperation').objects.filter(project_id=project_id).delete()
