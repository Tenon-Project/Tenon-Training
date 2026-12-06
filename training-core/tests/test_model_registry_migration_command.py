"""旧 ModelVersion 插件管理命令回归。"""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace

import pytest
from django.core.management import call_command

import training_core_test_factories as F


@pytest.fixture
def _bind_management_command_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """为进程内管理命令绑定真实数据网关。

    ``_context_override`` 是宿主加载的 SDK service 上的共享实例属性，直接赋值会
    泄漏到后续测试并遮蔽真实宿主上下文（用户摘要等宿主路径会因此 500），
    必须用 monkeypatch 保证测试结束后还原。
    """
    from src.apps.plugin.core.manager import plugin_manager

    plugin = plugin_manager.registry.get_plugin("training-core")
    if plugin is None:
        plugin = plugin_manager.load_plugin("training-core")
    declared = F.bind_declared_data_context(F.bind_sdk_context(F.DeclaredWorkerPlugin()))
    monkeypatch.setattr(
        plugin.sdk_service,
        "_context_override",
        SimpleNamespace(data=declared.ctx.data),
    )


@pytest.mark.django_db(transaction=True)
def test_plugin_command_migrates_legacy_model_versions_idempotently(
    _bind_management_command_data,
) -> None:
    """通用宿主入口必须执行插件内迁移，且重复运行不重复创建版本。"""
    project = F.make_project(owner_user_id=2401, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=2401)
    ModelVersion = F.get_model('ModelVersion')
    legacy = ModelVersion.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        job_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        version_name='legacy-demo-model',
        dataset_version_ids_json=[],
        git_commit_sha='a' * 40,
        env_preset_version_id=None,
        status='published',
        approval_state='approved',
        metrics_json={'accuracy': 0.9},
        metadata_json={'framework': 'pytorch'},
        created_by_user_id=2401,
        published_at=None,
    )
    long_name = "legacy-" + "x" * 113
    ModelVersion.objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=experiment.id,
        job_id=uuid.uuid4(), artifact_id=uuid.uuid4(), version_name=long_name,
        dataset_version_ids_json=[], git_commit_sha="", env_preset_version_id=None,
        status="draft", approval_state="not_required", metrics_json={}, metadata_json={},
        created_by_user_id=2401, published_at=None,
    )
    stdout = io.StringIO()

    call_command(
        'plugin_command',
        'training-core',
        'migrate_model_versions_to_registry',
        '--project-id',
        str(project.id),
        stdout=stdout,
    )
    call_command(
        'plugin_command',
        'training-core',
        'migrate_model_versions_to_registry',
        '--project-id',
        str(project.id),
        stdout=stdout,
    )

    RegisteredModel = F.get_model('RegisteredModel')
    RegisteredModelVersion = F.get_model('RegisteredModelVersion')
    registered_model = RegisteredModel.objects.get(
        project_id=project.id,
        name='legacy-demo-model',
    )
    migrated = RegisteredModelVersion.objects.get(source_model_version_id=legacy.id)
    assert migrated.registered_model_id == registered_model.id
    assert migrated.lineage_json['metrics'] == {'accuracy': 0.9}
    assert RegisteredModelVersion.objects.filter(source_model_version_id=legacy.id).count() == 1
    assert RegisteredModel.objects.filter(project_id=project.id, name=long_name).exists()
    assert '2 已迁移' in stdout.getvalue()
    assert '2 已跳过' in stdout.getvalue()


@pytest.mark.django_db(transaction=True)
def test_plugin_command_dry_run_does_not_write_registry_rows(
    _bind_management_command_data,
) -> None:
    """dry-run 只能报告迁移计划，不得写入 Registry。"""
    project = F.make_project(owner_user_id=2402, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=2402)
    F.get_model('ModelVersion').objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        job_id=uuid.uuid4(),
        artifact_id=uuid.uuid4(),
        version_name='legacy-dry-run-model',
        dataset_version_ids_json=[],
        git_commit_sha='',
        env_preset_version_id=None,
        status='draft',
        approval_state='not_required',
        metrics_json={},
        metadata_json={},
        created_by_user_id=2402,
        published_at=None,
    )

    call_command(
        'plugin_command',
        'training-core',
        'migrate_model_versions_to_registry',
        '--project-id',
        str(project.id),
        '--dry-run',
        stdout=io.StringIO(),
    )

    assert not F.get_model('RegisteredModel').objects.filter(project_id=project.id).exists()
    assert not F.get_model('RegisteredModelVersion').objects.filter(project_id=project.id).exists()
