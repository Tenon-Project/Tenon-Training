"""外部目录树导入的调用方身份绑定与派生文本替换失败闭合校验。"""

from __future__ import annotations

import base64
import hashlib

import pytest

from backend.dtos import ActorContext
from backend.exceptions import CrossPluginAuthzError, ValidationError
from backend.services import external_tree_import as service
from backend.services.external_tree_import import (
    api_external_tree_import_start,
    assert_external_import_caller,
)
import training_core_test_factories as F


def test_external_tree_import_rejects_unscoped_plugin_caller():
    """缺少调用方插件身份的外部导入请求被拒绝。"""
    actor = ActorContext(
        user_id=802,
        service_caller_plugin_id="",
    )

    with pytest.raises(PermissionError, match="external_import_caller_denied"):
        assert_external_import_caller(actor, expected_caller_plugin_id="sample-connector")


def test_external_tree_import_requires_matching_provider_identity():
    """调用方插件 ID 必须与期望提供方一致，否则拒绝。"""
    actor = ActorContext(
        user_id=802,
        service_caller_plugin_id="sample-connector",
    )

    assert_external_import_caller(
        actor,
        expected_caller_plugin_id="sample-connector",
    )

    with pytest.raises(PermissionError, match="external_import_caller_mismatch"):
        assert_external_import_caller(
            actor,
            expected_caller_plugin_id="other-connector",
        )


def test_derived_text_replacement_fails_closed_when_source_does_not_match():
    """源文本与声明不符时派生替换失败闭合，不写入任何对象。"""
    source = b"path: /unexpected\ntrain: train.txt\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        """只提供固定源内容并记录写入的假对象存储插件。"""

        def __init__(self):
            """初始化写入记录容器。"""
            self.writes = []

        def host_storage_read(self, _key, **_kwargs):
            """返回预置的清单源内容。"""
            return source

        def host_storage_head(self, _key):
            """统一返回不存在，避免走元信息分支。"""
            return None

        def host_storage_write(self, key, payload, **_kwargs):
            """记录被写入的对象 key 与内容。"""
            self.writes.append((key, payload))

    plugin = _StoragePlugin()
    with pytest.raises(ValidationError, match="精确匹配一次"):
        service.materialize_derived_import_entries(({
            "path": "data.yaml",
            "source_sha256": source_hash,
            "source_object_key": f"plugin/training-core/cas/{source_hash[:2]}/{source_hash}",
            "text_replacements": [{
                "old_text_base64": base64.b64encode(b"path: .\n").decode("ascii"),
                "new_text_base64": "",
            }],
        },), plugin=plugin)
    assert plugin.writes == []


def test_derived_text_replacement_fails_closed_when_declared_count_differs():
    """声明的匹配次数与实际不符时失败闭合，不写入任何对象。"""
    source = b"data/images/a.jpg\ndata/images/b.jpg\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        """只提供固定源内容并记录写入的假对象存储插件。"""

        def __init__(self):
            """初始化写入记录容器。"""
            self.writes = []

        def host_storage_read(self, _key, **_kwargs):
            """返回预置的清单源内容。"""
            return source

        def host_storage_head(self, _key):
            """统一返回不存在，避免走元信息分支。"""
            return None

        def host_storage_write(self, key, payload, **_kwargs):
            """记录被写入的对象 key 与内容。"""
            self.writes.append((key, payload))

    plugin = _StoragePlugin()
    with pytest.raises(ValidationError, match="匹配次数必须为 3"):
        service.materialize_derived_import_entries(({
            "path": "train.txt",
            "source_sha256": source_hash,
            "source_object_key": f"plugin/training-core/cas/{source_hash[:2]}/{source_hash}",
            "text_replacements": [{
                "old_text_base64": base64.b64encode(b"data/images/").decode("ascii"),
                "new_text_base64": base64.b64encode(b"./images/").decode("ascii"),
                "expected_count": 3,
            }],
        },), plugin=plugin)
    assert plugin.writes == []


@pytest.mark.django_db(transaction=True)
def test_plugin_api_rejects_forged_provider_identity():
    """载荷自报的调用方插件 ID 与真实调用方不一致时拒绝外部导入。"""
    project = F.make_project(owner_user_id=804, pool_total="10")
    payload = {
        "project_id": str(project.id),
        "dataset_name": "external-cars",
        "version": "v1",
        "caller_plugin_id": "sample-connector",
        "actor_user_id": 804,
        "source_uri": "external://connection/1/task/2",
    }

    F.make_host_actor_user(804)
    with F.sdk_call_context(
        caller_plugin_id="other-connector",
        callable_name="training.dataset.external_tree_import.start",
        actor_user_id=804,
    ):
        with pytest.raises(CrossPluginAuthzError):
            api_external_tree_import_start({'user_id': 804}, payload)
