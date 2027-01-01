from __future__ import annotations

import ast
import copy
from pathlib import Path
import shutil
import uuid

import pytest


def _migration_assignments(migration_path: Path) -> dict[str, object]:
    tree = ast.parse(
        migration_path.read_text(encoding="utf-8"),
        filename=str(migration_path),
    )
    assignments: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                assignments[target.id] = ast.literal_eval(node.value)
    return assignments


def _previous_migration_stem(migrations: list[Path], migration: Path) -> str:
    index = migrations.index(migration)
    assert index > 0, f"{migration.name} 缺少前置迁移"
    return migrations[index - 1].stem


def _remove_dataset_prefix_index(by_name: dict[str, dict[str, object]]) -> None:
    model = by_name['DatasetFile']
    model['indexes'] = [i for i in model['indexes'] if i.get('name') != 'dataset_file_version_path_pattern_idx']


def _remove_field_with_access(model: dict[str, object], field: str) -> None:
    """Reverse an added field and remove only its associated access entries."""
    model['fields'].pop(field)
    if model.get('access'):
        access = copy.deepcopy(model['access'])
        for key in ('readable_fields', 'writable_fields'):
            access[key] = [name for name in access[key] if name != field]
        model['access'] = access


def _project_latest_access_to_0087(by_name: dict[str, dict[str, object]]) -> None:
    """Reverse post-0087 access-only changes, which don't generate DDL migrations."""
    if by_name['DatasetBlobGrant'].get('access'):
        access = copy.deepcopy(by_name['DatasetBlobGrant']['access'])
        access['operations'].remove('delete')
        by_name['DatasetBlobGrant']['access'] = access
    # Later batch lookups widened these specific equality predicates; the
    # migration snapshots still contain the earlier single-value filters.
    for name, field in (
        ('DatasetQualityResult', 'dataset_version_id'),
        ('DatasetQualityRule', 'dataset_id'),
        ('DatasetSchema', 'dataset_version_id'),
        ('DatasetVersion', 'dataset_id'),
        ('GangRendezvousPortLease', 'owner_job_id'),
        ('GpuAllocation', 'job_id'),
        ('NodeComputeReservation', 'job_id'),
        ('QueueEntry', 'job_id'),
        ('TrainingAlertState', 'project_id'),
        ('TrainingJobAttempt', 'job_id'),
    ):
        model = by_name.get(name)
        if model and model.get('access'):
            access = copy.deepcopy(model['access'])
            assert access['filters'][field] == ['eq', 'in']
            access['filters'][field] = ['eq']
            model['access'] = access
    if by_name['TrainingReliableOutputCursor'].get('access'):
        access = copy.deepcopy(by_name['TrainingReliableOutputCursor']['access'])
        fields = ('stdout_gap_end_offset', 'stderr_gap_end_offset')
        access['readable_fields'] = [
            name for name in access['readable_fields'] if name not in fields
        ] + list(fields)
        by_name['TrainingReliableOutputCursor']['access'] = access


def _remove_0087_additions(by_name: dict[str, dict[str, object]]) -> None:
    for field in ('stdout_gap_end_offset', 'stderr_gap_end_offset'):
        _remove_field_with_access(by_name['TrainingReliableOutputCursor'], field)


def _remove_0086_additions(by_name: dict[str, dict[str, object]]) -> None:
    by_name.pop('TrainingReliableOutputBatchReceipt')
    for field in ('metric_next_sequence', 'old_last_seq', 'stdout_diagnostic_tail'):
        _remove_field_with_access(by_name['TrainingReliableOutputCursor'], field)


def _remove_0085_additions(by_name: dict[str, dict[str, object]]) -> None:
    _remove_field_with_access(by_name['DatasetUploadOperation'], 'total_files')


def _remove_0084_additions(by_name: dict[str, dict[str, object]]) -> None:
    by_name.pop('DatasetRunnerArchive')
    for name in ('DatasetBlobGrant', 'DatasetFile', 'ProjectMember'):
        model = by_name[name]
        if not model.get('access'):
            continue
        access = copy.deepcopy(model['access'])
        if name == 'DatasetBlobGrant':
            access['operations'].remove('create_many')
        elif name == 'DatasetFile':
            access['operations'].remove('create_many')
            access['filters']['path'] = ['eq', 'in']
            access['filters'].pop('mime_type')
            access['named_queries'] = [q for q in access['named_queries'] if q['name'] != 'version_file_counts']
        else:
            access['filters']['user_id'] = ['eq']
        model['access'] = access


def _remove_after_0083_additions(by_name: dict[str, dict[str, object]]) -> None:
    """Reconstruct the 0083 declaration from independently known later changes."""
    _project_latest_access_to_0087(by_name)
    _remove_0087_additions(by_name)
    _remove_0086_additions(by_name)
    _remove_0085_additions(by_name)
    _remove_0084_additions(by_name)


def _remove_after_0068_additions(by_name: dict[str, dict[str, object]]) -> None:
    """Reverse explicit, later additive migrations for the historical schema tests."""
    _remove_after_0083_additions(by_name)
    # 0083: version-scoped path prefix index.
    _remove_dataset_prefix_index(by_name)
    # 0082: nullable multi-pool binding. 0080: native SSH synchronization.
    by_name['Project']['fields'].pop('default_resource_pools_json')
    if 'GitSshKey' in by_name:
        for field in ('sync_state', 'native_key_id'):
            by_name['GitSshKey']['fields'].pop(field)
    # 0078/0079: project deletion intent and progress; 0077: reliable log state.
    for model in ('ProjectDeletionIntent', 'TrainingReliableOutputCursor', 'TrainingReliableOutputReceipt'):
        by_name.pop(model)
    # 0076: external import target and first-branch bootstrap metadata.
    for field in ('target_dataset_id', 'target_branch_id', 'source_version_id', 'bootstrap_main'):
        by_name['DatasetExternalImportLease']['fields'].pop(field)
    # 0072–0075: import target labels, dismissal and cancellation, supersession and result identity.
    if 'DatasetImportJob' in by_name:
        for field in ('dataset_name', 'version_label', 'dismissed', 'card_cancelled',
                      'superseded_by_id', 'dataset_version_id', 'target_dataset_id',
                      'target_branch_id', 'source_version_id', 'result_status'):
            by_name['DatasetImportJob']['fields'].pop(field)


def _models_at_0051() -> list[dict[str, object]]:
    from src.apps.plugin.core.database import normalize_database_models
    from backend.model_definitions import DATABASE_MODELS

    models = normalize_database_models(DATABASE_MODELS)
    by_name = {model['name']: model for model in models}
    _remove_after_0068_additions(by_name)
    by_name.pop('DatasetBlobGrant')
    by_name.pop('DatasetUploadOperation')
    by_name.pop('ManagedCodeRepositoryOperation')
    by_name.pop('ManagedSnapshotSource')
    by_name.pop('ProjectCreationIntent')
    # 0051 时期 0062 引入的 gang 执行表尚不存在。
    by_name.pop('TrainingGangExecution')
    # 0051 时期 0060/0061 为 TrainingJobAttempt 新增的两列尚不存在。
    by_name['TrainingJobAttempt']['fields'].pop('artifact_delivery_json')
    by_name['TrainingJobAttempt']['fields'].pop('artifact_cleanup_pending')
    # 0063 才为 TrainingJob 引入用户可见任务名与来源标记。
    by_name['TrainingJob']['fields'].pop('name')
    by_name['TrainingJob']['fields'].pop('name_source')
    # 0064 才引入代码分支/提交投影与快照上的提交引用列。
    by_name.pop('CodeBranch')
    by_name.pop('CodeCommit')
    by_name['CodeSnapshot']['fields'].pop('commit_id')
    by_name['CodeSnapshot']['fields'].pop('branch_name')
    # 0065 才引入平台自有 Git 凭据两张表。
    by_name.pop('GitAccessToken')
    by_name.pop('GitSshKey')
    # 0066 才引入数据集数据卡、配置与切分。
    by_name.pop('DatasetCard')
    by_name.pop('DatasetConfig')
    by_name.pop('DatasetSplit')
    # 0067 才引入外部数据集导入作业。
    by_name.pop('DatasetImportJob')
    # 0068 才合并入调度器 15 张表。
    for scheduler_model in (
        'GangMemberDispatchPlan', 'GangMemberStateFact', 'GangRendezvousPortLease',
        'GangRendezvousSecretBinding', 'GangSet', 'GpuAllocation', 'GpuDevice',
        'GpuResourcePool', 'GpuResourcePoolDevice', 'GpuResourcePoolNode',
        'JobAllocationGuard', 'MaintenanceDrainLease', 'NodeComputeGuard',
        'NodeComputeReservation', 'QueueEntry',
    ):
        by_name.pop(scheduler_model, None)
    # 0069 才为 HpoStudy 引入 approval_id。
    by_name['HpoStudy']['fields'].pop('approval_id', None)
    # 0070 才为 HpoTrial 引入 failure_code。
    by_name['HpoTrial']['fields'].pop('failure_code', None)
    # 0071 才为 TensorBoardSession 引入 prepare_attempt（重放幂等作用域计数）。
    by_name['TensorBoardSession']['fields'].pop('prepare_attempt', None)
    # 0081 才为日志分块与可靠回执引入数据库热正文 content_text。
    for log_model in ('TrainingJobLogChunk', 'TrainingReliableOutputReceipt'):
        if log_model in by_name:
            by_name[log_model]['fields'].pop('content_text', None)
            access = by_name[log_model].get('access')
            if isinstance(access, dict):
                for key in ('readable_fields', 'writable_fields'):
                    if key in access:
                        access[key] = [f for f in access[key] if f != 'content_text']
    # 0051 时期 provider 容量两表仍在（0059 才删），按历史快照补回。
    by_name.update(_removed_provider_capacity_models())
    by_name['PipelineRun']['fields'].pop('definition_snapshot')
    by_name['Project']['fields'].pop('membership_version')
    by_name['CodeRepository']['fields'].pop('web_url')
    return list(by_name.values())


def _models_at_0050() -> list[dict[str, object]]:
    models = _models_at_0051()
    snapshot = next(model for model in models if model["name"] == "CodeSnapshot")
    for field in ("commit_subject", "commit_author", "committed_at"):
        snapshot["fields"].pop(field)
    return models


def _models_at_0048() -> list[dict[str, object]]:
    models = _models_at_0050()
    by_name = {str(model["name"]): model for model in models}
    # 0048 时期仍包含 provider 容量两表（0059 才删除），按历史快照补回。
    by_name.update(_removed_provider_capacity_models())
    models = list(by_name.values())
    for model_name, fields in {
        "Project": ("default_resource_pool_name", "default_resource_pool_slug"),
        "PipelineRun": ("triggered_by_is_superuser",),
        "TrainingJob": ("workload_kind",),
        "UserResourcePool": (
            "gpu_cards_limit", "gpu_quotas_json", "runtime_instance_quotas_json",
            "runtime_instances_limit", "storage_quotas_json",
            "training_concurrency_limit", "workspace_concurrency_limit",
        ),
    }.items():
        for field in fields:
            by_name[model_name]["fields"].pop(field)
    for option in ("blank", "default"):
        by_name["CodeUploadPackage"]["fields"]["content_hash"].pop(option)
    return models


def _remove_log_ingest_idempotency(expected_by_name: dict[str, dict[str, object]]) -> None:
    for model_name in ("TrainingJobLogChunk", "TrainingJobMetric"):
        expected_by_name[model_name]["fields"].pop("idempotency_key")


def _remove_tensorboard_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for model_name, fields in {
        "ProfilerTraceSummary": ("idempotency_key",),
        "TensorBoardEventFile": ("idempotency_key", "version"),
        "TensorBoardProxyGrant": ("idempotency_key", "version"),
        "TensorBoardSession": ("idempotency_key", "version"),
        "TrackingTag": ("idempotency_key",),
    }.items():
        for field in fields:
            expected_by_name[model_name]["fields"].pop(field)


def _remove_tensorboard_prepare_claim(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in ("prepare_claim_token", "prepare_claimed_at"):
        expected_by_name["TensorBoardSession"]["fields"].pop(field)


def _remove_post_0027_idempotency_fields(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name["TrackingMetricSample"]["fields"].pop("write_idempotency_key")
    expected_by_name["ExperimentArchive"]["fields"].pop("idempotency_key")


def _remove_experiment_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in ("idempotency_key", "version"):
        expected_by_name["Experiment"]["fields"].pop(field)


def _remove_env_preset_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in ("idempotency_key", "version"):
        expected_by_name["EnvPreset"]["fields"].pop(field)
    for field in ("idempotency_key", "row_version"):
        expected_by_name["EnvPresetVersion"]["fields"].pop(field)


def _remove_wheelhouse_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in ("idempotency_key", "version"):
        expected_by_name["EnvWheelhouseBuild"]["fields"].pop(field)


def _remove_dataset_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for model_name, fields in {
        "Dataset": ("idempotency_key", "version"),
        "DatasetBlobReference": ("idempotency_key", "version"),
        "DatasetExternalImportLease": ("idempotency_key", "row_version"),
        "DatasetFile": ("idempotency_key",),
        "DatasetVersion": ("idempotency_key", "row_version"),
    }.items():
        for field in fields:
            expected_by_name[model_name]["fields"].pop(field)
    _remove_dataset_governance_durability(expected_by_name)


def _remove_dataset_governance_durability(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    for model_name in (
        "DatasetBranch", "DatasetProfile", "DatasetQualityResult",
        "DatasetQualityRule", "DatasetSchema", "DatasetSlice", "DatasetTag",
        "TrainingLineageEdge",
    ):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field, None)
    _remove_post_dataset_governance_additions(expected_by_name)


def _remove_post_dataset_governance_additions(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name["TrainingJobAttempt"]["fields"].pop("runner_resource_id", None)
    _remove_storage_accounting_models(expected_by_name)


def _remove_storage_accounting_models(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    for model_name in (
        "StorageAllocation",
        "StorageQuotaScope",
        "StorageReservation",
        "StorageProviderCapacityBatch",
        "StorageProviderCapacityCurrent",
        "StorageUsageCurrent",
        "StorageUsageLedger",
    ):
        expected_by_name.pop(model_name, None)


def _removed_provider_capacity_models() -> dict[str, dict[str, object]]:
    """按 0048 迁移快照重建 0059 删除的两张 provider 容量表定义。

    这两张表只服务于已下线的「外部存储核算 provider」协议：宿主 Port、
    注册表、插件 API 均已删除，训练侧也不再有读写方。它们从当前模型定义
    移除后，历史迁移断言仍需按当年快照比对，因此在这里固化原始定义。
    """
    from src.apps.plugin.core.database import normalize_database_models

    historical = [
        {
            'name': 'StorageProviderCapacityBatch',
            'table': 'storage_provider_capacity_batch',
            'fields': {
                'id': {'type': 'uuid', 'primary_key': True},
                'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True, 'index': True},
                'provider_plugin_id': {'type': 'str', 'max_length': 100, 'index': True},
                'generation': {'type': 'bigint', 'index': True},
                'content_sha256': {'type': 'str', 'max_length': 64},
                'fact_count': {'type': 'int'},
                'accounting_complete': {'type': 'bool', 'default': False, 'index': True},
                'created_at': {'type': 'datetime', 'auto_now_add': True},
            },
            'indexes': [
                {'fields': ['provider_plugin_id', 'generation'], 'name': 'storage_capacity_batch_gen_idx'},
            ],
        },
        {
            'name': 'StorageProviderCapacityCurrent',
            'table': 'storage_provider_capacity_current',
            'fields': {
                'id': {'type': 'uuid', 'primary_key': True},
                'version': {'type': 'bigint', 'default': 0},
                'idempotency_key': {'type': 'str', 'max_length': 160, 'unique': True},
                'capacity_key': {'type': 'str', 'max_length': 64, 'unique': True, 'index': True},
                'provider_plugin_id': {'type': 'str', 'max_length': 100, 'index': True},
                'generation': {'type': 'bigint', 'index': True},
                'scope_type': {'type': 'str', 'max_length': 24, 'index': True},
                'scope_id': {'type': 'str', 'max_length': 100, 'index': True},
                'source_type': {'type': 'str', 'max_length': 64, 'index': True},
                'physical_bytes': {'type': 'bigint', 'null': True},
                'inodes': {'type': 'bigint', 'null': True},
                'object_count': {'type': 'bigint', 'null': True},
                'version_count': {'type': 'bigint', 'null': True},
                'multipart_count': {'type': 'bigint', 'null': True},
                'accounting_complete': {'type': 'bool', 'default': False, 'index': True},
                'measured_at': {'type': 'datetime', 'index': True},
                'created_at': {'type': 'datetime', 'auto_now_add': True},
                'updated_at': {'type': 'datetime', 'auto_now': True},
            },
            'unique_together': [['provider_plugin_id', 'scope_type', 'scope_id', 'source_type']],
            'indexes': [
                {'fields': ['provider_plugin_id', 'generation'], 'name': 'storage_capacity_current_gen_idx'},
            ],
        },
    ]
    return {str(model['name']): model for model in normalize_database_models(historical)}


def _remove_provider_capacity_additions(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name.pop("StorageProviderCapacityBatch", None)
    expected_by_name.pop("StorageProviderCapacityCurrent", None)
    current_fields = expected_by_name["StorageUsageCurrent"]["fields"]
    current_fields.pop("physical_scope", None)
    current_fields["physical_bytes"] = {"type": "bigint"}
    current_fields["inodes"] = {"type": "bigint"}
    ledger_fields = expected_by_name["StorageUsageLedger"]["fields"]
    ledger_fields.pop("physical_scope", None)
    ledger_fields["physical_bytes"] = {"type": "bigint", "default": 0}
    ledger_fields["inodes"] = {"type": "bigint", "default": 0}


def _remove_observability_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    expected_by_name["TrainingJobTimelineEvent"]["fields"].pop("version")
    for field in ("idempotency_key", "version"):
        expected_by_name["TrainingFailureDiagnosis"]["fields"].pop(field)


def _remove_artifact_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for model_name, fields in {
        "Checkpoint": ("idempotency_key", "version"),
        "EvaluationResult": ("idempotency_key", "version"),
        "ModelVersion": ("idempotency_key", "row_version"),
        "TrainingArtifact": ("idempotency_key", "version"),
    }.items():
        for field in fields:
            expected_by_name[model_name]["fields"].pop(field)


def _remove_code_repository_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in ("external_id", "idempotency_key", "version"):
        expected_by_name["CodeRepository"]["fields"].pop(field)


def _remove_code_upload_admission_gate(expected_by_name: dict[str, dict[str, object]]) -> None:
    expected_by_name.pop("CodeUploadAdmissionGate")


def _remove_hpo_durability(expected_by_name: dict[str, dict[str, object]]) -> None:
    for field in (
        "controller_claim_id", "controller_claimed_at", "idempotency_key", "version",
    ):
        expected_by_name["HpoStudy"]["fields"].pop(field)
    for field in ("version", "write_idempotency_key"):
        expected_by_name["HpoTrial"]["fields"].pop(field)
    expected_by_name["HpoSearcherSnapshot"]["fields"].pop("idempotency_key")
    expected_by_name["HpoControllerTick"]["fields"].pop("write_idempotency_key")


def _remove_hpo_project_admission_gate(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name.pop("HpoProjectAdmissionGate")


def _remove_model_registry_durability(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name.pop("ModelRegistryAdmissionGate")
    expected_by_name["RegisteredModel"]["fields"].pop("version_sequence")
    for model_name in ("ModelAlias", "ModelCard", "ModelSignature"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    for field in ("version", "write_idempotency_key"):
        expected_by_name["ModelPromotionRequest"]["fields"].pop(field)


def _remove_project_management_durability(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    expected_by_name["Project"]["fields"].pop("idempotency_key")
    for field in ("idempotency_key", "version"):
        expected_by_name["ProjectMember"]["fields"].pop(field)
        expected_by_name["UserPoolResetRecord"]["fields"].pop(field)
    for model_name in (
        "TrainingAlertState", "TrainingNotificationPreference",
        "TrainingWebhookSubscription",
    ):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    for model_name in (
        "Pipeline", "PipelineCacheEntry", "PipelineConditional", "PipelineEdge",
        "PipelineRun", "PipelineStep", "PipelineStepContract", "PipelineStepRun",
    ):
        for field in ("idempotency_key", "row_version"):
            expected_by_name[model_name]["fields"].pop(field)
    _remove_tracking_durability(expected_by_name)
    _remove_dataset_governance_durability(expected_by_name)


def _remove_tracking_durability(
    expected_by_name: dict[str, dict[str, object]],
) -> None:
    for model_name in (
        "TrackingArtifactRef", "TrackingIngestBatch", "TrackingInputDataset",
        "TrackingParam", "TrackingTokenGrant",
    ):
        expected_by_name[model_name]["fields"].pop("idempotency_key")
    for model_name in ("TrackingMetricAgg", "TrackingRun"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    expected_by_name["TrackingTag"]["fields"].pop("version")
    expected_by_name["TrainingJobAttempt"]["fields"]["idempotency_key"].pop("unique")


def _latest_migration_models(plugin_root: Path) -> dict[str, set[str]]:
    migration_path = max((plugin_root / "backend" / "plugin_migrations").glob("[0-9]*.py"))
    state = _migration_assignments(migration_path).get("PLUGIN_MODEL_STATE")
    if not isinstance(state, list):
        raise AssertionError(f"{migration_path} 缺少 PLUGIN_MODEL_STATE")
    return {
        str(model["name"]): set(dict(model["fields"]))
        for model in state
    }


def _complete_v2_models() -> dict[str, set[str]]:
    return {
        "ExperimentReport": {"id", "project_id", "version", "idempotency_key"},
        "RunSavedView": {"id", "project_id", "version", "idempotency_key"},
        "RunComparisonSet": {"id", "project_id", "version", "idempotency_key"},
        "TrainingJobAttempt": {"id", "project_id", "version"},
        "JobOutboxEvent": {
            "id",
            "project_id",
            "version",
            "idempotency_key",
        },
    }


def test_v3_schema_gate_rejects_v2_cutover_without_durable_write_fields():
    from backend.v3_schema_gate import assert_v2_write_schema

    with pytest.raises(ValueError, match="ExperimentReport.*version"):
        assert_v2_write_schema(
            api_version=2,
            models={
                "ExperimentReport": {"id", "project_id"},
                "RunSavedView": {"id", "project_id"},
                "RunComparisonSet": {"id", "project_id"},
            },
        )


def test_v3_schema_gate_rejects_v2_cutover_without_migration_snapshot_fields():
    from backend.v3_schema_gate import assert_v2_write_schema

    complete_models = _complete_v2_models()

    with pytest.raises(ValueError, match="迁移快照"):
        assert_v2_write_schema(
            api_version=2,
            models=complete_models,
            migration_models={
                "ExperimentReport": {"id", "project_id", "version"},
                "RunSavedView": {"id", "project_id", "version", "idempotency_key"},
                "RunComparisonSet": {"id", "project_id", "version", "idempotency_key"},
                "TrainingJobAttempt": {"id", "project_id", "version"},
                "JobOutboxEvent": {
                    "id",
                    "project_id",
                    "version",
                    "idempotency_key",
                },
            },
        )


@pytest.mark.parametrize(
    ("model_name", "missing_field"),
    (
        ("TrainingJobAttempt", "version"),
        ("JobOutboxEvent", "version"),
        ("JobOutboxEvent", "idempotency_key"),
    ),
)
def test_v3_schema_gate_rejects_missing_dispatch_durability_field(
    model_name: str,
    missing_field: str,
):
    from backend.v3_schema_gate import assert_v2_write_schema

    incomplete_models = _complete_v2_models()
    incomplete_models[model_name] = incomplete_models[model_name] - {missing_field}

    with pytest.raises(ValueError, match=rf"{model_name}.*{missing_field}"):
        assert_v2_write_schema(
            api_version=2,
            models=incomplete_models,
            migration_models=_complete_v2_models(),
        )


def test_v3_schema_gate_applies_to_the_real_training_core_cutover_state():
    from backend.model_definitions import DATABASE_MODELS
    from backend.v3_schema_gate import assert_v2_write_schema

    plugin_root = Path(__file__).resolve().parents[1]
    models = {
        str(model["name"]): set(dict(model["fields"]))
        for model in DATABASE_MODELS
    }

    assert_v2_write_schema(
        api_version=2,
        models=models,
        migration_models=_latest_migration_models(plugin_root),
    )


def test_dispatch_durable_migration_is_exact():
    plugin_root = Path(__file__).resolve().parents[1]
    migration_dir = plugin_root / "backend" / "plugin_migrations"
    migrations = sorted(migration_dir.glob("[0-9][0-9][0-9][0-9]_auto_*.py"))
    generated = [path for path in migrations if path.name.startswith("0016_auto_")]

    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {
            "operation": "add_field",
            "model": "JobOutboxEvent",
            "field": "idempotency_key",
        },
        {
            "operation": "add_field",
            "model": "JobOutboxEvent",
            "field": "version",
        },
        {
            "operation": "add_field",
            "model": "TrainingJobAttempt",
            "field": "version",
        },
    ]

    migration_state = assignments["PLUGIN_MODEL_STATE"]
    state_by_name = {str(model["name"]): model for model in migration_state}
    assert state_by_name["TrainingJobAttempt"]["fields"]["version"] == {
        "type": "int",
        "default": 0,
    }
    assert state_by_name["JobOutboxEvent"]["fields"]["version"] == {
        "type": "int",
        "default": 0,
    }
    assert state_by_name["JobOutboxEvent"]["fields"]["idempotency_key"] == {
        "type": "str",
        "max_length": 128,
        "null": True,
        "unique": True,
    }



def test_notification_delivery_claim_migration_is_the_exact_idempotent_head():
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0017_auto_")]

    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {
            "operation": "create_model",
            "model": "TrainingNotificationDeliveryClaim",
        },
    ]
    expected_state = sorted(
        _models_at_0048(),
        key=lambda model: str(model["name"]),
    )
    expected_by_name = {str(model["name"]): model for model in expected_state}
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for model_name, fields in {
        "DatasetConsumptionProfile": ("idempotency_key", "version"),
        "RegisteredModel": ("idempotency_key", "version"),
        "RegisteredModelVersion": ("idempotency_key", "row_version"),
        "TrainingJob": ("auto_retry_handled_at",),
        "Project": ("version",),
        "UserResourcePool": ("idempotency_key", "version"),
        "TrainingProjectSecret": (
            "host_claim_generation", "host_claim_id", "host_claim_token",
            "idempotency_key", "version",
        ),
        "JobOutboxEvent": ("publish_claim_token", "publish_claimed_at"),
        "CodeSnapshot": ("idempotency_key", "version"),
        "CodeUploadPackage": ("idempotency_key", "version"),
        "TrainingJobLogChunk": ("idempotency_key",),
        "TrainingJobMetric": ("idempotency_key",),
    }.items():
        for field in fields:
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_durability_batch_migration_is_exact():
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0018_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "DatasetConsumptionProfile", "field": "idempotency_key"},
        {"operation": "add_field", "model": "DatasetConsumptionProfile", "field": "version"},
        {"operation": "add_field", "model": "RegisteredModel", "field": "idempotency_key"},
        {"operation": "add_field", "model": "RegisteredModel", "field": "version"},
        {"operation": "add_field", "model": "RegisteredModelVersion", "field": "idempotency_key"},
        {"operation": "add_field", "model": "RegisteredModelVersion", "field": "row_version"},
        {"operation": "add_field", "model": "TrainingJob", "field": "auto_retry_handled_at"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for field in ("idempotency_key", "version"):
        expected_by_name["UserResourcePool"]["fields"].pop(field)
    expected_by_name["Project"]["fields"].pop("version")
    for field in (
        "host_claim_generation", "host_claim_id", "host_claim_token",
        "idempotency_key", "version",
    ):
        expected_by_name["TrainingProjectSecret"]["fields"].pop(field)
    for field in ("publish_claim_token", "publish_claimed_at"):
        expected_by_name["JobOutboxEvent"]["fields"].pop(field)
    for model_name in ("CodeSnapshot", "CodeUploadPackage"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_submission_budget_migration_is_exact_and_generator_is_idempotent(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0019_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Project", "field": "version"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "idempotency_key"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "version"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for field in (
        "host_claim_generation", "host_claim_id", "host_claim_token",
        "idempotency_key", "version",
    ):
        expected_by_name["TrainingProjectSecret"]["fields"].pop(field)
    for field in ("publish_claim_token", "publish_claimed_at"):
        expected_by_name["JobOutboxEvent"]["fields"].pop(field)
    for model_name in ("CodeSnapshot", "CodeUploadPackage"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_project_secret_migration_is_exact_and_generator_is_idempotent(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0020_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrainingProjectSecret", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrainingProjectSecret", "field": "version"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for field in ("host_claim_generation", "host_claim_id", "host_claim_token"):
        expected_by_name["TrainingProjectSecret"]["fields"].pop(field)
    for field in ("publish_claim_token", "publish_claimed_at"):
        expected_by_name["JobOutboxEvent"]["fields"].pop(field)
    for model_name in ("CodeSnapshot", "CodeUploadPackage"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_project_secret_claim_migration_is_exact_and_generator_is_idempotent(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0021_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrainingProjectSecret", "field": "host_claim_generation"},
        {"operation": "add_field", "model": "TrainingProjectSecret", "field": "host_claim_id"},
        {"operation": "add_field", "model": "TrainingProjectSecret", "field": "host_claim_token"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for field in ("publish_claim_token", "publish_claimed_at"):
        expected_by_name["JobOutboxEvent"]["fields"].pop(field)
    for model_name in ("CodeSnapshot", "CodeUploadPackage"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_outbox_publish_claim_migration_is_exact_and_generator_is_idempotent(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0022_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "JobOutboxEvent", "field": "publish_claim_token"},
        {"operation": "add_field", "model": "JobOutboxEvent", "field": "publish_claimed_at"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    for model_name in ("CodeSnapshot", "CodeUploadPackage"):
        for field in ("idempotency_key", "version"):
            expected_by_name[model_name]["fields"].pop(field)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_code_snapshot_concurrency_migration_is_exact(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0023_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "CodeSnapshot", "field": "idempotency_key"},
        {"operation": "add_field", "model": "CodeSnapshot", "field": "version"},
        {"operation": "add_field", "model": "CodeUploadPackage", "field": "idempotency_key"},
        {"operation": "add_field", "model": "CodeUploadPackage", "field": "version"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name.pop("ExperimentArchiveClaim")
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_archive_claim_migration_is_exact(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0024_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "ExperimentArchiveClaim"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_log_ingest_idempotency(expected_by_name)
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_log_ingest_idempotency_migration_is_exact(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0025_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrainingJobLogChunk", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrainingJobMetric", "field": "idempotency_key"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_tensorboard_durability(expected_by_name)
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_tensorboard_durability_migration_is_exact(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0026_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "ProfilerTraceSummary", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TensorBoardEventFile", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TensorBoardEventFile", "field": "version"},
        {"operation": "add_field", "model": "TensorBoardProxyGrant", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TensorBoardProxyGrant", "field": "version"},
        {"operation": "add_field", "model": "TensorBoardSession", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TensorBoardSession", "field": "version"},
        {"operation": "add_field", "model": "TrackingTag", "field": "idempotency_key"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_tensorboard_prepare_claim(expected_by_name)
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_tensorboard_prepare_claim_migration_is_exact(tmp_path):
    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0027_auto_")]
    assert len(generated) == 1
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TensorBoardSession", "field": "prepare_claim_token"},
        {"operation": "add_field", "model": "TensorBoardSession", "field": "prepare_claimed_at"},
    ]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_post_0027_idempotency_fields(expected_by_name)
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )


def test_v3_tracking_metric_host_idempotency_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0028_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0027_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [{
        "operation": "add_field",
        "model": "TrackingMetricSample",
        "field": "write_idempotency_key",
    }]
    expected_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    expected_by_name["ExperimentArchive"]["fields"].pop("idempotency_key")
    _remove_experiment_durability(expected_by_name)
    _remove_env_preset_durability(expected_by_name)
    _remove_wheelhouse_durability(expected_by_name)
    _remove_dataset_durability(expected_by_name)
    _remove_observability_durability(expected_by_name)
    _remove_artifact_durability(expected_by_name)
    _remove_code_repository_durability(expected_by_name)
    _remove_code_upload_admission_gate(expected_by_name)
    _remove_hpo_durability(expected_by_name)
    _remove_hpo_project_admission_gate(expected_by_name)
    _remove_model_registry_durability(expected_by_name)
    _remove_project_management_durability(expected_by_name)
    assert assignments["PLUGIN_MODEL_STATE"] == sorted(
        expected_by_name.values(), key=lambda model: str(model["name"]),
    )

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration(
        "training-core", tmp_path, assignments["PLUGIN_MODEL_STATE"],
    ) == ""


def test_v3_tensorboard_prepare_attempt_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0071_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0070_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [{
        "operation": "add_field",
        "model": "TensorBoardSession",
        "field": "prepare_attempt",
    }]
    state_by_name = {
        str(model["name"]): model for model in assignments["PLUGIN_MODEL_STATE"]
    }
    assert state_by_name["TensorBoardSession"]["fields"]["prepare_attempt"] == {
        "type": "int", "default": 0,
    }

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration(
        "training-core", tmp_path, assignments["PLUGIN_MODEL_STATE"],
    ) == ""


def test_v3_experiment_archive_idempotency_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0029_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0028_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [{
        "operation": "add_field",
        "model": "ExperimentArchive",
        "field": "idempotency_key",
    }]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_experiment_durability(current_by_name)
    _remove_env_preset_durability(current_by_name)
    _remove_wheelhouse_durability(current_by_name)
    _remove_dataset_durability(current_by_name)
    _remove_observability_durability(current_by_name)
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration(
        "training-core", tmp_path, current_state,
    ) == ""


def test_v3_experiment_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0030_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0029_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Experiment", "field": "idempotency_key"},
        {"operation": "add_field", "model": "Experiment", "field": "version"},
    ]
    current_state = sorted(
        _models_at_0048(), key=lambda model: str(model["name"]),
    )
    current_by_name = {str(model["name"]): model for model in current_state}
    _remove_env_preset_durability(current_by_name)
    _remove_wheelhouse_durability(current_by_name)
    _remove_dataset_durability(current_by_name)
    _remove_observability_durability(current_by_name)
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state

    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration(
        "training-core", tmp_path, current_state,
    ) == ""


def test_v3_env_preset_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0031_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0030_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "EnvPreset", "field": "idempotency_key"},
        {"operation": "add_field", "model": "EnvPreset", "field": "version"},
        {"operation": "add_field", "model": "EnvPresetVersion", "field": "idempotency_key"},
        {"operation": "add_field", "model": "EnvPresetVersion", "field": "row_version"},
    ]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_wheelhouse_durability(current_by_name)
    _remove_dataset_durability(current_by_name)
    _remove_observability_durability(current_by_name)
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_dataset_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0033_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0032_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Dataset", "field": "idempotency_key"},
        {"operation": "add_field", "model": "Dataset", "field": "version"},
        {"operation": "add_field", "model": "DatasetBlobReference", "field": "idempotency_key"},
        {"operation": "add_field", "model": "DatasetBlobReference", "field": "version"},
        {"operation": "add_field", "model": "DatasetExternalImportLease", "field": "idempotency_key"},
        {"operation": "add_field", "model": "DatasetExternalImportLease", "field": "row_version"},
        {"operation": "add_field", "model": "DatasetFile", "field": "idempotency_key"},
        {"operation": "add_field", "model": "DatasetVersion", "field": "idempotency_key"},
        {"operation": "add_field", "model": "DatasetVersion", "field": "row_version"},
    ]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_observability_durability(current_by_name)
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_wheelhouse_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0032_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0031_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "EnvWheelhouseBuild", "field": "idempotency_key"},
        {"operation": "add_field", "model": "EnvWheelhouseBuild", "field": "version"},
    ]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_dataset_durability(current_by_name)
    _remove_observability_durability(current_by_name)
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_observability_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0034_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0033_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrainingFailureDiagnosis", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrainingFailureDiagnosis", "field": "version"},
        {"operation": "add_field", "model": "TrainingJobTimelineEvent", "field": "version"},
    ]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_artifact_durability(current_by_name)
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_artifact_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0035_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0034_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Checkpoint", "field": "idempotency_key"},
        {"operation": "add_field", "model": "Checkpoint", "field": "version"},
        {"operation": "add_field", "model": "EvaluationResult", "field": "idempotency_key"},
        {"operation": "add_field", "model": "EvaluationResult", "field": "version"},
        {"operation": "add_field", "model": "ModelVersion", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ModelVersion", "field": "row_version"},
        {"operation": "add_field", "model": "TrainingArtifact", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrainingArtifact", "field": "version"},
    ]
    current_by_name = {
        str(model["name"]): copy.deepcopy(model)
        for model in _models_at_0048()
    }
    _remove_code_repository_durability(current_by_name)
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_code_repository_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0036_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0035_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "CodeRepository", "field": "external_id"},
        {"operation": "add_field", "model": "CodeRepository", "field": "idempotency_key"},
        {"operation": "add_field", "model": "CodeRepository", "field": "version"},
    ]
    current_by_name = {
        str(model["name"]): model for model in _models_at_0048()
    }
    _remove_code_upload_admission_gate(current_by_name)
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_code_upload_admission_gate_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0037_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0036_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "CodeUploadAdmissionGate"},
    ]
    current_by_name = {
        str(model["name"]): model for model in _models_at_0048()
    }
    _remove_hpo_durability(current_by_name)
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_hpo_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0038_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0037_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "HpoControllerTick", "field": "write_idempotency_key"},
        {"operation": "add_field", "model": "HpoSearcherSnapshot", "field": "idempotency_key"},
        {"operation": "add_field", "model": "HpoStudy", "field": "controller_claim_id"},
        {"operation": "add_field", "model": "HpoStudy", "field": "controller_claimed_at"},
        {"operation": "add_field", "model": "HpoStudy", "field": "idempotency_key"},
        {"operation": "add_field", "model": "HpoStudy", "field": "version"},
        {"operation": "add_field", "model": "HpoTrial", "field": "version"},
        {"operation": "add_field", "model": "HpoTrial", "field": "write_idempotency_key"},
    ]
    current_by_name = {
        str(model["name"]): model for model in _models_at_0048()
    }
    _remove_hpo_project_admission_gate(current_by_name)
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_hpo_project_admission_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0039_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0038_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "HpoProjectAdmissionGate"},
    ]
    current_by_name = {
        str(model["name"]): model for model in _models_at_0048()
    }
    _remove_model_registry_durability(current_by_name)
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_model_registry_durability_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0040_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0039_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "ModelRegistryAdmissionGate"},
        {"operation": "add_field", "model": "ModelAlias", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ModelAlias", "field": "version"},
        {"operation": "add_field", "model": "ModelCard", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ModelCard", "field": "version"},
        {"operation": "add_field", "model": "ModelPromotionRequest", "field": "version"},
        {
            "operation": "add_field",
            "model": "ModelPromotionRequest",
            "field": "write_idempotency_key",
        },
        {"operation": "add_field", "model": "ModelSignature", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ModelSignature", "field": "version"},
        {"operation": "add_field", "model": "RegisteredModel", "field": "version_sequence"},
    ]
    current_by_name = {
        str(model["name"]): model for model in _models_at_0048()
    }
    _remove_project_management_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_project_management_durability_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0041_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0040_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Project", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ProjectMember", "field": "idempotency_key"},
        {"operation": "add_field", "model": "ProjectMember", "field": "version"},
        {
            "operation": "add_field",
            "model": "UserPoolResetRecord",
            "field": "idempotency_key",
        },
        {"operation": "add_field", "model": "UserPoolResetRecord", "field": "version"},
    ]
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    for model_name in (
        "TrainingAlertState", "TrainingNotificationPreference",
        "TrainingWebhookSubscription",
    ):
        for field in ("idempotency_key", "version"):
            current_by_name[model_name]["fields"].pop(field)
    for model_name in (
        "Pipeline", "PipelineCacheEntry", "PipelineConditional", "PipelineEdge",
        "PipelineRun", "PipelineStep", "PipelineStepContract", "PipelineStepRun",
    ):
        for field in ("idempotency_key", "row_version"):
            current_by_name[model_name]["fields"].pop(field)
    _remove_tracking_durability(current_by_name)
    _remove_dataset_governance_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_notification_durability_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0042_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0041_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrainingAlertState", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrainingAlertState", "field": "version"},
        {
            "operation": "add_field", "model": "TrainingNotificationPreference",
            "field": "idempotency_key",
        },
        {
            "operation": "add_field", "model": "TrainingNotificationPreference",
            "field": "version",
        },
        {
            "operation": "add_field", "model": "TrainingWebhookSubscription",
            "field": "idempotency_key",
        },
        {
            "operation": "add_field", "model": "TrainingWebhookSubscription",
            "field": "version",
        },
    ]
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    for model_name in (
        "Pipeline", "PipelineCacheEntry", "PipelineConditional", "PipelineEdge",
        "PipelineRun", "PipelineStep", "PipelineStepContract", "PipelineStepRun",
    ):
        for field in ("idempotency_key", "row_version"):
            current_by_name[model_name]["fields"].pop(field)
    _remove_tracking_durability(current_by_name)
    _remove_dataset_governance_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_pipeline_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0043_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0042_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    expected_operations = []
    for model_name in (
        "Pipeline", "PipelineCacheEntry", "PipelineConditional", "PipelineEdge",
        "PipelineRun", "PipelineStep", "PipelineStepContract", "PipelineStepRun",
    ):
        for field in ("idempotency_key", "row_version"):
            expected_operations.append({
                "operation": "add_field", "model": model_name, "field": field,
            })
    assert assignments["OPERATIONS"] == expected_operations
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    _remove_tracking_durability(current_by_name)
    _remove_dataset_governance_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_tracking_durability_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0044_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0043_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "TrackingArtifactRef", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingIngestBatch", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingInputDataset", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingMetricAgg", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingMetricAgg", "field": "version"},
        {"operation": "add_field", "model": "TrackingParam", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingRun", "field": "idempotency_key"},
        {"operation": "add_field", "model": "TrackingRun", "field": "version"},
        {"operation": "add_field", "model": "TrackingTag", "field": "version"},
        {"operation": "add_field", "model": "TrackingTokenGrant", "field": "idempotency_key"},
        {"operation": "alter_field", "model": "TrainingJobAttempt", "field": "idempotency_key"},
    ]
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    _remove_dataset_governance_durability(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_dataset_governance_durability_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0045_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0044_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    expected_operations = []
    for model_name in (
        "DatasetBranch", "DatasetProfile", "DatasetQualityResult",
        "DatasetQualityRule", "DatasetSchema", "DatasetSlice", "DatasetTag",
        "TrainingLineageEdge",
    ):
        for field in ("idempotency_key", "version"):
            expected_operations.append({
                "operation": "add_field", "model": model_name, "field": field,
            })
    assert assignments["OPERATIONS"] == expected_operations
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    _remove_post_dataset_governance_additions(current_by_name)
    current_state = sorted(current_by_name.values(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_runner_execution_recovery_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0046_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0045_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [{
        "operation": "add_field",
        "model": "TrainingJobAttempt",
        "field": "runner_resource_id",
    }]
    current_state = sorted(
        _models_at_0048(), key=lambda model: str(model["name"]),
    )
    current_by_name = {
        str(model["name"]): model for model in current_state
    }
    _remove_storage_accounting_models(current_by_name)
    previous_state = sorted(
        current_by_name.values(), key=lambda model: str(model["name"]),
    )
    assert assignments["PLUGIN_MODEL_STATE"] == previous_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, previous_state) == ""


def test_v3_storage_accounting_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0047_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0046_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [_previous_migration_stem(migrations, generated[0])]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "StorageAllocation"},
        {"operation": "create_model", "model": "StorageQuotaScope"},
        {"operation": "create_model", "model": "StorageReservation"},
        {"operation": "create_model", "model": "StorageUsageCurrent"},
        {"operation": "create_model", "model": "StorageUsageLedger"},
    ]
    current_by_name = {
        str(model["name"]): model
        for model in _models_at_0048()
    }
    _remove_provider_capacity_additions(current_by_name)
    current_state = sorted(
        current_by_name.values(), key=lambda model: str(model["name"]),
    )
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_provider_capacity_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob(
            "[0-9][0-9][0-9][0-9]_auto_*.py"
        )
    )
    generated = [path for path in migrations if path.name.startswith("0048_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0047_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == [
        _previous_migration_stem(migrations, generated[0])
    ]
    assert assignments["OPERATIONS"] == [
        {"operation": "create_model", "model": "StorageProviderCapacityBatch"},
        {"operation": "create_model", "model": "StorageProviderCapacityCurrent"},
        {"operation": "add_field", "model": "StorageUsageCurrent", "field": "physical_scope"},
        {"operation": "alter_field", "model": "StorageUsageCurrent", "field": "inodes"},
        {"operation": "alter_field", "model": "StorageUsageCurrent", "field": "physical_bytes"},
        {"operation": "add_field", "model": "StorageUsageLedger", "field": "physical_scope"},
        {"operation": "alter_field", "model": "StorageUsageLedger", "field": "inodes"},
        {"operation": "alter_field", "model": "StorageUsageLedger", "field": "physical_bytes"},
    ]
    current_state = sorted(
        _models_at_0048(),
        key=lambda model: str(model["name"]),
    )
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_project_resource_pool_defaults_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0049_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0048_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == ["0048_auto_20260720_053446"]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "Project", "field": "default_resource_pool_name"},
        {"operation": "add_field", "model": "Project", "field": "default_resource_pool_slug"},
    ]
    current_state = _models_at_0048()
    current_by_name = {str(model["name"]): model for model in current_state}
    models_at_0050 = {str(model["name"]): model for model in _models_at_0050()}
    for field in ("default_resource_pool_name", "default_resource_pool_slug"):
        current_by_name["Project"]["fields"][field] = models_at_0050["Project"]["fields"][field]
    current_state = sorted(current_state, key=lambda model: str(model["name"]))
    assert normalize_database_models(assignments["PLUGIN_MODEL_STATE"]) == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_resource_limits_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0050_auto_")]
    assert len(generated) == 1
    assert _previous_migration_stem(migrations, generated[0]).startswith("0049_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == ["0049_auto_20260826_172449"]
    assert assignments["OPERATIONS"] == [
        {"operation": "alter_field", "model": "CodeUploadPackage", "field": "content_hash"},
        {"operation": "add_field", "model": "PipelineRun", "field": "triggered_by_is_superuser"},
        {"operation": "add_field", "model": "TrainingJob", "field": "workload_kind"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "gpu_cards_limit"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "gpu_quotas_json"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "runtime_instance_quotas_json"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "runtime_instances_limit"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "storage_quotas_json"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "training_concurrency_limit"},
        {"operation": "add_field", "model": "UserResourcePool", "field": "workspace_concurrency_limit"},
    ]
    current_state = sorted(_models_at_0050(), key=lambda model: str(model["name"]))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""


def test_v3_code_snapshot_commit_metadata_migration_is_exact_and_generator_is_idempotent(
    tmp_path,
):
    from src.apps.plugin.core.migrations import generate_plugin_model_migration

    plugin_root = Path(__file__).resolve().parents[1]
    migrations = sorted(
        (plugin_root / "backend" / "plugin_migrations").glob("[0-9][0-9][0-9][0-9]_auto_*.py")
    )
    generated = [path for path in migrations if path.name.startswith("0051_auto_")]
    assert len(generated) == 1
    assert generated[0].name == "0051_auto_20261023_101853.py"
    assert _previous_migration_stem(migrations, generated[0]).startswith("0050_auto_")
    assignments = _migration_assignments(generated[0])
    assert assignments["DEPENDENCIES"] == ["0050_auto_20260917_105605"]
    assert _previous_migration_stem(migrations, generated[0]) == assignments["DEPENDENCIES"][0]
    assert assignments["OPERATIONS"] == [
        {"operation": "add_field", "model": "CodeSnapshot", "field": "commit_author"},
        {"operation": "add_field", "model": "CodeSnapshot", "field": "commit_subject"},
        {"operation": "add_field", "model": "CodeSnapshot", "field": "committed_at"},
    ]
    current_state = sorted(_models_at_0051(), key=lambda model: str(model['name']))
    assert assignments["PLUGIN_MODEL_STATE"] == current_state
    state_by_name = {str(model["name"]): model for model in current_state}
    assert {
        field: state_by_name["CodeSnapshot"]["fields"][field]
        for field in ("commit_subject", "commit_author", "committed_at")
    } == {
        "commit_subject": {"type": "str", "max_length": 1000, "default": ""},
        "commit_author": {"type": "str", "max_length": 255, "default": ""},
        "committed_at": {"type": "datetime", "null": True},
    }
    copied_migration_dir = tmp_path / "backend" / "plugin_migrations"
    copied_migration_dir.mkdir(parents=True)
    shutil.copy2(generated[0], copied_migration_dir / generated[0].name)
    assert generate_plugin_model_migration("training-core", tmp_path, current_state) == ""
    assert list(copied_migration_dir.iterdir()) == [copied_migration_dir / generated[0].name]


@pytest.mark.parametrize('filename,dependency,operations', [
    ('0052_auto_project_membership_version.py', '0051_auto_20261023_101853', [
        {'operation': 'add_field', 'model': 'Project', 'field': 'membership_version'},
    ]),
    ('0053_auto_code_repository_web_url.py', '0052_auto_project_membership_version', [
        {'operation': 'add_field', 'model': 'CodeRepository', 'field': 'web_url'},
    ]),
    ('0054_auto_managed_repository_operation.py', '0053_auto_code_repository_web_url', [
        {'operation': 'create_model', 'model': 'ManagedCodeRepositoryOperation'},
    ]),
    ('0055_auto_managed_snapshot_source.py', '0054_auto_managed_repository_operation', [
        {'operation': 'create_model', 'model': 'ManagedSnapshotSource'},
    ]),
    ('0056_auto_20261027_213224.py', '0055_auto_managed_snapshot_source', [
        {'operation': 'create_model', 'model': 'ProjectCreationIntent'},
    ]),
    ('0057_auto_pipeline_run_definition.py', '0056_auto_20261027_213224', [
        {'operation': 'add_field', 'model': 'PipelineRun', 'field': 'definition_snapshot'},
    ]),
    ('0058_auto_20261103_191923.py', '0057_auto_pipeline_run_definition', [
        {'operation': 'create_model', 'model': 'DatasetBlobGrant'},
        {'operation': 'create_model', 'model': 'DatasetUploadOperation'},
    ]),
    ('0059_auto_20261120_090317.py', '0058_auto_20261103_191923', [
        {'operation': 'delete_model', 'model': 'StorageProviderCapacityBatch'},
        {'operation': 'delete_model', 'model': 'StorageProviderCapacityCurrent'},
    ]),
    ('0060_auto_20261120_212133.py', '0059_auto_20261120_090317', [
        {'operation': 'add_field', 'model': 'TrainingJobAttempt', 'field': 'artifact_delivery_json'},
    ]),
    ('0061_auto_20261121_052022.py', '0060_auto_20261120_212133', [
        {'operation': 'add_field', 'model': 'TrainingJobAttempt', 'field': 'artifact_cleanup_pending'},
    ]),
    ('0062_auto_20261121_152042.py', '0061_auto_20261121_052022', [
        {'operation': 'create_model', 'model': 'TrainingGangExecution'},
    ]),
    ('0063_auto_20261124_201502.py', '0062_auto_20261121_152042', [
        {'operation': 'add_field', 'model': 'TrainingJob', 'field': 'name'},
        {'operation': 'add_field', 'model': 'TrainingJob', 'field': 'name_source'},
    ]),
    ('0064_auto_20261125_004008.py', '0063_auto_20261124_201502', [
        {'operation': 'create_model', 'model': 'CodeBranch'},
        {'operation': 'create_model', 'model': 'CodeCommit'},
        {'operation': 'add_field', 'model': 'CodeSnapshot', 'field': 'branch_name'},
        {'operation': 'add_field', 'model': 'CodeSnapshot', 'field': 'commit_id'},
    ]),
    ('0065_auto_20261125_023114.py', '0064_auto_20261125_004008', [
        {'operation': 'create_model', 'model': 'GitAccessToken'},
        {'operation': 'create_model', 'model': 'GitSshKey'},
    ]),
    ('0066_auto_20261125_025805.py', '0065_auto_20261125_023114', [
        {'operation': 'create_model', 'model': 'DatasetCard'},
        {'operation': 'create_model', 'model': 'DatasetConfig'},
        {'operation': 'create_model', 'model': 'DatasetSplit'},
    ]),
    ('0067_auto_20261125_030750.py', '0066_auto_20261125_025805', [
        {'operation': 'create_model', 'model': 'DatasetImportJob'},
    ]),
    ('0068_auto_20261210_142410.py', '0067_auto_20261125_030750', [
        {'operation': 'create_model', 'model': 'GangMemberDispatchPlan'},
        {'operation': 'create_model', 'model': 'GangMemberStateFact'},
        {'operation': 'create_model', 'model': 'GangRendezvousPortLease'},
        {'operation': 'create_model', 'model': 'GangRendezvousSecretBinding'},
        {'operation': 'create_model', 'model': 'GangSet'},
        {'operation': 'create_model', 'model': 'GpuAllocation'},
        {'operation': 'create_model', 'model': 'GpuDevice'},
        {'operation': 'create_model', 'model': 'GpuResourcePool'},
        {'operation': 'create_model', 'model': 'GpuResourcePoolDevice'},
        {'operation': 'create_model', 'model': 'GpuResourcePoolNode'},
        {'operation': 'create_model', 'model': 'JobAllocationGuard'},
        {'operation': 'create_model', 'model': 'MaintenanceDrainLease'},
        {'operation': 'create_model', 'model': 'NodeComputeGuard'},
        {'operation': 'create_model', 'model': 'NodeComputeReservation'},
        {'operation': 'create_model', 'model': 'QueueEntry'},
    ]),
])
def test_managed_repository_and_snapshot_migrations_are_exact(tmp_path, filename, dependency, operations):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS

    plugin_root = Path(__file__).resolve().parents[1]
    migration = plugin_root / 'backend' / 'plugin_migrations' / filename
    assignments = _migration_assignments(migration)
    assert assignments['PLUGIN_ID'] == 'training-core'
    assert assignments['DEPENDENCIES'] == [dependency]
    assert assignments['OPERATIONS'] == operations
    expected = {model['name']: model for model in normalize_database_models(DATABASE_MODELS)}
    number = int(filename[:4])
    assert number <= 68  # this table covers the historical 0052–0068 series
    _remove_after_0068_additions(expected)
    # 0068 起调度器子包（原 training-scheduler 插件，2026-12 并入 training-core）
    # 的 15 张模型表由同一迁移链物化，快照必须包含它们的完整定义。
    if number >= 68:
        from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

        expected.update(
            {
                model['name']: model
                for model in normalize_database_models(SCHEDULER_DATABASE_MODELS)
            }
        )
    if number < 69:
        expected['HpoStudy']['fields'].pop('approval_id', None)
    if number < 70:
        expected['HpoTrial']['fields'].pop('failure_code', None)
    if number < 71:
        expected['TensorBoardSession']['fields'].pop('prepare_attempt', None)
    if number < 81:
        for log_model in ('TrainingJobLogChunk', 'TrainingReliableOutputReceipt'):
            if log_model in expected:
                expected[log_model]['fields'].pop('content_text', None)
                access = expected[log_model].get('access')
                if isinstance(access, dict):
                    for key in ('readable_fields', 'writable_fields'):
                        if key in access:
                            access[key] = [f for f in access[key] if f != 'content_text']
    # 0059 删除了仅服务于已下线的外部存储核算 provider 协议的两张容量表。
    # 0059 之前的历史快照仍带有它们，按「历史版本重建」语义补回原定义；
    # 0059 及之后的快照已不含这两表，不能再补。
    if number < 59:
        expected.update(_removed_provider_capacity_models())
    if number < 63:
        expected['TrainingJob']['fields'].pop('name')
        expected['TrainingJob']['fields'].pop('name_source')
    if number < 64:
        expected.pop('CodeBranch')
        expected.pop('CodeCommit')
        expected['CodeSnapshot']['fields'].pop('commit_id')
        expected['CodeSnapshot']['fields'].pop('branch_name')
    if number < 65:
        expected.pop('GitAccessToken')
        expected.pop('GitSshKey')
    if number < 66:
        expected.pop('DatasetCard')
        expected.pop('DatasetConfig')
        expected.pop('DatasetSplit')
    if number < 67:
        expected.pop('DatasetImportJob')
    if number < 62:
        expected.pop('TrainingGangExecution')
    if number < 61:
        expected['TrainingJobAttempt']['fields'].pop('artifact_cleanup_pending')
    if number < 60:
        expected['TrainingJobAttempt']['fields'].pop('artifact_delivery_json')
    if number < 58:
        expected.pop('DatasetBlobGrant')
        expected.pop('DatasetUploadOperation')
    if number < 57:
        expected['PipelineRun']['fields'].pop('definition_snapshot')
    if number < 56:
        expected.pop('ProjectCreationIntent')
    if number < 55:
        expected.pop('ManagedSnapshotSource')
    if number < 54:
        expected.pop('ManagedCodeRepositoryOperation')
    if number < 53:
        expected['CodeRepository']['fields'].pop('web_url')
    expected_state = sorted(expected.values(), key=lambda model: model['name'])
    actual_state = sorted(normalize_database_models(assignments['PLUGIN_MODEL_STATE']), key=lambda model: model['name'])
    assert actual_state == expected_state
    directory = tmp_path / 'backend' / 'plugin_migrations'
    directory.mkdir(parents=True)
    shutil.copy2(migration, directory / filename)
    assert generate_plugin_model_migration('training-core', tmp_path, expected_state) == ''
    assert list(directory.iterdir()) == [directory / filename]


def test_project_multiple_resource_pool_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import _safe_model_state, build_model_migration_operations, generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    migration_dir = Path(__file__).resolve().parents[1] / 'backend' / 'plugin_migrations'
    prior, current = next(migration_dir.glob('0081_auto_*.py')), next(migration_dir.glob('0082_auto_*.py'))
    old = _migration_assignments(prior)['PLUGIN_MODEL_STATE']
    migration = _migration_assignments(current)
    expected = _safe_model_state(DATABASE_MODELS + SCHEDULER_DATABASE_MODELS)
    expected_by_name = {model['name']: model for model in expected}
    _remove_after_0083_additions(expected_by_name)
    _remove_dataset_prefix_index(expected_by_name)
    expected = sorted(expected_by_name.values(), key=lambda model: model['name'])
    assert normalize_database_models(migration['PLUGIN_MODEL_STATE']) == normalize_database_models(expected)
    assert migration['DEPENDENCIES'] == [prior.stem]
    assert migration['OPERATIONS'] == [{'operation': 'add_field', 'model': 'Project', 'field': 'default_resource_pools_json'}]
    assert migration['PLUGIN_MODEL_STATE'] == expected
    assert build_model_migration_operations(old, expected) == migration['OPERATIONS']
    project = next(model for model in expected if model['name'] == 'Project')
    assert project['fields']['default_resource_pools_json'] == {'type': 'json', 'null': True}
    target = tmp_path / 'backend' / 'plugin_migrations'
    target.mkdir(parents=True)
    shutil.copy2(current, target / current.name)
    assert generate_plugin_model_migration('training-core', tmp_path, expected) == ''
    assert list(target.iterdir()) == [target / current.name]


def test_dataset_path_prefix_migration_is_exact_and_generator_is_idempotent(tmp_path):
    from src.apps.plugin.core.database import normalize_database_models
    from src.apps.plugin.core.migrations import build_model_migration_operations, generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    directory = Path(__file__).resolve().parents[1] / 'backend' / 'plugin_migrations'
    previous = next(directory.glob('0082_auto_*.py'))
    current = next(directory.glob('0083_auto_*.py'))
    prior_state = _migration_assignments(previous)['PLUGIN_MODEL_STATE']
    migration = _migration_assignments(current)
    expected = copy.deepcopy(prior_state)
    model = next(item for item in expected if item['name'] == 'DatasetFile')
    model['indexes'].append({'fields': ['version_id', 'path'], 'name': 'dataset_file_version_path_pattern_idx',
                             'opclasses': ['uuid_ops', 'varchar_pattern_ops']})
    assert migration['DEPENDENCIES'] == [previous.stem]
    assert migration['OPERATIONS'] == [{'operation': 'alter_indexes', 'model': 'DatasetFile'}]
    assert migration['PLUGIN_MODEL_STATE'] == expected
    assert build_model_migration_operations(prior_state, expected) == migration['OPERATIONS']
    from src.apps.plugin.core.migrations import _safe_model_state
    declared_by_name = {model['name']: model for model in _safe_model_state(DATABASE_MODELS + SCHEDULER_DATABASE_MODELS)}
    _remove_after_0083_additions(declared_by_name)
    declared = sorted(declared_by_name.values(), key=lambda m: m['name'])
    assert expected == declared
    assert normalize_database_models(expected) == normalize_database_models(declared)
    target = tmp_path / 'backend' / 'plugin_migrations'
    target.mkdir(parents=True)
    shutil.copy2(current, target / current.name)
    assert generate_plugin_model_migration('training-core', tmp_path, declared) == ''
    assert list(target.iterdir()) == [target / current.name]


@pytest.mark.parametrize(('number', 'operations'), [
    (84, [{'operation': 'create_model', 'model': 'DatasetRunnerArchive'}]),
    (85, [{'operation': 'add_field', 'model': 'DatasetUploadOperation', 'field': 'total_files'}]),
    (86, [
        {'operation': 'create_model', 'model': 'TrainingReliableOutputBatchReceipt'},
        *[{'operation': 'add_field', 'model': 'TrainingReliableOutputCursor', 'field': field}
          for field in ('metric_next_sequence', 'old_last_seq', 'stdout_diagnostic_tail')],
    ]),
    (87, [
        {'operation': 'add_field', 'model': 'TrainingReliableOutputCursor', 'field': field}
        for field in ('stderr_gap_end_offset', 'stdout_gap_end_offset')
    ]),
])
def test_recent_output_and_archive_migrations_are_exact(tmp_path, number, operations):
    from src.apps.plugin.core.migrations import _safe_model_state, build_model_migration_operations, generate_plugin_model_migration
    from backend.model_definitions import DATABASE_MODELS
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS

    root = Path(__file__).resolve().parents[1] / 'backend' / 'plugin_migrations'
    old_path = next(root.glob(f'{number - 1:04d}_*.py'))
    path = next(root.glob(f'{number:04d}_*.py'))
    earlier = _migration_assignments(old_path)['PLUGIN_MODEL_STATE']
    stored = _migration_assignments(path)
    live = _safe_model_state(DATABASE_MODELS + SCHEDULER_DATABASE_MODELS)
    by_name = {model['name']: model for model in live}
    _project_latest_access_to_0087(by_name)
    for threshold, undo in ((87, _remove_0087_additions), (86, _remove_0086_additions), (85, _remove_0085_additions)):
        if number < threshold:
            undo(by_name)
    expected = sorted(by_name.values(), key=lambda model: model['name'])
    assert stored['DEPENDENCIES'] == [old_path.stem]
    assert stored['OPERATIONS'] == operations
    assert stored['PLUGIN_MODEL_STATE'] == expected
    assert build_model_migration_operations(earlier, expected) == operations
    target = tmp_path / 'backend' / 'plugin_migrations'
    target.mkdir(parents=True)
    shutil.copy2(path, target / path.name)
    assert generate_plugin_model_migration('training-core', tmp_path, expected) == ''
    assert list(target.iterdir()) == [target / path.name]


def test_dispatch_durable_field_definitions_build_exact_django_fields():
    from django.db import models
    from django.db.models import NOT_PROVIDED

    from src.apps.plugin.core.database import _field_from_definition

    for field_name in ("attempt_version", "outbox_version"):
        version_field = _field_from_definition(
            field_name,
            {"type": "int", "default": 0},
        )
        assert type(version_field) is models.IntegerField
        assert type(version_field.default) is int
        assert version_field.default == 0

    idempotency_field = _field_from_definition(
        "idempotency_key",
        {
            "type": "str",
            "max_length": 128,
            "null": True,
            "unique": True,
        },
    )
    assert type(idempotency_field) is models.CharField
    assert idempotency_field.max_length == 128
    assert idempotency_field.null is True
    assert idempotency_field.unique is True
    assert idempotency_field.default is NOT_PROVIDED


@pytest.mark.django_db(transaction=True)
def test_runtime_schema_sync_preserves_historical_dispatch_rows():
    from django.apps import apps as django_apps
    from django.db import connection

    from src.apps.plugin.core.database import (
        _create_dynamic_model,
        ensure_model_table,
        normalize_database_models,
    )
    from backend.model_definitions import DATABASE_MODELS

    plugin_root = Path(__file__).resolve().parents[1]
    previous_migration = plugin_root / "backend" / "plugin_migrations" / "0015_auto_20260715_093834.py"
    previous_state = _migration_assignments(previous_migration)["PLUGIN_MODEL_STATE"]
    previous_by_name = {str(model["name"]): model for model in previous_state}
    current_by_name = {str(model["name"]): model for model in DATABASE_MODELS}
    probe_plugin_id = f"training_schema_{uuid.uuid4().hex[:8]}"
    created_models = []

    def probe_definition(source, *, name: str):
        definition = copy.deepcopy(source)
        definition["name"] = name
        definition["indexes"] = []
        return normalize_database_models([definition])[0]

    historical_attempt = probe_definition(
        previous_by_name["TrainingJobAttempt"],
        name="HistoricalTrainingJobAttempt",
    )
    historical_outbox = probe_definition(
        previous_by_name["JobOutboxEvent"],
        name="HistoricalJobOutboxEvent",
    )
    current_attempt = probe_definition(
        current_by_name["TrainingJobAttempt"],
        name="CurrentTrainingJobAttempt",
    )
    current_outbox = probe_definition(
        current_by_name["JobOutboxEvent"],
        name="CurrentJobOutboxEvent",
    )

    try:
        old_attempt_model = _create_dynamic_model(probe_plugin_id, historical_attempt)
        old_outbox_model = _create_dynamic_model(probe_plugin_id, historical_outbox)
        created_models.extend((old_attempt_model, old_outbox_model))
        ensure_model_table(old_attempt_model)
        ensure_model_table(old_outbox_model)

        attempt_id = uuid.uuid4()
        job_id = uuid.uuid4()
        project_id = uuid.uuid4()
        experiment_id = uuid.uuid4()
        old_attempt_model.objects.create(
            id=attempt_id,
            job_id=job_id,
            project_id=project_id,
            experiment_id=experiment_id,
            attempt_no=3,
            runner_kind="docker",
            state="pending",
            idempotency_key="existing-attempt",
        )
        outbox_rows = (
            (uuid.uuid4(), uuid.uuid4(), "training.dispatch.requested"),
            (uuid.uuid4(), uuid.uuid4(), "training.dispatch.replayed"),
        )
        for row_id, aggregate_id, event_type in outbox_rows:
            old_outbox_model.objects.create(
                id=row_id,
                aggregate_id=aggregate_id,
                project_id=project_id,
                event_type=event_type,
                payload_json={"job_id": str(job_id)},
            )

        migrated_attempt_model = _create_dynamic_model(probe_plugin_id, current_attempt)
        migrated_outbox_model = _create_dynamic_model(probe_plugin_id, current_outbox)
        created_models.extend((migrated_attempt_model, migrated_outbox_model))
        ensure_model_table(migrated_attempt_model)
        ensure_model_table(migrated_outbox_model)

        with connection.cursor() as cursor:
            attempt_columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor,
                    migrated_attempt_model._meta.db_table,
                )
            }
            outbox_columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor,
                    migrated_outbox_model._meta.db_table,
                )
            }
        assert "version" in attempt_columns
        assert {"version", "idempotency_key"} <= outbox_columns

        migrated_attempt = migrated_attempt_model.objects.get(id=attempt_id)
        assert migrated_attempt_model.objects.count() == 1
        assert migrated_attempt.job_id == job_id
        assert migrated_attempt.project_id == project_id
        assert migrated_attempt.experiment_id == experiment_id
        assert migrated_attempt.attempt_no == 3
        assert migrated_attempt.runner_kind == "docker"
        assert migrated_attempt.state == "pending"
        assert migrated_attempt.idempotency_key == "existing-attempt"
        assert type(migrated_attempt.version) is int
        assert migrated_attempt.version == 0

        migrated_outbox_rows = list(
            migrated_outbox_model.objects.order_by("event_type").values(
                "id",
                "aggregate_id",
                "project_id",
                "event_type",
                "payload_json",
                "version",
                "idempotency_key",
            ),
        )
        assert len(migrated_outbox_rows) == 2
        assert {row["id"] for row in migrated_outbox_rows} == {
            row_id for row_id, _, _ in outbox_rows
        }
        assert {row["aggregate_id"] for row in migrated_outbox_rows} == {
            aggregate_id for _, aggregate_id, _ in outbox_rows
        }
        assert {row["event_type"] for row in migrated_outbox_rows} == {
            event_type for _, _, event_type in outbox_rows
        }
        assert all(row["project_id"] == project_id for row in migrated_outbox_rows)
        assert all(row["payload_json"] == {"job_id": str(job_id)} for row in migrated_outbox_rows)
        assert all(type(row["version"]) is int and row["version"] == 0 for row in migrated_outbox_rows)
        assert all(row["idempotency_key"] is None for row in migrated_outbox_rows)
    finally:
        deleted_tables: set[str] = set()
        for model_class in reversed(created_models):
            table_name = model_class._meta.db_table
            if table_name in deleted_tables or table_name not in connection.introspection.table_names():
                continue
            with connection.schema_editor() as schema_editor:
                schema_editor.delete_model(model_class)
            deleted_tables.add(table_name)
        registered_models = django_apps.all_models.get(probe_plugin_id, {})
        for model_class in created_models:
            registered_models.pop(model_class._meta.model_name, None)
        if not registered_models:
            django_apps.all_models.pop(probe_plugin_id, None)
        django_apps.clear_cache()
        remaining_tables = set(connection.introspection.table_names())
        assert all(
            model_class._meta.db_table not in remaining_tables
            for model_class in created_models
        )
        assert probe_plugin_id not in django_apps.all_models
