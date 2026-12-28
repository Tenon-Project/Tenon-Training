"""数据集消费画像注册与列表的跨插件授权与字段安全校验。

覆盖伪造提供方插件 ID、非项目成员冒充所有者、跨项目列表越权，以及路径穿越与
空字节等不安全载荷字段的拒绝。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.dtos import ActorContext
from backend.exceptions import CrossPluginAuthzError, IDORError, ValidationError
from backend.services.dataset_consumption import (
    api_dataset_list_consumption_profiles,
    api_dataset_register_consumption_profile,
)
import training_core_test_factories as F


def _payload(version, *, provider='sample-dataset-provider', **overrides):
    """构造数据集消费画像注册载荷。

    Args:
        version: 数据集版本对象。
        provider: 声明的提供方插件 ID。
        **overrides: 覆盖默认字段的键值。

    Returns:
        注册接口的请求载荷字典。
    """
    value = {
        'dataset_version_id': str(version.id),
        'provider_plugin_id': provider,
        'template_id': 'safe-template',
        'display_name': 'Safe template',
        'data_entry_path': 'data.yaml',
        'entrypoint': 'python',
        'args': ['train.py'],
        'environment_requirement': '',
        'validation_summary': {'valid': True},
    }
    value.update(overrides)
    return value


@pytest.mark.django_db
def test_register_rejects_spoofed_provider_plugin_id():
    """载荷自报的提供方插件 ID 与实际调用方不一致时拒绝注册。"""
    project = F.make_project(owner_user_id=911)
    version = F.make_dataset_version(project_id=project.id, created_by_id=911)

    F.make_host_actor_user(911)
    with F.sdk_call_context(caller_plugin_id='other-provider', actor_user_id=911):
        with pytest.raises(CrossPluginAuthzError):
            api_dataset_register_consumption_profile({'user_id': 911}, _payload(version))


@pytest.mark.django_db
def test_register_rejects_non_member_actor_even_for_trusted_provider():
    """受信任提供方也不得为非项目成员注册消费画像。"""
    project = F.make_project(owner_user_id=912)
    version = F.make_dataset_version(project_id=project.id, created_by_id=912)

    F.make_host_actor_user(999)
    with F.sdk_call_context(caller_plugin_id='sample-dataset-provider', actor_user_id=999):
        with pytest.raises(IDORError):
            api_dataset_register_consumption_profile({'user_id': 999}, _payload(version))


@pytest.mark.django_db(transaction=True)
def test_list_hides_other_project_profiles_from_ordinary_member():
    """消费画像列表在 plugin_api 与 HTTP 两条入口都对跨项目成员返回 IDOR 错误。"""
    project = F.make_project(owner_user_id=913)
    version = F.make_dataset_version(project_id=project.id, created_by_id=913)
    F.make_host_actor_user(913)
    with F.sdk_call_context(caller_plugin_id='sample-dataset-provider', actor_user_id=913):
        api_dataset_register_consumption_profile({'user_id': 913}, _payload(version))

    F.make_host_actor_user(914)
    with F.sdk_call_context(caller_plugin_id='sample-dataset-provider', actor_user_id=914):
        with pytest.raises(IDORError):
            api_dataset_list_consumption_profiles({'user_id': 914}, str(version.id))

    from backend.api.datasets import list_consumption_profiles

    response = list_consumption_profiles(
        SimpleNamespace(jwt_payload=SimpleNamespace(user_id=914, username='outsider', is_superuser=False)),
        version.dataset_id,
        version.id,
    )
    assert response.status_code == 403
    assert json.loads(response.content)['code'] == 'training.idor'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('data_entry_path', '../secret.txt'),
        ('data_entry_path', '/absolute/data.yaml'),
        ('entrypoint', 'python\x00evil'),
        ('args', ['ok', 'bad\x00arg']),
    ],
)
def test_register_rejects_unsafe_profile_fields(field, value):
    """路径穿越、绝对路径与含空字节的入口命令字段被校验拒绝。"""
    project = F.make_project(owner_user_id=915)
    version = F.make_dataset_version(project_id=project.id, created_by_id=915)

    F.make_host_actor_user(915)
    with F.sdk_call_context(caller_plugin_id='sample-dataset-provider', actor_user_id=915):
        with pytest.raises(ValidationError):
            api_dataset_register_consumption_profile(
                {'user_id': 915, 'username': 'owner'},
                _payload(version, **{field: value}),
            )
