"""training-core 模型 schema 测试。

检查生效 manifest 的 ``database_models`` 声明块是否满足设计要求的结构性约束
（多租户字段、版本化不可变资源、TrainingJob 乐观锁等）。
"""
from __future__ import annotations

from typing import Dict, List

import pytest

from training_core_manifest_utils import effective_manifest


@pytest.fixture(scope='module')
def models_by_name() -> Dict[str, dict]:
    """按模型名索引生效 manifest 中的 database_models 声明。

    Returns:
        dict: 模型名到 manifest 声明块的映射，模块级复用。
    """
    manifest = effective_manifest()
    return {m['name']: m for m in manifest.get('database_models') or []}


def _index_field_tuples(model: dict) -> List[tuple]:
    """把索引声明归一化为字段名元组列表。

    Args:
        model: 单个模型的 manifest 声明块。

    Returns:
        list: 每项为一个索引包含的字段名元组，兼容字典、列表与字符串写法。
    """
    out = []
    for idx in model.get('indexes') or []:
        if isinstance(idx, dict):
            out.append(tuple(idx.get('fields') or []))
        elif isinstance(idx, list):
            out.append(tuple(idx))
        elif isinstance(idx, str):
            out.append((idx,))
    return out


def _unique_together_tuples(model: dict) -> List[tuple]:
    """把 unique_together 声明归一化为字段名元组列表。

    Args:
        model: 单个模型的 manifest 声明块。

    Returns:
        list: 每项为一组联合唯一约束包含的字段名元组。
    """
    raw = model.get('unique_together') or []
    out = []
    for entry in raw:
        if isinstance(entry, list):
            out.append(tuple(entry))
        elif isinstance(entry, str):
            out.append((entry,))
    return out


# 设计要求的必备模型清单：任何一项缺席都视为 schema 回归。
EXPECTED_MODELS = {
    'UserResourcePool',
    'Project', 'ProjectMember',
    'Experiment',
    'EnvPreset', 'EnvPresetVersion', 'EnvWheelhouseBuild',
    'Dataset', 'DatasetVersion',
    'TrainingJob', 'TrainingJobAttempt',
    'TrackingRun', 'TrackingParam', 'TrackingTag', 'TrackingMetricSample',
    'TrackingArtifactRef', 'TrackingInputDataset', 'TrackingTokenGrant',
    'TrackingIngestBatch',
    'TrainingJobTimelineEvent', 'TrainingFailureDiagnosis',
    'TrainingJobLogChunk', 'TrainingJobMetric',
    'TrainingArtifact', 'Checkpoint', 'ModelVersion', 'EvaluationResult',
    'TrainingNotificationPreference', 'TrainingWebhookSubscription', 'TrainingAlertState',
    'ExperimentArchive', 'ExperimentArchiveClaim',
    'JobOutboxEvent',
}


def test_all_expected_models_declared(models_by_name):
    """设计要求的每个模型都在 manifest 中声明。"""
    missing = EXPECTED_MODELS - set(models_by_name)
    assert not missing, f'缺失模型: {sorted(missing)}'


# 多租户字段：每张业务表都必须能定位到所属租户
def test_all_business_models_have_multitenant_fields(models_by_name):
    """每张业务表都声明了各自的多租户归属字段。"""
    from backend.models import MULTI_TENANT_REQUIRED_FIELDS

    for model_name, required_field in MULTI_TENANT_REQUIRED_FIELDS.items():
        assert model_name in models_by_name, f'模型 {model_name} 未在 manifest 中声明'
        fields = models_by_name[model_name]['fields']
        assert required_field in fields, (
            f'多租户字段缺失: {model_name}.{required_field}'
        )


# 写入后不可修改的资源，只能新建版本
def test_envpreset_logical_table_unique_per_project(models_by_name):
    """环境预置在同一项目内按名称唯一。"""
    ut = _unique_together_tuples(models_by_name['EnvPreset'])
    assert ('project_id', 'name') in ut, (
        'EnvPreset 必须 unique(project_id, name)'
    )


def test_envpreset_version_unique(models_by_name):
    """环境预置版本按预置与版本号联合唯一，并保存完整 spec 快照与类型。"""
    ut = _unique_together_tuples(models_by_name['EnvPresetVersion'])
    assert ('preset_id', 'version') in ut, (
        'EnvPresetVersion 必须 unique(preset_id, version) 才能保证版本单调'
    )
    fields = models_by_name['EnvPresetVersion']['fields']
    assert 'spec_json' in fields, 'EnvPresetVersion 必须保存完整 spec 快照'
    assert 'kind' in fields, 'EnvPresetVersion 必须区分 docker/venv'


def test_env_wheelhouse_build_cache_key_unique(models_by_name):
    """依赖 wheelhouse 构建缓存按预置版本与缓存键唯一，并记录摘要与对象键。"""
    fields = models_by_name['EnvWheelhouseBuild']['fields']
    for field in (
        'env_preset_version_id',
        'project_id',
        'status',
        'cache_key',
        'requirements_object_key',
        'requirements_sha256',
        'wheelhouse_object_key',
        'wheelhouse_sha256',
    ):
        assert field in fields
    ut = _unique_together_tuples(models_by_name['EnvWheelhouseBuild'])
    assert ('env_preset_version_id', 'cache_key') in ut


def test_dataset_version_unique_per_name_and_per_hash(models_by_name):
    """数据集版本在同一数据集内按版本号与内容哈希双重去重。"""
    ut = _unique_together_tuples(models_by_name['DatasetVersion'])
    assert ('dataset_id', 'version') in ut
    assert ('dataset_id', 'content_hash') in ut, (
        '同一 dataset 下 content_hash 不允许重复'
    )
    fields = models_by_name['DatasetVersion']['fields']
    assert 'manifest_object_key' in fields
    assert 'total_size_bytes' in fields
    assert fields['total_size_bytes']['type'] == 'bigint'


def test_training_job_optimistic_lock_field_present(models_by_name):
    """训练任务持有整数型乐观锁字段 version，默认值为 0。"""
    fields = models_by_name['TrainingJob']['fields']
    assert 'version' in fields, 'TrainingJob.version 是乐观锁字段'
    assert fields['version']['type'] in ('int', 'integer')
    assert fields['version'].get('default', 0) == 0


def test_training_job_state_machine_field_present(models_by_name):
    """任务状态默认 queued，状态集合固定 11 项且包含两条旁路状态。"""
    from backend.models import JobState

    fields = models_by_name['TrainingJob']['fields']
    assert 'state' in fields
    assert fields['state'].get('default') == JobState.QUEUED
    assert len(JobState.ALL) == 11, (
        f'Job state set drift: {sorted(JobState.ALL)} (expected 11 incl. Oracle states)'
    )
    # 资源阻塞与审批不可用这两类旁路状态必须存在
    assert 'blocked_no_runner' in JobState.ALL
    assert 'pending_approval_unavailable' in JobState.ALL


def test_training_job_submission_origin_fields(models_by_name):
    """提交来源、提交人、Agent 会话与来源 Workspace 字段齐备且来源可空可索引。"""
    fields = models_by_name['TrainingJob']['fields']
    # 取消任务的鉴权依赖提交来源与提交人这两个字段
    assert 'submitted_by_user_id' in fields
    assert 'submitted_via' in fields
    assert fields['submitted_via'].get('default') == 'human'
    assert 'agent_session_id' in fields, '审计场景需要 agent_session_id'
    assert 'source_workspace_id' in fields, 'Workspace 提交必须保存来源 Workspace'
    assert fields['source_workspace_id'].get('null') is True
    assert fields['source_workspace_id'].get('index') is True


def test_training_job_lineage_fields_for_retry_clone_resume(models_by_name):
    """重试、克隆与恢复所需的血缘及自动重试字段齐备，默认值符合设计。"""
    fields = models_by_name['TrainingJob']['fields']
    for fname in (
        'parent_job_id',
        'derived_from_job_id',
        'clone_source_job_id',
        'retry_attempt',
        'lineage_kind',
        'auto_retry_enabled',
        'auto_retry_max_attempts',
        'auto_retry_backoff_seconds',
        'auto_retry_failure_types_json',
        'auto_retry_exhausted_at',
        'failure_type',
        'failure_reason',
        'resume_checkpoint_id',
    ):
        assert fname in fields, f'TrainingJob 缺少重试/克隆/恢复血缘字段: {fname}'
    assert fields['retry_attempt'].get('default') == 0
    assert fields['lineage_kind'].get('default') == 'original'
    assert fields['auto_retry_enabled'].get('default') is False
    assert fields['auto_retry_max_attempts'].get('default') == 0
    assert fields['auto_retry_backoff_seconds'].get('default') == 300


def test_training_job_repro_bundle_field_present(models_by_name):
    """任务保存 JSON 型的可复现性包字段。"""
    fields = models_by_name['TrainingJob']['fields']
    assert 'repro_bundle_json' in fields, (
        '提交时必须捕获完整可复现性包（git/image/dataset/seed/env/plugin 版本）'
    )
    assert fields['repro_bundle_json']['type'] == 'json'


def test_repro_bundle_required_fields_present():
    """Python 常量列出提交服务必须捕获的全部可复现性键。"""
    from backend.models import REPRO_BUNDLE_REQUIRED_KEYS

    expected = {
        'git_commit_sha',
        'image_digest_at_submit',
        'dataset_hashes',
        'seed',
        'env_digest',
        'plugin_versions',
    }
    assert REPRO_BUNDLE_REQUIRED_KEYS == expected


def test_training_job_runner_allocation_fields(models_by_name):
    """任务记录执行节点、GPU 分配、执行句柄与 runner 类型的分配字段。"""
    fields = models_by_name['TrainingJob']['fields']
    for fname in (
        'assigned_node_uuids_json',
        'assigned_gpu_alloc_ids_json',
        'runner_exec_handle',
        'runner_kind',
    ):
        assert fname in fields, f'TrainingJob 缺少分配字段: {fname}'


def test_training_job_resource_request_fields(models_by_name):
    """任务的资源请求与 GPU 小时字段齐备，最长运行时间默认 72 小时。"""
    fields = models_by_name['TrainingJob']['fields']
    for fname in (
        'gpu_request_json',
        'node_constraint_json',
        'estimated_gpu_hours',
        'reserved_gpu_hours',
        'actual_gpu_hours',
        'max_runtime_seconds',
    ):
        assert fname in fields, f'TrainingJob 缺少资源字段: {fname}'
    # 最长运行时长的硬性默认值为 72 小时
    assert fields['max_runtime_seconds'].get('default') == 259200, (
        'max_runtime_seconds 默认 72h (259200s)'
    )


def test_training_job_version_references_immutable_resources(models_by_name):
    """任务只能引用不可变的版本 ID，不允许出现裸的逻辑资源引用字段。"""
    fields = models_by_name['TrainingJob']['fields']
    assert 'env_preset_version_id' in fields, (
        'TrainingJob 必须引用 EnvPresetVersion id（强制版本化）'
    )
    assert 'dataset_version_ids_json' in fields, (
        'TrainingJob 必须引用 DatasetVersion id 列表（强制版本化）'
    )
    # 反向断言：裸的逻辑资源引用字段必须不存在
    assert 'env_preset_id' not in fields
    assert 'dataset_ids_json' not in fields


def test_training_job_idempotency_unique_when_not_null(models_by_name):
    """幂等键唯一但可为空，仅在显式提供时参与去重。"""
    fields = models_by_name['TrainingJob']['fields']
    assert 'idempotency_key' in fields
    key = fields['idempotency_key']
    assert key.get('unique') is True
    assert key.get('null') is True, (
        'idempotency_key 必须可空（仅显式提供时去重）'
    )


def test_training_job_critical_indexes_present(models_by_name):
    """调度筛选、项目查询、审计筛选、重试链路与自动重试扫描所需索引齐备。"""
    indexes = _index_field_tuples(models_by_name['TrainingJob'])
    # Scheduler 选 job 时按 (project, state, priority) 过滤
    assert ('project_id', 'state', 'priority') in indexes
    # 用户查询自己项目下的实验任务
    assert ('project_id', 'experiment_id') in indexes
    # 审计/IDOR：按提交者 + 来源筛选
    assert ('submitted_by_user_id', 'submitted_via') in indexes
    # 重试链路：按父任务 + retry_attempt 查看恢复历史
    assert ('parent_job_id', 'retry_attempt') in indexes
    assert ('state', 'auto_retry_enabled', 'state_changed_at') in indexes


# TrainingJobAttempt 与追踪基础表
def test_training_job_attempt_schema_and_uniqueness(models_by_name):
    """任务执行尝试记录齐备字段与查询索引，同一任务内尝试序号唯一。"""
    fields = models_by_name['TrainingJobAttempt']['fields']
    for fname in (
        'job_id',
        'project_id',
        'experiment_id',
        'attempt_no',
        'runner_exec_handle',
        'runner_kind',
        'state',
        'assigned_node_uuids_json',
        'assigned_gpu_alloc_ids_json',
        'failure_type',
        'failure_reason',
        'started_at',
        'finished_at',
        'exit_code',
        'idempotency_key',
    ):
        assert fname in fields, f'TrainingJobAttempt 缺少字段: {fname}'
    assert fields['attempt_no'].get('default') == 1
    assert ('job_id', 'attempt_no') in _unique_together_tuples(models_by_name['TrainingJobAttempt'])
    indexes = _index_field_tuples(models_by_name['TrainingJobAttempt'])
    assert ('project_id', 'state', 'created_at') in indexes
    assert ('job_id', 'runner_exec_handle') in indexes


def test_training_job_attempt_dispatch_version_is_exact(models_by_name):
    """尝试表的 version 声明为整数且默认值类型为 int 而非字符串。"""
    fields = models_by_name['TrainingJobAttempt']['fields']

    assert fields['version'] == {'type': 'int', 'default': 0}
    assert type(fields['version']['default']) is int


def test_tracking_run_schema_for_job_and_offline_resume(models_by_name):
    """追踪运行记录关联任务与尝试，离线恢复键唯一且可空。"""
    fields = models_by_name['TrackingRun']['fields']
    for fname in (
        'project_id',
        'experiment_id',
        'job_id',
        'attempt_id',
        'name',
        'status',
        'source',
        'framework',
        'created_by_user_id',
        'tags_json',
        'params_hash',
        'offline_resume_key',
        'started_at',
        'ended_at',
    ):
        assert fname in fields, f'TrackingRun 缺少字段: {fname}'
    assert fields['status'].get('default') == 'running'
    assert fields['source'].get('default') == 'sdk'
    assert fields['offline_resume_key'].get('unique') is True
    assert fields['offline_resume_key'].get('null') is True
    indexes = _index_field_tuples(models_by_name['TrackingRun'])
    assert ('project_id', 'experiment_id', 'status') in indexes
    assert ('job_id', 'attempt_id') in indexes


def test_tracking_params_and_tags_are_unique_per_run(models_by_name):
    """同一次运行内参数与标签按名称唯一，并具备项目维度的检索索引。"""
    for model_name in ('TrackingParam', 'TrackingTag'):
        fields = models_by_name[model_name]['fields']
        for fname in ('run_id', 'project_id', 'experiment_id', 'key'):
            assert fname in fields, f'{model_name} 缺少字段: {fname}'
        assert ('run_id', 'key') in _unique_together_tuples(models_by_name[model_name])

    param_fields = models_by_name['TrackingParam']['fields']
    assert 'value_text' in param_fields
    assert 'value_type' in param_fields
    assert 'source' in param_fields
    assert ('project_id', 'key') in _index_field_tuples(models_by_name['TrackingParam'])

    tag_fields = models_by_name['TrackingTag']['fields']
    assert 'value_text' in tag_fields
    assert ('project_id', 'key', 'value_text') in _index_field_tuples(models_by_name['TrackingTag'])


def test_tracking_metric_samples_are_idempotent_and_rank_aware(models_by_name):
    """指标采样按运行、名称、步数、来源、秩与幂等键联合去重，并支持时序检索。"""
    fields = models_by_name['TrackingMetricSample']['fields']
    for fname in (
        'run_id',
        'attempt_id',
        'project_id',
        'experiment_id',
        'job_id',
        'name',
        'step',
        'wall_time',
        'value_decimal',
        'source',
        'rank',
        'node_uuid',
        'series_key',
        'idempotency_key',
    ):
        assert fname in fields, f'TrackingMetricSample 缺少字段: {fname}'
    assert fields['step']['type'] == 'bigint'
    assert fields['value_decimal']['max_digits'] == 24
    assert ('run_id', 'name', 'step', 'source', 'rank', 'idempotency_key') in _unique_together_tuples(
        models_by_name['TrackingMetricSample']
    )
    indexes = _index_field_tuples(models_by_name['TrackingMetricSample'])
    assert ('run_id', 'name', 'step') in indexes
    assert ('project_id', 'name', 'wall_time') in indexes


def test_tracking_artifact_and_dataset_lineage_schema(models_by_name):
    """产物引用与输入数据集血缘各有唯一约束，记录角色与切片来源。"""
    artifact_fields = models_by_name['TrackingArtifactRef']['fields']
    for fname in (
        'run_id',
        'project_id',
        'experiment_id',
        'artifact_id',
        'kind',
        'logical_path',
        'metadata_json',
    ):
        assert fname in artifact_fields, f'TrackingArtifactRef 缺少字段: {fname}'
    assert ('run_id', 'artifact_id') in _unique_together_tuples(models_by_name['TrackingArtifactRef'])

    dataset_fields = models_by_name['TrackingInputDataset']['fields']
    for fname in (
        'run_id',
        'project_id',
        'experiment_id',
        'dataset_version_id',
        'role',
        'schema_hash',
        'slice_ref',
    ):
        assert fname in dataset_fields, f'TrackingInputDataset 缺少字段: {fname}'
    assert ('run_id', 'dataset_version_id', 'role', 'slice_ref') in _unique_together_tuples(
        models_by_name['TrackingInputDataset']
    )


def test_tracking_token_grant_stores_only_hash_and_scopes(models_by_name):
    """令牌授权只存哈希不存明文，哈希唯一且带作用域与吊销字段。"""
    fields = models_by_name['TrackingTokenGrant']['fields']
    assert 'token_hash' in fields
    assert 'token' not in fields
    assert 'plaintext_token' not in fields
    assert fields['token_hash'].get('unique') is True
    for fname in (
        'project_id',
        'experiment_id',
        'job_id',
        'attempt_id',
        'run_id',
        'scopes_json',
        'created_by_user_id',
        'expires_at',
        'revoked_at',
    ):
        assert fname in fields, f'TrackingTokenGrant 缺少字段: {fname}'
    indexes = _index_field_tuples(models_by_name['TrackingTokenGrant'])
    assert ('project_id', 'expires_at') in indexes
    assert ('run_id', 'revoked_at') in indexes


def test_tracking_ingest_batch_is_unique_per_run(models_by_name):
    """同一运行内摄取批次标识唯一，用于重复投递去重。"""
    fields = models_by_name['TrackingIngestBatch']['fields']
    for fname in ('run_id', 'project_id', 'batch_id', 'payload_hash', 'status'):
        assert fname in fields, f'TrackingIngestBatch 缺少字段: {fname}'
    assert ('run_id', 'batch_id') in _unique_together_tuples(models_by_name['TrackingIngestBatch'])


def test_outbox_table_present_and_indexed(models_by_name):
    """Outbox 表字段齐备，并按待发布与死信两条路径建立索引。"""
    assert 'JobOutboxEvent' in models_by_name
    fields = models_by_name['JobOutboxEvent']['fields']
    for fname in (
        'aggregate_id',
        'event_type',
        'payload_json',
        'published',
        'published_at',
        'failure_count',
        'last_error',
        'last_attempted_at',
        'dead_lettered_at',
    ):
        assert fname in fields, f'Outbox 缺少字段: {fname}'
    indexes = _index_field_tuples(models_by_name['JobOutboxEvent'])
    assert ('published', 'created_at') in indexes, (
        'Outbox 必须按 published+created_at 索引以扫描待发布事件'
    )
    assert ('dead_lettered_at', 'created_at') in indexes


def test_outbox_dispatch_durability_fields_are_exact(models_by_name):
    """Outbox 的 version 与幂等键声明精确匹配，幂等键不带默认值。"""
    fields = models_by_name['JobOutboxEvent']['fields']

    assert fields['version'] == {'type': 'int', 'default': 0}
    assert type(fields['version']['default']) is int
    assert fields['idempotency_key'] == {
        'type': 'str',
        'max_length': 128,
        'null': True,
        'unique': True,
    }
    assert 'default' not in fields['idempotency_key']


def test_log_chunk_seq_unique_per_job(models_by_name):
    """同一任务的日志分块序号唯一。"""
    ut = _unique_together_tuples(models_by_name['TrainingJobLogChunk'])
    assert ('job_id', 'seq') in ut, '同一 job 的日志 seq 不允许重复'


def test_metric_indexed_for_timeseries_lookup(models_by_name):
    """任务指标按任务、名称与步数建立索引以支持时序查询。"""
    indexes = _index_field_tuples(models_by_name['TrainingJobMetric'])
    assert ('job_id', 'name', 'step') in indexes


def test_artifact_checkpoint_model_eval_schema(models_by_name):
    """产物、检查点、模型版本与评估结果的字段及唯一约束符合设计。"""
    artifact_fields = models_by_name['TrainingArtifact']['fields']
    for fname in ('project_id', 'experiment_id', 'job_id', 'artifact_type', 'object_key', 'size_bytes', 'sha256', 'deleted'):
        assert fname in artifact_fields
    assert artifact_fields['size_bytes']['type'] == 'bigint'
    assert ('job_id', 'object_key') in _unique_together_tuples(models_by_name['TrainingArtifact'])

    checkpoint_fields = models_by_name['Checkpoint']['fields']
    for fname in ('artifact_id', 'job_id', 'step', 'is_latest', 'is_best', 'retention_policy'):
        assert fname in checkpoint_fields
    assert checkpoint_fields['artifact_id'].get('unique') is True
    checkpoint_indexes = _index_field_tuples(models_by_name['Checkpoint'])
    assert ('job_id', 'is_latest') in checkpoint_indexes
    assert ('job_id', 'is_best') in checkpoint_indexes

    model_fields = models_by_name['ModelVersion']['fields']
    for fname in ('artifact_id', 'version_name', 'dataset_version_ids_json', 'git_commit_sha', 'status', 'approval_state'):
        assert fname in model_fields
    assert ('project_id', 'version_name') in _unique_together_tuples(models_by_name['ModelVersion'])

    eval_fields = models_by_name['EvaluationResult']['fields']
    for fname in ('model_version_id', 'metrics_json', 'status', 'summary'):
        assert fname in eval_fields


def test_notification_alert_state_schema(models_by_name):
    """Webhook 订阅记录失败计数与死信时间，告警状态按项目与实体唯一。"""
    webhook_fields = models_by_name['TrainingWebhookSubscription']['fields']
    assert webhook_fields['failure_count']['type'] == 'int'
    assert webhook_fields['dlq_at']['type'] == 'datetime'
    assert webhook_fields['dlq_at'].get('null') is True

    fields = models_by_name['TrainingAlertState']['fields']
    for fname in (
        'project_id',
        'job_id',
        'alert_type',
        'entity_id',
        'status',
        'payload_json',
        'first_seen_at',
        'last_seen_at',
        'resolved_at',
    ):
        assert fname in fields
    assert fields['payload_json']['type'] == 'json'
    assert ('project_id', 'alert_type', 'entity_id') in _unique_together_tuples(models_by_name['TrainingAlertState'])
    indexes = _index_field_tuples(models_by_name['TrainingAlertState'])
    assert ('project_id', 'status', 'alert_type') in indexes


def test_job_timeline_and_diagnosis_materialized_schema(models_by_name):
    """时间线事件按来源键唯一去重，失败诊断按任务与编码唯一。"""
    timeline_fields = models_by_name['TrainingJobTimelineEvent']['fields']
    for fname in (
        'job_id',
        'project_id',
        'experiment_id',
        'phase',
        'label',
        'status',
        'started_at',
        'ended_at',
        'duration_seconds',
        'actor',
        'error_code',
        'error_summary',
        'audit_event_id',
        'event_type',
        'source_key',
    ):
        assert fname in timeline_fields
    assert timeline_fields['source_key'].get('unique') is True
    timeline_indexes = _index_field_tuples(models_by_name['TrainingJobTimelineEvent'])
    assert ('job_id', 'started_at') in timeline_indexes
    assert ('project_id', 'status') in timeline_indexes

    diagnosis_fields = models_by_name['TrainingFailureDiagnosis']['fields']
    for fname in (
        'job_id',
        'project_id',
        'code',
        'title',
        'severity',
        'summary',
        'suggestion',
        'requires_approval',
        'resolved_at',
    ):
        assert fname in diagnosis_fields
    assert ('job_id', 'code') in _unique_together_tuples(models_by_name['TrainingFailureDiagnosis'])
    diagnosis_indexes = _index_field_tuples(models_by_name['TrainingFailureDiagnosis'])
    assert ('project_id', 'severity') in diagnosis_indexes
    assert ('job_id', 'resolved_at') in diagnosis_indexes


def test_external_facing_models_use_uuid_pk(models_by_name):
    """对外暴露的模型一律使用 UUID 主键，避免标识被猜测。"""
    for name in (
        'Project',
        'Experiment',
        'EnvPreset', 'EnvPresetVersion',
        'Dataset', 'DatasetVersion',
        'TrainingJob',
        'TrainingJobAttempt',
        'TrackingRun',
        'TrackingParam',
        'TrackingTag',
        'TrackingMetricSample',
        'TrackingArtifactRef',
        'TrackingInputDataset',
        'TrackingTokenGrant',
        'TrackingIngestBatch',
        'TrainingArtifact',
        'Checkpoint',
        'ModelVersion',
        'EvaluationResult',
        'ExperimentArchive',
        'ExperimentArchiveClaim',
        'JobOutboxEvent',
        'TrainingJobTimelineEvent',
        'TrainingFailureDiagnosis',
    ):
        fields = models_by_name[name]['fields']
        assert 'id' in fields, f'{name} 缺少显式 id 字段'
        assert fields['id'].get('primary_key') is True
        assert fields['id'].get('type') == 'uuid', (
            f'{name}.id 必须使用 UUID 主键以避免猜测攻击'
        )
