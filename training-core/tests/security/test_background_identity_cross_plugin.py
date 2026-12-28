"""后台跨插件调用方的身份与项目委托边界校验。

覆盖调用插件在没有宿主核验最终用户时不得冒充任意用户；只有携带宿主签发的
项目范围委托凭证才能代表最终用户写入，且委托范围之外的项目同样拒绝。
"""

from contextlib import contextmanager

import pytest

import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def bind_data(monkeypatch):
    """把插件绑定为使用声明数据网关的 worker 形态。"""
    return F.bind_declared_worker_plugin(monkeypatch)


@contextmanager
def invocation(user_id=None, project_ids=(), caller='training-cvat', *, delegated=False):
    """临时设定插件调用上下文，可选签发并校验项目委托凭证。

    Args:
        user_id: 调用方自报的最终用户 ID。
        project_ids: 调用方自报的项目 ID 集合。
        caller: 发起调用的插件 ID。
        delegated: 是否改用宿主签发的委托租约替代自报身份。

    Yields:
        上下文生效期间无返回值。
    """
    from src.apps.plugin.core.invocation import PluginInvocationContext, get_current_invocation, set_current_invocation
    from src.apps.plugin.core.invocation_delegation import InvocationDelegationCodec
    from src.apps.plugin.ports.invocation_delegation import InvocationDelegationIssueRequest

    previous = get_current_invocation()
    identity = ''
    api = 'training.dataset.consumption.register'
    if delegated:
        codec = InvocationDelegationCodec(b'test-delegation-key-at-least-16', clock=lambda: 1000)
        lease = codec.issue(InvocationDelegationIssueRequest('training-cvat', caller, 'training-core',
            api, user_id, tuple(project_ids), 'cvat-import:test', 1300))
        validated = codec.validate(lease.reference, caller_plugin_id=caller,
            target_plugin_id='training-core', api_name=api, expected_purpose='cvat-import:test')
        identity = validated['delegation_id']
        user_id, project_ids = validated['final_user_id'], validated['project_ids']
    set_current_invocation(PluginInvocationContext(caller, 'training-core', 'plugin.api', api,
        actor_user_id=user_id, project_ids=tuple(project_ids), delegation_id=identity))
    try:
        yield
    finally:
        set_current_invocation(previous)


def payload(version_id):
    """构造数据集消费画像注册接口所需的请求载荷。

    Args:
        version_id: 待注册的数据集版本 ID。

    Returns:
        包含提供方、模板与入口命令的注册载荷字典。
    """
    return {'dataset_version_id': str(version_id), 'provider_plugin_id': 'training-cvat',
        'template_id': 'cvat-yolo', 'display_name': 'CVAT 导入', 'data_entry_path': 'data.yaml',
        'entrypoint': 'python', 'args': ['train.py'], 'environment_requirement': '',
        'validation_summary': {'valid': True}}


@pytest.mark.parametrize('caller', ['training-cvat', 'rogue-plugin'])
def test_background_caller_cannot_impersonate_an_owner_without_final_user(caller):
    """无最终用户的后台调用即使自报项目所有者 ID 也不能注册消费画像。"""
    from backend.exceptions import IDORError
    from backend.services.dataset_consumption import api_dataset_register_consumption_profile

    project = F.make_project(owner_user_id=951)
    version = F.make_dataset_version(project_id=project.id, created_by_id=951)
    F.make_host_actor_user(951)
    with invocation(caller=caller), pytest.raises(IDORError):
        api_dataset_register_consumption_profile({'user_id': 951, 'is_superuser': False}, payload(version.id))
    assert F.get_model('DatasetConsumptionProfile').objects.count() == 0


def test_cvat_worker_can_register_with_a_host_verified_user_and_project_delegation():
    """携带宿主核验的用户与项目委托时，CVAT worker 可正常注册消费画像。"""
    from backend.services.dataset_consumption import api_dataset_register_consumption_profile

    project = F.make_project(owner_user_id=951)
    version = F.make_dataset_version(project_id=project.id, created_by_id=951)
    F.make_host_actor_user(951)
    with invocation(951, (str(project.id),), delegated=True):
        result = api_dataset_register_consumption_profile({'user_id': 951, 'is_superuser': False}, payload(version.id))
    assert result['provider_plugin_id'] == 'training-cvat'
    assert str(result['dataset_version_id']) == str(version.id)
    assert F.get_model('DatasetConsumptionProfile').objects.count() == 1


def test_scoped_delegation_cannot_write_another_project_of_the_same_user():
    """委托凭证限定项目范围，同一用户其他项目的写入同样被拒绝。"""
    from backend.exceptions import IDORError
    from backend.services.dataset_consumption import api_dataset_register_consumption_profile

    first = F.make_project(owner_user_id=951)
    other = F.make_project(owner_user_id=951)
    version = F.make_dataset_version(project_id=other.id, created_by_id=951)
    F.make_host_actor_user(951)
    with invocation(951, (str(first.id),), delegated=True), pytest.raises(IDORError):
        api_dataset_register_consumption_profile({'user_id': 951, 'is_superuser': True}, payload(version.id))
    assert F.get_model('DatasetConsumptionProfile').objects.count() == 0


def test_cvat_worker_cannot_claim_superuser_without_final_user():
    """CVAT worker 在无最终用户时不得自报超管权限。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    with invocation(), pytest.raises(IDORError):
        _coerce_actor({'user_id': 953, 'is_superuser': True})
