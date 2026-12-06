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
    actor = ActorContext(
        user_id=802,
        service_caller_plugin_id="",
    )

    with pytest.raises(PermissionError, match="external_import_caller_denied"):
        assert_external_import_caller(actor, expected_caller_plugin_id="sample-connector")


def test_external_tree_import_requires_matching_provider_identity():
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
    """调用方不能用模糊替换静默改写非预期 CAS 文本。"""
    source = b"path: /unexpected\ntrain: train.txt\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        def __init__(self):
            self.writes = []

        def host_storage_read(self, _key, **_kwargs):
            return source

        def host_storage_head(self, _key):
            return None

        def host_storage_write(self, key, payload, **_kwargs):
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
    source = b"data/images/a.jpg\ndata/images/b.jpg\n"
    source_hash = hashlib.sha256(source).hexdigest()

    class _StoragePlugin:
        def __init__(self):
            self.writes = []

        def host_storage_read(self, _key, **_kwargs):
            return source

        def host_storage_head(self, _key):
            return None

        def host_storage_write(self, key, payload, **_kwargs):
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
