"""training-core 跨层传输对象（DTO）：actor 上下文、项目/数据集/任务投影与服务身份判定。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Optional, Tuple
from pathlib import PurePosixPath
import re

from .resource_pool_bindings import ResourcePoolBinding, stored_pool_bindings


@dataclass(frozen=True)
class ActorContext:
    """调用方身份上下文：用户 ID、超级用户标记与已授权服务调用方身份。"""

    user_id: int
    username: str = ''
    is_superuser: bool = False
    service_caller_plugin_id: str = ''
    # 标记是否为已授权的 service actor（scheduler/runner/observer）。
    # 由 _auth 装饰器在通过 _assert_actor_authorized 后写入，供后续 IDOR
    # 检查快速判断是否绕过项目成员校验。默认 False。
    _is_service: bool = False

    @property
    def is_anonymous(self) -> bool:
        """无用户且无服务调用方身份时为匿名。"""
        return not self.user_id and not self.service_caller_plugin_id

    @property
    def is_service_actor(self) -> bool:
        """是否携带服务调用方插件身份。"""
        return bool(self.service_caller_plugin_id)


@dataclass(frozen=True)
class DatasetUploadFileSpec:
    """数据集上传文件规格：路径、大小、内容类型与可选 SHA-256。"""

    path: str
    size_bytes: int
    content_type: str = 'application/octet-stream'
    sha256: str = ''


@dataclass(frozen=True)
class ProjectDTO:
    """项目投影：基本信息、GPU 小时池、归档/超卖状态与资源池绑定。"""

    id: str
    name: str
    slug: str
    description: str
    owner_user_id: int
    group_id: Optional[int]
    budget_source_user_id: int
    pool_total_gpu_hours: Decimal
    pool_used_gpu_hours: Decimal
    pool_reserved_gpu_hours: Decimal
    agent_auto_approve_threshold_gpu_hours: Optional[Decimal]
    archived: bool
    over_committed: bool
    default_image: str
    created_by_id: int
    created_at: datetime
    updated_at: datetime
    # Scheduler-owned pool reference. Core stores only the human-readable
    # snapshot needed by project views; it never imports scheduler models.
    default_resource_pool_slug: str = ''
    default_resource_pool_name: str = ''
    default_resource_pools: tuple[ResourcePoolBinding, ...] = ()

    @property
    def resource_pool_bindings(self) -> tuple[ResourcePoolBinding, ...]:
        """资源池绑定元组；未携带时从单池快照字段推导。"""
        return self.default_resource_pools or stored_pool_bindings(None, self.default_resource_pool_slug, self.default_resource_pool_name)

    @property
    def resource_pool_slugs(self) -> tuple[str, ...]:
        """全部绑定资源池的 slug 元组。"""
        return tuple(pool.slug for pool in self.resource_pool_bindings)

    @property
    def pool_remaining_gpu_hours(self) -> Decimal:
        """池剩余 GPU 小时 = 总额 - 已使用 - 已预留。"""
        return self.pool_total_gpu_hours - self.pool_used_gpu_hours - self.pool_reserved_gpu_hours


@dataclass(frozen=True)
class UserPoolDTO:
    """用户月度资源池投影：额度、用量与预留；额度为 None 表示不限。"""

    user_id: int
    total_gpu_hours_per_month: Optional[Decimal]
    last_reset_at: Optional[datetime]
    used_this_cycle: Decimal
    reserved_this_cycle: Decimal

    @property
    def remaining_this_cycle(self) -> Optional[Decimal]:
        """本周期剩余额度；不限额度时返回 None。"""
        if self.total_gpu_hours_per_month is None:
            return None
        return self.total_gpu_hours_per_month - self.used_this_cycle - self.reserved_this_cycle

    @property
    def unlimited(self) -> bool:
        """额度未配置（None）即为不限。"""
        return self.total_gpu_hours_per_month is None


@dataclass(frozen=True)
class ExperimentDTO:
    """实验投影：项目归属、名称、代码仓库与提交指纹。"""

    id: str
    project_id: str
    name: str
    description: str
    created_by_id: int
    git_repo: str
    git_commit_sha: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class EnvPresetVersionDTO:
    """环境预设版本投影：所属预设/项目、版本号、类型与规格 JSON。"""

    id: str
    preset_id: str
    project_id: str
    version: int
    kind: str
    spec_json: dict
    created_by_id: int
    created_at: datetime


@dataclass(frozen=True)
class DatasetVersionDTO:
    """数据集版本投影：内容哈希、manifest 对象键、大小与分支归属。"""

    id: str
    dataset_id: str
    project_id: str
    version: str
    content_hash: str
    manifest_object_key: str
    total_size_bytes: int
    source_uri: Optional[str]
    branch_id: str
    parent_version_id: str
    created_by_id: int
    created_at: datetime
    file_count: int = 0
    # 仅在画像或可证明的图片文件索引能够给出样本数时返回；未知时为 None。
    sample_count: Optional[int] = None


@dataclass(frozen=True)
class DatasetVersionPageDTO:
    """数据集版本分页结果：记录元组与总数。"""

    records: tuple[DatasetVersionDTO, ...]
    total: int


@dataclass(frozen=True)
class DatasetListSummaryDTO:
    """项目数据集列表所需的服务端真实摘要。"""

    id: str
    project_id: str
    name: str
    archived: bool
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    default_branch_name: str
    latest_version_id: str
    latest_version: str
    version_count: int
    latest_file_count: int
    latest_size_bytes: int
    #: 最新版本的来源标识（外部导入时形如 hf://datasets/org/repo@<commit>）。
    latest_source_uri: str
    referenced_job_count: int
    schema_status: str
    profile_status: str
    quality_status: str


@dataclass(frozen=True)
class DatasetConsumptionProfileDTO:
    """数据集消费画像投影：提供方插件、模板、入口命令与环境要求。"""

    id: str
    dataset_version_id: str
    provider_plugin_id: str
    template_id: str
    display_name: str
    data_entry_path: str
    entrypoint: str
    args: Tuple[str, ...]
    environment_requirement: str
    validation_summary: Mapping[str, object]


@dataclass(frozen=True)
class DatasetFileDTO:
    """单个 DatasetVersion 内的文件条目（CAS 索引）。"""
    path: str
    type: str               # 'file' | 'dir'
    size_bytes: int
    blob_hash: str          # 空字符串表示未索引/超大
    mime_type: str
    is_symlink: bool
    link_target: str


_PLUGIN_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')


@dataclass(frozen=True)
class ExternalTreeImportStart:
    """外部树导入启动请求：来源、目标数据集/分支与调用方身份。"""

    project_id: str
    dataset_name: str
    version: str
    caller_plugin_id: str
    actor_user_id: int
    source_uri: str
    egress: str = 'external_api'
    target_dataset_id: str = ''
    target_branch_id: str = ''
    source_version_id: str = ''
    bootstrap_main: bool = False

    def __post_init__(self) -> None:
        """校验导入启动请求各字段的必填性、长度与格式约束。"""
        if not str(self.project_id or '').strip():
            raise ValueError('project_id 必填')
        if not str(self.dataset_name or '').strip() or len(self.dataset_name) > 200:
            raise ValueError('dataset_name 必填且不能超过 200 字符')
        if not str(self.version or '').strip() or len(self.version) > 100:
            raise ValueError('version 必填且不能超过 100 字符')
        if not _PLUGIN_ID_RE.fullmatch(str(self.caller_plugin_id or '').strip()):
            raise ValueError('caller_plugin_id 格式非法')
        if isinstance(self.actor_user_id, bool) or not isinstance(self.actor_user_id, int) or self.actor_user_id <= 0:
            raise ValueError('actor_user_id 必须是正整数')
        if not str(self.source_uri or '').strip() or len(self.source_uri) > 500:
            raise ValueError('source_uri 必填且不能超过 500 字符')
        if type(self.bootstrap_main) is not bool or (self.bootstrap_main and not all((self.target_dataset_id, self.target_branch_id, self.source_version_id))):
            raise ValueError('创建默认分支必须绑定更新目标')
        if any((self.target_dataset_id, self.target_branch_id, self.source_version_id)) and not all((self.target_dataset_id, self.target_branch_id, self.source_version_id)):
            raise ValueError('更新导入必须指定数据集、分支及来源版本')
        if not _PLUGIN_ID_RE.fullmatch(str(self.egress or '').strip()):
            raise ValueError('egress 格式非法')


@dataclass(frozen=True)
class ExternalTreeImportEntry:
    """外部树导入的文件条目：CAS 路径、blob 哈希与对象键。"""

    path: str
    blob_hash: str
    size_bytes: int
    object_key: str
    mime_type: str = 'application/octet-stream'

    def __post_init__(self) -> None:
        """校验导入条目路径安全、blob 哈希/大小与对象键归属。"""
        normalized = str(self.path or '').replace('\\', '/')
        path = PurePosixPath(normalized)
        if not normalized or normalized.startswith('/') or path.is_absolute() or '..' in path.parts:
            raise ValueError('unsafe_import_path')
        if not re.fullmatch(r'[0-9a-f]{64}', str(self.blob_hash or '')):
            raise ValueError('invalid_blob_hash')
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int) or self.size_bytes < 0:
            raise ValueError('invalid_blob_size')
        expected_suffix = f'/{self.blob_hash[:2]}/{self.blob_hash}'
        if not str(self.object_key or '').startswith('plugin/training-core/cas/') or not str(self.object_key).endswith(expected_suffix):
            raise ValueError('invalid_blob_object_key')
        if not str(self.mime_type or '').strip() or len(self.mime_type) > 100:
            raise ValueError('invalid_mime_type')


@dataclass(frozen=True)
class DiffEntryDTO:
    """diff 条目。"""
    path: str
    change: str             # 'added' | 'removed' | 'modified'
    from_hash: str
    to_hash: str
    from_size: int
    to_size: int
    mime_type: str


@dataclass(frozen=True)
class DiffResultDTO:
    """版本对比结果。"""
    from_version_id: str
    to_version_id: str
    summary: dict           # {added, removed, modified, unchanged}
    entries: tuple          # tuple[DiffEntryDTO, ...]


@dataclass(frozen=True)
class TrainingJobDTO:
    """训练任务投影：血缘、重试策略、GPU 预算、运行配置与执行状态。"""

    id: str
    experiment_id: str
    project_id: str
    name: str
    name_source: str
    submitted_by_user_id: int
    submitted_via: str
    agent_session_id: Optional[str]
    source_workspace_id: Optional[str]
    parent_job_id: Optional[str]
    derived_from_job_id: Optional[str]
    clone_source_job_id: Optional[str]
    retry_attempt: int
    lineage_kind: str
    auto_retry_enabled: bool
    auto_retry_max_attempts: int
    auto_retry_backoff_seconds: int
    auto_retry_failure_types: Tuple[str, ...]
    auto_retry_exhausted_at: Optional[datetime]
    failure_type: str
    failure_reason: str
    resume_checkpoint_id: Optional[str]
    state: str
    priority: int
    version: int
    gpu_request_json: dict
    node_constraint_json: dict
    estimated_gpu_hours: Decimal
    reserved_gpu_hours: Decimal
    actual_gpu_hours: Optional[Decimal]
    max_runtime_seconds: int
    env_preset_version_id: str
    code_snapshot_id: Optional[str]
    dataset_version_ids: Tuple[str, ...]
    entrypoint: str
    args: Tuple[str, ...]
    env_vars: dict
    secret_refs: Tuple[str, ...]
    secret_bindings: Tuple[dict[str, str], ...]
    service_endpoints: Tuple[dict[str, object], ...]
    working_dir: str
    timeout_seconds: int
    repro_bundle: dict
    assigned_node_uuids: Tuple[str, ...]
    assigned_gpu_alloc_ids: Tuple[str, ...]
    runner_exec_handle: Optional[str]
    runner_kind: Optional[str]
    submitted_at: datetime
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    exit_code: Optional[int]
    archived_at: Optional[datetime]
    archived_by_user_id: Optional[int]
    idempotency_key: Optional[str]


@dataclass(frozen=True)
class BudgetSnapshotDTO:
    """项目预算快照：池总额/用量/预留/剩余、超卖标记与用户池联动。"""

    project_id: str
    pool_total_gpu_hours: Decimal
    pool_used_gpu_hours: Decimal
    pool_reserved_gpu_hours: Decimal
    pool_remaining_gpu_hours: Decimal
    over_committed: bool
    agent_auto_approve_threshold_gpu_hours: Optional[Decimal]
    user_pool: Optional[UserPoolDTO]


@dataclass(frozen=True)
class BudgetSettleResult:
    """任务预算结算结果：退/补金额、终态与实际 GPU 小时。"""

    job_id: str
    settled: bool
    refund_amount: Decimal
    charge_amount: Decimal
    final_state: str
    actual_gpu_hours: Decimal
    over_commit_cleared: bool


@dataclass(frozen=True)
class SubmissionResult:
    """任务提交结果：作业 ID、状态、预留/预估 GPU 小时与幂等重放标记。"""

    job_id: str
    state: str
    reserved_gpu_hours: Decimal
    estimated_gpu_hours: Decimal
    repro_bundle: dict
    submitted_at: datetime
    idempotency_replay: bool = False


SCHEDULER_PLUGIN_ID = 'training-scheduler'
RUNNER_PLUGIN_PREFIX = 'training-runner-'
# 只读观测插件（agent-optimizer 等）允许通过 service-actor 通道走非用户身份的
# 跨项目只读查询。写路径仍然需要 actor.user_id（如 submit/cancel 由 agent
# 携带最终用户身份发起，不走 observer 通道）。
OBSERVER_PLUGIN_IDS = frozenset({'training-agent-optimizer'})

# 调度器 / 优化器并入 training-core 后的内进程服务身份：内进程直调
# （worker 线程无跨插件 invocation 上下文、或调用方即 core 本身）在 actor 的
# service_caller_plugin_id 中携带这两个身份，宿主认证层仅在接受该身份时授权。
# 身份值与合并前的插件 ID 保持一致，派发信封与 runner 侧校验不受影响。
CORE_PLUGIN_ID = 'training-core'
SCHEDULER_INTERNAL_IDENTITY = 'training-scheduler'
OBSERVER_INTERNAL_IDENTITY = 'training-agent-optimizer'
INTERNAL_SERVICE_IDENTITIES = frozenset(
    {SCHEDULER_INTERNAL_IDENTITY, OBSERVER_INTERNAL_IDENTITY}
)


@dataclass(frozen=True)
class SchedulerServiceActor(ActorContext):
    """调度器内进程服务身份：固定 service_caller_plugin_id 且不可被覆盖。"""

    is_superuser: bool = field(default=False, init=False)
    service_caller_plugin_id: str = field(default=SCHEDULER_INTERNAL_IDENTITY, init=False)


def is_scheduler_caller(caller_plugin_id: str) -> bool:
    """调用方是否为调度器插件。"""
    return str(caller_plugin_id or '') == SCHEDULER_PLUGIN_ID


def is_runner_caller(caller_plugin_id: str) -> bool:
    """调用方是否为任意 runner 插件（training-runner-* 前缀）。"""
    cid = str(caller_plugin_id or '')
    return cid.startswith(RUNNER_PLUGIN_PREFIX)


def is_observer_caller(caller_plugin_id: str) -> bool:
    """只读观测插件白名单：可以读取所有项目的任务/实验/项目元数据，
    但不能调用写路径（settle/update_state/submit/cancel）。"""
    return str(caller_plugin_id or '') in OBSERVER_PLUGIN_IDS


def is_core_internal_service_identity(caller_plugin_id: str, claimed_identity: str) -> bool:
    """合并后的内进程受信服务身份判定。

    仅当调用方是 core 本身（``CORE_PLUGIN_ID``）或无调用上下文（worker 线程
    纯内进程直调），且 actor 声明的身份属于 ``INTERNAL_SERVICE_IDENTITIES``
    时成立。其他任何调用方声明这两个身份一律拒绝，防止第三方插件伪造
    调度器/优化器服务身份。
    """
    caller = str(caller_plugin_id or '')
    claimed = str(claimed_identity or '')
    if caller not in (CORE_PLUGIN_ID, ''):
        return False
    return claimed in INTERNAL_SERVICE_IDENTITIES


# 调度器/优化器并入 core 后，调度器域 API（派发 ensure/commit、gang 成员
# 登记、状态机）在宿主侧的调用方表现为 core 本身（跨插件自调）或无调用
# 上下文（worker 线程纯内进程直调）。这些入口原先只接受 training-scheduler
# 插件身份；合并后以本集合判定「core 进程内部调用」，并保留旧调度器插件 ID
# 以兼容迁移期测试夹具。第三方插件经宿主网关调用时调用方必为其自身插件
# ID，不在集合内。
CORE_PROCESS_CALLERS = frozenset({CORE_PLUGIN_ID, SCHEDULER_PLUGIN_ID, ''})


def is_core_process_caller(caller_plugin_id: str) -> bool:
    """是否 core 进程内部调用方（core 自调、无上下文或旧调度器身份）。"""
    return str(caller_plugin_id or '') in CORE_PROCESS_CALLERS


__all__ = (
    'ActorContext',
    'DatasetUploadFileSpec',
    'ExternalTreeImportStart',
    'ExternalTreeImportEntry',
    'ProjectDTO',
    'UserPoolDTO',
    'ExperimentDTO',
    'EnvPresetVersionDTO',
    'DatasetVersionDTO',
    'DatasetListSummaryDTO',
    'DatasetConsumptionProfileDTO',
    'TrainingJobDTO',
    'BudgetSnapshotDTO',
    'BudgetSettleResult',
    'SubmissionResult',
    'SCHEDULER_PLUGIN_ID',
    'RUNNER_PLUGIN_PREFIX',
    'OBSERVER_PLUGIN_IDS',
    'CORE_PLUGIN_ID',
    'SCHEDULER_INTERNAL_IDENTITY',
    'OBSERVER_INTERNAL_IDENTITY',
    'INTERNAL_SERVICE_IDENTITIES',
    'is_scheduler_caller',
    'is_runner_caller',
    'is_observer_caller',
    'is_core_internal_service_identity',
    'CORE_PROCESS_CALLERS',
    'is_core_process_caller',
)
