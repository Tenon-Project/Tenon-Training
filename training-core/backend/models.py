"""Training Core 的模型侧常量与 schema 辅助定义。

真实的 Django 动态模型由宿主插件数据库运行时根据 ``plugin.yaml`` 的
``database_models`` 段生成，本模块只声明以下几组常量和枚举：

  - JobState：训练任务的状态机取值
  - SubmittedVia：任务由人工还是 Agent 提交
  - ProjectRole：项目级角色
  - RunnerKind：运行器类型
  - REPRO_BUNDLE_REQUIRED_KEYS：提交任务时必须写入 repro_bundle_json 的字段，
    用于满足全量可复现性要求
  - MULTI_TENANT_REQUIRED_FIELDS：各业务模型用于定位租户的字段清单

本模块不提供 ORM helper，service 层读取这些常量后经插件数据库适配器执行查询。

这些集合在运行时不允许修改。
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final, FrozenSet, Mapping


# JobState —— TrainingJob.state 的取值集合
class JobState:
    """训练任务的完整状态机：从排队到终态，以及审批与资源阻塞两类旁路状态。"""

    QUEUED: Final = 'queued'
    ALLOCATING: Final = 'allocating'
    DISPATCHING: Final = 'dispatching'
    RUNNING: Final = 'running'
    COMPLETED: Final = 'completed'
    FAILED: Final = 'failed'
    CANCELLED: Final = 'cancelled'
    PREEMPTED: Final = 'preempted'
    PENDING_APPROVAL: Final = 'pending_approval'
    BLOCKED_NO_RUNNER: Final = 'blocked_no_runner'
    PENDING_APPROVAL_UNAVAILABLE: Final = 'pending_approval_unavailable'

    ALL: Final[FrozenSet[str]] = frozenset({
        QUEUED, ALLOCATING, DISPATCHING, RUNNING,
        COMPLETED, FAILED, CANCELLED, PREEMPTED,
        PENDING_APPROVAL, BLOCKED_NO_RUNNER, PENDING_APPROVAL_UNAVAILABLE,
    })

    TERMINAL: Final[FrozenSet[str]] = frozenset({
        COMPLETED, FAILED, CANCELLED, PREEMPTED,
    })

    ACTIVE: Final[FrozenSet[str]] = frozenset({
        ALLOCATING, DISPATCHING, RUNNING,
    })


# SubmittedVia —— 任务提交来源；Agent 自动批准取消操作时据此判定是否为 Agent 提交
class SubmittedVia:
    HUMAN: Final = 'human'
    AGENT: Final = 'agent'

    ALL: Final[FrozenSet[str]] = frozenset({HUMAN, AGENT})


# ProjectRole —— 项目级角色，决定成员在单个项目内能做什么
class ProjectRole:
    OWNER: Final = 'owner'
    ADMIN: Final = 'admin'
    DEVELOPER: Final = 'developer'
    VIEWER: Final = 'viewer'

    ALL: Final[FrozenSet[str]] = frozenset({OWNER, ADMIN, DEVELOPER, VIEWER})


# RunnerKind —— 任务可用的运行器类型，目前支持容器与虚拟环境两种
class RunnerKind:
    DOCKER: Final = 'docker'
    VENV: Final = 'venv'

    ALL: Final[FrozenSet[str]] = frozenset({DOCKER, VENV})


# 可复现性清单的必需字段：缺任意一项都无法从记录还原出实验环境
REPRO_BUNDLE_REQUIRED_KEYS: Final[FrozenSet[str]] = frozenset({
    'git_commit_sha',
    'image_digest_at_submit',
    'dataset_hashes',
    'seed',
    'env_digest',
    'plugin_versions',
})


# 多租户审计映射：每张业务表都必须有可定位租户的字段
PROJECT_SCOPED_FIELD: Final = 'project_id'
USER_SCOPED_FIELD: Final = 'user_id'

MULTI_TENANT_REQUIRED_FIELDS: Final[Mapping[str, str]] = MappingProxyType({
    # model_name → tenant field that must exist
    'Project': 'owner_user_id',
    'ProjectMember': PROJECT_SCOPED_FIELD,
    'Experiment': PROJECT_SCOPED_FIELD,
    'EnvPreset': PROJECT_SCOPED_FIELD,
    'EnvPresetVersion': PROJECT_SCOPED_FIELD,
    'EnvWheelhouseBuild': PROJECT_SCOPED_FIELD,
    'Dataset': PROJECT_SCOPED_FIELD,
    'DatasetVersion': PROJECT_SCOPED_FIELD,
    'DatasetBlobGrant': PROJECT_SCOPED_FIELD,
    # DatasetFile 通过 version_id → DatasetVersion.project_id 间接归属项目；
    # 不在此声明独立 tenant field，由 service 层在查询时强制 join 项目。
    'TrainingJob': PROJECT_SCOPED_FIELD,
    'TrainingJobAttempt': PROJECT_SCOPED_FIELD,
    'TrackingRun': PROJECT_SCOPED_FIELD,
    'TrackingParam': PROJECT_SCOPED_FIELD,
    'TrackingTag': PROJECT_SCOPED_FIELD,
    'TrackingMetricSample': PROJECT_SCOPED_FIELD,
    'TrackingArtifactRef': PROJECT_SCOPED_FIELD,
    'TrackingInputDataset': PROJECT_SCOPED_FIELD,
    'TrackingTokenGrant': PROJECT_SCOPED_FIELD,
    'TrackingIngestBatch': PROJECT_SCOPED_FIELD,
    'TrainingJobTimelineEvent': PROJECT_SCOPED_FIELD,
    'TrainingFailureDiagnosis': PROJECT_SCOPED_FIELD,
    'TrainingJobLogChunk': PROJECT_SCOPED_FIELD,
    'TrainingJobMetric': PROJECT_SCOPED_FIELD,
    'TrainingArtifact': PROJECT_SCOPED_FIELD,
    'Checkpoint': PROJECT_SCOPED_FIELD,
    'ModelVersion': PROJECT_SCOPED_FIELD,
    'EvaluationResult': PROJECT_SCOPED_FIELD,
    'RegisteredModel': PROJECT_SCOPED_FIELD,
    'RegisteredModelVersion': PROJECT_SCOPED_FIELD,
    'ModelAlias': PROJECT_SCOPED_FIELD,
    'ModelSignature': PROJECT_SCOPED_FIELD,
    'ModelCard': PROJECT_SCOPED_FIELD,
    'ModelPromotionRequest': PROJECT_SCOPED_FIELD,
    'HpoStudy': PROJECT_SCOPED_FIELD,
    'HpoTrial': PROJECT_SCOPED_FIELD,
    'HpoSearcherSnapshot': PROJECT_SCOPED_FIELD,
    'HpoControllerTick': PROJECT_SCOPED_FIELD,
    'ExperimentArchive': PROJECT_SCOPED_FIELD,
    'ExperimentArchiveClaim': PROJECT_SCOPED_FIELD,
    'UserResourcePool': USER_SCOPED_FIELD,
})


# Models that are required to expose an optimistic-lock `version` column
# (TrainingJob; resource pool rows are protected by `select_for_update`, not
# optimistic lock).
OPTIMISTIC_LOCK_MODELS: Final[FrozenSet[str]] = frozenset({
    'TrainingJob',
})


# 这些模型一旦写入就不允许修改字段，只能新建版本
VERSIONED_IMMUTABLE_MODELS: Final[FrozenSet[str]] = frozenset({
    'EnvPresetVersion',
    'EnvWheelhouseBuild',
    'DatasetVersion',
})


# 项目创建后不可再改的字段清单，供测试与评审核对；service 层的更新入口按字段白名单约束
PROJECT_IMMUTABLE_FIELDS: Final[FrozenSet[str]] = frozenset({
    'budget_source_user_id',
})
