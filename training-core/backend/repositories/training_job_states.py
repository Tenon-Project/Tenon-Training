"""TrainingJob 调度派发投影的 SDK V3 严格仓储边界。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unicodedata import category as unicode_category

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import parse_datetime_value

from ..models import JobState, RunnerKind


_MAX_IDENTIFIER_LENGTH = 128
_MAX_JOB_IDENTIFIER_LENGTH = 64
_MAX_ALLOCATIONS = 500
_MAX_VERSION = 2**63 - 1
_DISPATCH_ID_LENGTH = 64
_RUNNER_PLUGIN_IDS = MappingProxyType({
    RunnerKind.DOCKER: "training-runner-docker",
    RunnerKind.VENV: "training-runner-venv",
})
_JOB_RECORD_FIELDS = frozenset({
    "project_id",
    "experiment_id",
    "submitted_by_user_id",
    "state",
    "version",
    "runner_kind",
    "runner_exec_handle",
    "assigned_node_uuids_json",
    "assigned_gpu_alloc_ids_json",
    "state_changed_at",
    "idempotency_key",
})
_ATTEMPT_RECORD_FIELDS = frozenset({
    "job_id",
    "project_id",
    "experiment_id",
    "attempt_no",
    "version",
    "runner_exec_handle",
    "runner_kind",
    "state",
    "assigned_node_uuids_json",
    "assigned_gpu_alloc_ids_json",
    "idempotency_key",
})
_OUTBOX_RECORD_FIELDS = frozenset({
    "aggregate_id",
    "project_id",
    "event_type",
    "version",
    "idempotency_key",
    "payload_json",
    "published",
    "published_at",
    "failure_count",
    "last_error",
    "last_attempted_at",
    "dead_lettered_at",
    "created_at",
})
_DISPATCH_OUTBOX_PAYLOAD_FIELDS = frozenset({
    "allocation_ids",
    "attempt_id",
    "attempt_no",
    "dispatch_id",
    "exec_handle_id",
    "experiment_id",
    "job_id",
    "new_state",
    "node_uuid",
    "old_state",
    "project_id",
    "runner_kind",
    "runner_plugin_id",
    "transitioned_at",
})
_ATTEMPT_STATES = frozenset({
    "pending",
    "running",
    "completed",
    "failed",
    "cancelled",
    "killed",
    "preempted",
})
_DISPATCH_OUTBOX_EVENT = "training.job.dispatch_committed.v3"


class TrainingJobDispatchConflict(RuntimeError):
    """作业状态、版本或派发绑定不再满足固定迁移前置条件。"""


class TrainingJobDataContractViolation(RuntimeError):
    """Host 返回的 TrainingJob DTO 违反已声明的严格数据契约。"""


class TrainingJobDataAccessFailure(RuntimeError):
    """Host 或事务数据访问失败，且不暴露底层异常。"""


def _strict_identity(
    value: object,
    *,
    field_name: str,
    maximum: int = _MAX_IDENTIFIER_LENGTH,
) -> str:
    """校验严格身份标识：非空、去首尾空白、长度受限且不含空白/控制字符。"""
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > maximum
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if any(
        character.isspace()
        or ord(character) < 32
        or 127 <= ord(character) <= 159
        or unicode_category(character) in {"Cc", "Cf", "Cs"}
        for character in value
    ):
        raise ValueError(f"{field_name} 包含不安全字符")
    return value


def _strict_version(value: object, *, field_name: str) -> int:
    """校验有界非负 exact int 版本号。"""
    if type(value) is not int or not 0 <= value <= _MAX_VERSION:
        raise ValueError(f"{field_name} 必须是有界非负 exact int")
    return value


def _strict_utc_datetime(value: object, *, field_name: str) -> datetime:
    """校验 UTC-aware 的 exact datetime 并归一为 UTC 时区。"""
    if type(value) is not datetime:
        raise ValueError(f"{field_name} 必须是 exact datetime")
    try:
        offset = value.utcoffset()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是 UTC-aware datetime") from exc
    if value.tzinfo is None or offset != timedelta(0):
        raise ValueError(f"{field_name} 必须是 UTC-aware datetime")
    return value.astimezone(timezone.utc)


def _strict_host_utc_datetime(value: object, *, field_name: str) -> datetime:
    """校验 Host 返回的时间：exact datetime 或与规范 UTC ISO 字符串一致。"""
    if type(value) is datetime:
        return _strict_utc_datetime(value, field_name=field_name)
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} 必须是 exact datetime 或规范 ISO 字符串")
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise ValueError(f"{field_name} ISO 字符串无效")
    timestamp = _strict_utc_datetime(parsed, field_name=field_name)
    if value != timestamp.isoformat():
        raise ValueError(f"{field_name} 必须是规范 UTC ISO 字符串")
    return timestamp


def _strict_dispatch_id(value: object) -> str:
    """校验 dispatch_id 为 64 位小写十六进制字符串。"""
    if (
        type(value) is not str
        or len(value) != _DISPATCH_ID_LENGTH
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("dispatch_id 必须是 64 位小写十六进制")
    return value


def _strict_runner_binding(
    runner_kind: object,
    runner_plugin_id: object,
) -> tuple[str, str]:
    """校验 runner_kind 与其映射的 Runner 插件 id 严格配对。"""
    if type(runner_kind) is not str or runner_kind not in _RUNNER_PLUGIN_IDS:
        raise ValueError("runner_kind 无效")
    expected_plugin_id = _RUNNER_PLUGIN_IDS[runner_kind]
    if type(runner_plugin_id) is not str or runner_plugin_id != expected_plugin_id:
        raise ValueError("runner_plugin_id 与 runner_kind 不匹配")
    return runner_kind, runner_plugin_id


def _strict_allocation_ids(value: object) -> tuple[str, ...]:
    """校验 GPU 分配 id 元组：0..500 项、去重且身份合法。"""
    # CPU 任务派发不占用 GPU 设备，允许空 allocation tuple（调度器侧保证 GPU 任务
    # 的 allocation 数量与 gpu_request.count 一致）。
    if type(value) is not tuple or not 0 <= len(value) <= _MAX_ALLOCATIONS:
        raise TypeError("allocation_ids 必须是 0..500 项 exact tuple")
    rebuilt = tuple(
        _strict_identity(item, field_name="allocation_id")
        for item in value
    )
    if len(rebuilt) != len(set(rebuilt)):
        raise ValueError("allocation_ids 不允许重复")
    return rebuilt


class SchedulerDispatchBinding(tuple):
    """调度器提交给 training-core 的精确、深度冻结派发绑定。"""

    __slots__ = ()

    def __new__(
        cls: type["SchedulerDispatchBinding"],
        project_id: str,
        job_id: str,
        node_uuid: str,
        expected_job_version: int,
        dispatch_id: str,
        runner_kind: str,
        runner_plugin_id: str,
        exec_handle_id: str,
        allocation_ids: tuple[str, ...],
        transitioned_at: datetime,
    ) -> "SchedulerDispatchBinding":
        """构造并深校验派发绑定各字段；exec_handle_id 必须是 dispatch_id 的确定性派生。"""
        if cls is not SchedulerDispatchBinding:
            raise TypeError("SchedulerDispatchBinding 不允许子类")
        project = _strict_identity(
            project_id,
            field_name="project_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        job = _strict_identity(
            job_id,
            field_name="job_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        node = _strict_identity(
            node_uuid,
            field_name="node_uuid",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        version = _strict_version(
            expected_job_version,
            field_name="expected_job_version",
        )
        dispatch = _strict_dispatch_id(dispatch_id)
        kind, plugin_id = _strict_runner_binding(runner_kind, runner_plugin_id)
        expected_handle = f"dispatch-{dispatch}"
        if type(exec_handle_id) is not str or exec_handle_id != expected_handle:
            raise ValueError("exec_handle_id 不是确定性 dispatch handle")
        allocations = _strict_allocation_ids(allocation_ids)
        timestamp = _strict_utc_datetime(
            transitioned_at,
            field_name="transitioned_at",
        )
        return tuple.__new__(
            cls,
            (
                project,
                job,
                node,
                version,
                dispatch,
                kind,
                plugin_id,
                expected_handle,
                allocations,
                timestamp,
            ),
        )

    @property
    def project_id(self) -> str:
        """项目 id。"""
        return self[0]

    @property
    def job_id(self) -> str:
        """训练作业 id。"""
        return self[1]

    @property
    def node_uuid(self) -> str:
        """节点 uuid。"""
        return self[2]

    @property
    def expected_job_version(self) -> int:
        """期望的作业版本。"""
        return self[3]

    @property
    def dispatch_id(self) -> str:
        """派发 id。"""
        return self[4]

    @property
    def runner_kind(self) -> str:
        """运行器类型。"""
        return self[5]

    @property
    def runner_plugin_id(self) -> str:
        """运行器插件 id。"""
        return self[6]

    @property
    def exec_handle_id(self) -> str:
        """执行句柄 id（dispatch_id 的确定性派生）。"""
        return self[7]

    @property
    def allocation_ids(self) -> tuple[str, ...]:
        """GPU 分配 id 元组。"""
        return self[8]

    @property
    def transitioned_at(self) -> datetime:
        """状态流转时间。"""
        return self[9]


def rebuild_scheduler_dispatch_binding(value: object) -> SchedulerDispatchBinding:
    """拒绝子类和绕过公开构造器伪造的 tuple shape。"""

    if type(value) is not SchedulerDispatchBinding:
        raise TypeError("request 必须是精确 SchedulerDispatchBinding")
    raw = tuple(value)
    if len(raw) != 10:
        raise ValueError("SchedulerDispatchBinding tuple shape 无效")
    rebuilt = SchedulerDispatchBinding(*raw)
    if tuple(rebuilt) != raw:
        raise ValueError("SchedulerDispatchBinding 重建不一致")
    return rebuilt


class TrainingJobDispatchProjection(tuple):
    """不会暴露 Host DTO 或可变 JSON 的 TrainingJob 派发投影。"""

    __slots__ = ()

    def __new__(
        cls: type["TrainingJobDispatchProjection"],
        job_id: str,
        project_id: str,
        experiment_id: str,
        state: str,
        version: int,
        runner_kind: str,
        runner_plugin_id: str,
        dispatch_id: str,
        exec_handle_id: str,
        node_uuid: str,
        allocation_ids: tuple[str, ...],
        state_changed_at: datetime,
        submitted_by_user_id: int = 1,
    ) -> "TrainingJobDispatchProjection":
        """构造派发投影；state 必须是 ALLOCATING/DISPATCHING，句柄与 dispatch_id 一致。"""
        if cls is not TrainingJobDispatchProjection:
            raise TypeError("TrainingJobDispatchProjection 不允许子类")
        if type(state) is not str or state not in {
            JobState.ALLOCATING,
            JobState.DISPATCHING,
        }:
            raise ValueError("派发投影 state 无效")
        kind, plugin_id = _strict_runner_binding(runner_kind, runner_plugin_id)
        dispatch = _strict_dispatch_id(dispatch_id)
        expected_handle = f"dispatch-{dispatch}"
        if type(exec_handle_id) is not str or exec_handle_id != expected_handle:
            raise ValueError("派发投影 exec handle 无效")
        return tuple.__new__(
            cls,
            (
                _strict_identity(
                    job_id,
                    field_name="job_id",
                    maximum=_MAX_JOB_IDENTIFIER_LENGTH,
                ),
                _strict_identity(
                    project_id,
                    field_name="project_id",
                    maximum=_MAX_JOB_IDENTIFIER_LENGTH,
                ),
                _strict_identity(
                    experiment_id,
                    field_name="experiment_id",
                    maximum=_MAX_IDENTIFIER_LENGTH,
                ),
                state,
                _strict_version(version, field_name="version"),
                kind,
                plugin_id,
                dispatch,
                expected_handle,
                _strict_identity(
                    node_uuid,
                    field_name="node_uuid",
                    maximum=_MAX_JOB_IDENTIFIER_LENGTH,
                ),
                _strict_allocation_ids(allocation_ids),
                _strict_utc_datetime(
                    state_changed_at,
                    field_name="state_changed_at",
                ),
                _strict_version(
                    submitted_by_user_id,
                    field_name="submitted_by_user_id",
                ),
            ),
        )

    @property
    def job_id(self) -> str:
        """训练作业 id。"""
        return self[0]

    @property
    def project_id(self) -> str:
        """项目 id。"""
        return self[1]

    @property
    def experiment_id(self) -> str:
        """实验 id。"""
        return self[2]

    @property
    def state(self) -> str:
        """作业状态。"""
        return self[3]

    @property
    def version(self) -> int:
        """作业版本。"""
        return self[4]

    @property
    def runner_kind(self) -> str:
        """运行器类型。"""
        return self[5]

    @property
    def runner_plugin_id(self) -> str:
        """运行器插件 id。"""
        return self[6]

    @property
    def dispatch_id(self) -> str:
        """派发 id。"""
        return self[7]

    @property
    def exec_handle_id(self) -> str:
        """执行句柄 id。"""
        return self[8]

    @property
    def node_uuid(self) -> str:
        """节点 uuid。"""
        return self[9]

    @property
    def allocation_ids(self) -> tuple[str, ...]:
        """GPU 分配 id 元组。"""
        return self[10]

    @property
    def state_changed_at(self) -> datetime:
        """状态变更时间。"""
        return self[11]

    @property
    def submitted_by_user_id(self) -> int:
        """提交者用户 id（须为正整数）。"""
        value = self[12]
        if value <= 0:
            raise ValueError("submitted_by_user_id 必须为正整数")
        return value


class SchedulerJobDispatchResult(tuple):
    """固定 phase 与 replay 标记的不可变派发状态结果。"""

    __slots__ = ()

    def __new__(
        cls: type["SchedulerJobDispatchResult"],
        job: TrainingJobDispatchProjection,
        phase: str,
        replayed: bool,
    ) -> "SchedulerJobDispatchResult":
        """构造派发结果：校验 phase 与 job state 匹配（prepared→ALLOCATING，committed→DISPATCHING）。"""
        if cls is not SchedulerJobDispatchResult:
            raise TypeError("SchedulerJobDispatchResult 不允许子类")
        rebuilt_job = _rebuild_dispatch_projection(job)
        if type(phase) is not str or phase not in {"prepared", "committed"}:
            raise ValueError("result phase 无效")
        if type(replayed) is not bool:
            raise TypeError("result replayed 必须是 exact bool")
        expected_state = (
            JobState.ALLOCATING
            if phase == "prepared"
            else JobState.DISPATCHING
        )
        if rebuilt_job.state != expected_state:
            raise ValueError("result phase 与 job state 不匹配")
        return tuple.__new__(cls, (rebuilt_job, phase, replayed))

    @property
    def job(self) -> TrainingJobDispatchProjection:
        """派发投影。"""
        return self[0]

    @property
    def phase(self) -> str:
        """派发阶段（prepared/committed）。"""
        return self[1]

    @property
    def replayed(self) -> bool:
        """是否为幂等重放。"""
        return self[2]


class _SchedulerJobEnsureDispatchOutcome(tuple):
    """仓储分支产生的内部 ensure 结果，不作为公开返回值暴露。"""

    __slots__ = ()

    def __new__(
        cls: type["_SchedulerJobEnsureDispatchOutcome"],
        job: TrainingJobDispatchProjection,
        mode: str,
    ) -> "_SchedulerJobEnsureDispatchOutcome":
        """构造内部 ensure 结果：校验 mode 与 job state 匹配。"""
        if cls is not _SchedulerJobEnsureDispatchOutcome:
            raise TypeError("_SchedulerJobEnsureDispatchOutcome 不允许子类")
        rebuilt_job = _rebuild_dispatch_projection(job)
        if type(mode) is not str or mode not in {
            "prepared_created",
            "prepared_replay",
            "committed_replay",
        }:
            raise ValueError("ensure outcome mode 无效")
        expected_state = (
            JobState.DISPATCHING
            if mode == "committed_replay"
            else JobState.ALLOCATING
        )
        if rebuilt_job.state != expected_state:
            raise ValueError("ensure outcome mode 与 job state 不匹配")
        return tuple.__new__(cls, (rebuilt_job, mode))

    @property
    def job(self) -> TrainingJobDispatchProjection:
        """派发投影。"""
        return self[0]

    @property
    def mode(self) -> str:
        """ensure 结果模式。"""
        return self[1]


def _rebuild_dispatch_projection(
    value: object,
) -> TrainingJobDispatchProjection:
    """深重建派发投影：拒绝子类、tuple shape 异常与重建不一致。"""
    if type(value) is not TrainingJobDispatchProjection:
        raise TypeError("result job 必须是精确 TrainingJobDispatchProjection")
    raw = tuple(value)
    if len(raw) != 13:
        raise ValueError("TrainingJobDispatchProjection tuple shape 无效")
    rebuilt = TrainingJobDispatchProjection(*raw)
    if tuple(rebuilt) != raw:
        raise ValueError("TrainingJobDispatchProjection 重建不一致")
    return rebuilt


def rebuild_scheduler_job_dispatch_result(
    value: object,
    *,
    request: SchedulerDispatchBinding,
    expected_phase: str,
) -> SchedulerJobDispatchResult:
    """深重建派发结果并核对 phase 与请求派发绑定的全部一致性。"""
    if type(value) is not SchedulerJobDispatchResult:
        raise TypeError("repository result 必须是精确 SchedulerJobDispatchResult")
    raw = tuple(value)
    if len(raw) != 3:
        raise ValueError("repository result tuple shape 无效")
    try:
        rebuilt = SchedulerJobDispatchResult(*raw)
    except (TypeError, ValueError):
        raise ValueError("repository result 深重建失败") from None
    if (value.job, value.phase, value.replayed) != raw or tuple(rebuilt) != raw:
        raise ValueError("repository result raw/exposed 值不一致")
    if rebuilt.phase != expected_phase:
        raise ValueError("repository result phase 与请求不匹配")
    job = rebuilt.job
    expected_version = request.expected_job_version + (
        1 if expected_phase == "prepared" else 2
    )
    if (
        job.job_id != request.job_id
        or job.project_id != request.project_id
        or job.version != expected_version
        or job.runner_kind != request.runner_kind
        or job.runner_plugin_id != request.runner_plugin_id
        or job.dispatch_id != request.dispatch_id
        or job.exec_handle_id != request.exec_handle_id
        or job.node_uuid != request.node_uuid
        or job.allocation_ids != request.allocation_ids
    ):
        raise ValueError("repository result 与请求派发绑定不匹配")
    return rebuilt


def rebuild_scheduler_job_ensure_dispatch_result(
    value: object,
    *,
    request: SchedulerDispatchBinding,
) -> SchedulerJobDispatchResult:
    """把仓储内部 ensure 结果归一为公开派发结果，并按 mode 推导 phase 与版本。"""
    if type(value) is not _SchedulerJobEnsureDispatchOutcome:
        raise TypeError("repository ensure outcome 类型无效")
    raw = tuple(value)
    if len(raw) != 2:
        raise ValueError("repository ensure outcome tuple shape 无效")
    try:
        rebuilt = _SchedulerJobEnsureDispatchOutcome(*raw)
    except (TypeError, ValueError):
        raise ValueError("repository ensure outcome 深重建失败") from None
    if (value.job, value.mode) != raw or tuple(rebuilt) != raw:
        raise ValueError("repository ensure outcome raw/exposed 值不一致")
    phase = "prepared"
    replayed = rebuilt.mode == "prepared_replay"
    expected_version = request.expected_job_version + 1
    if rebuilt.mode == "committed_replay":
        phase = "committed"
        replayed = True
        expected_version = request.expected_job_version + 2
    elif rebuilt.mode == "prepared_created" and (
        rebuilt.job.state_changed_at != request.transitioned_at
    ):
        raise ValueError("repository ensure 首次 prepared 时间与请求不匹配")
    job = rebuilt.job
    if (
        job.job_id != request.job_id
        or job.project_id != request.project_id
        or job.version != expected_version
        or job.runner_kind != request.runner_kind
        or job.runner_plugin_id != request.runner_plugin_id
        or job.dispatch_id != request.dispatch_id
        or job.exec_handle_id != request.exec_handle_id
        or job.node_uuid != request.node_uuid
        or job.allocation_ids != request.allocation_ids
    ):
        raise ValueError("repository ensure result 与请求派发绑定不匹配")
    return SchedulerJobDispatchResult(job, phase, replayed)


class _TrainingJobRecord(tuple):
    """仅供仓储内部使用的严格深重建记录。"""

    __slots__ = ()

    def __new__(
        cls: type["_TrainingJobRecord"],
        job_id: str,
        project_id: str,
        experiment_id: str,
        state: str,
        version: int,
        runner_kind: str | None,
        runner_exec_handle: str | None,
        assigned_node_uuids: tuple[str, ...],
        assigned_gpu_alloc_ids: tuple[str, ...],
        state_changed_at: datetime | None,
        idempotency_key: str | None,
        submitted_by_user_id: int,
    ) -> "_TrainingJobRecord":
        """构造仅供仓储内部使用的训练作业记录 tuple（不做额外校验）。"""
        if cls is not _TrainingJobRecord:
            raise TypeError("_TrainingJobRecord 不允许子类")
        return tuple.__new__(
            cls,
            (
                job_id,
                project_id,
                experiment_id,
                state,
                version,
                runner_kind,
                runner_exec_handle,
                assigned_node_uuids,
                assigned_gpu_alloc_ids,
                state_changed_at,
                idempotency_key,
                submitted_by_user_id,
            ),
        )

    job_id = property(lambda self: self[0])
    project_id = property(lambda self: self[1])
    experiment_id = property(lambda self: self[2])
    state = property(lambda self: self[3])
    version = property(lambda self: self[4])
    runner_kind = property(lambda self: self[5])
    runner_exec_handle = property(lambda self: self[6])
    assigned_node_uuids = property(lambda self: self[7])
    assigned_gpu_alloc_ids = property(lambda self: self[8])
    state_changed_at = property(lambda self: self[9])
    idempotency_key = property(lambda self: self[10])
    submitted_by_user_id = property(lambda self: self[11])


def _strict_optional_text(
    value: object,
    *,
    field_name: str,
    maximum: int,
) -> str | None:
    """校验可空文本字段：None 返回 None，空串保留，其余走严格身份校验。"""
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"{field_name} 无效")
    if value == "":
        return ""
    return _strict_identity(value, field_name=field_name, maximum=maximum)


def _strict_json_identity_list(
    value: object,
    *,
    field_name: str,
    maximum_items: int,
) -> tuple[str, ...]:
    """校验有界 exact JSON 身份列表：不超限、去重且逐项严格校验。"""
    if type(value) is not list or len(value) > maximum_items:
        raise ValueError(f"{field_name} 必须是有界 exact JSON list")
    rebuilt = tuple(
        _strict_identity(item, field_name=field_name)
        for item in value
    )
    if len(rebuilt) != len(set(rebuilt)):
        raise ValueError(f"{field_name} 身份重复")
    return rebuilt


def _strict_job_record(
    record: object,
    *,
    request: SchedulerDispatchBinding,
    expected_state: str | None = None,
    expected_version: int | None = None,
    expected_binding: bool = False,
) -> _TrainingJobRecord:
    """严格校验 Host 返回的 TrainingJob DTO：字段集、身份、版本与可选期望条件。"""
    error_message = "TrainingJob Host 记录违反严格数据契约"
    if type(record) is not RecordDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_record = tuple(record)
    if len(raw_record) != 5:
        raise TrainingJobDataContractViolation(error_message)
    try:
        exposed_record = (
            record.key,
            record.fields,
            record.version,
            record.relations,
            record.created,
        )
        if (
            exposed_record != raw_record
            or type(record.key) is not RecordKey
            or type(record.fields) is not MappingProxyType
            or type(record.relations) is not MappingProxyType
            or record.relations
            or type(record.created) is not bool
            or record.created
            or frozenset(record.fields) != _JOB_RECORD_FIELDS
        ):
            raise ValueError(error_message)
        raw_key = tuple(record.key)
        if len(raw_key) != 1 or (record.key.id,) != raw_key:
            raise ValueError(error_message)
        rebuilt_key = RecordKey(*raw_key)
        rebuilt_dto = RecordDTO(*raw_record)
        if tuple(rebuilt_dto) != raw_record:
            raise ValueError(error_message)
        fields = rebuilt_dto.fields
        job_id = _strict_identity(
            rebuilt_key.id,
            field_name="job_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        if job_id != request.job_id:
            raise ValueError(error_message)
        project_id = _strict_identity(
            fields["project_id"],
            field_name="project_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        if project_id != request.project_id:
            raise ValueError(error_message)
        experiment_id = _strict_identity(
            fields["experiment_id"],
            field_name="experiment_id",
        )
        submitted_by_user_id = _strict_version(
            fields["submitted_by_user_id"],
            field_name="submitted_by_user_id",
        )
        if submitted_by_user_id <= 0:
            raise ValueError(error_message)
        state = fields["state"]
        if type(state) is not str or state not in JobState.ALL:
            raise ValueError(error_message)
        version = _strict_version(
            rebuilt_dto.version,
            field_name="record.version",
        )
        if (
            type(fields["version"]) is not int
            or fields["version"] != version
        ):
            raise ValueError(error_message)
        runner_kind = _strict_optional_text(
            fields["runner_kind"],
            field_name="runner_kind",
            maximum=20,
        )
        if runner_kind not in {None, "", *RunnerKind.ALL}:
            raise ValueError(error_message)
        runner_handle = _strict_optional_text(
            fields["runner_exec_handle"],
            field_name="runner_exec_handle",
            maximum=200,
        )
        assigned_nodes = _strict_json_identity_list(
            fields["assigned_node_uuids_json"],
            field_name="assigned_node_uuids_json",
            maximum_items=1,
        )
        assigned_allocations = _strict_json_identity_list(
            fields["assigned_gpu_alloc_ids_json"],
            field_name="assigned_gpu_alloc_ids_json",
            maximum_items=_MAX_ALLOCATIONS,
        )
        raw_timestamp = fields["state_changed_at"]
        state_changed_at = (
            None
            if raw_timestamp is None
            else _strict_host_utc_datetime(
                raw_timestamp,
                field_name="state_changed_at",
            )
        )
        idempotency_key = _strict_optional_text(
            fields["idempotency_key"],
            field_name="idempotency_key",
            maximum=100,
        )
        rebuilt = _TrainingJobRecord(
            job_id,
            project_id,
            experiment_id,
            state,
            version,
            runner_kind,
            runner_handle,
            assigned_nodes,
            assigned_allocations,
            state_changed_at,
            idempotency_key,
            submitted_by_user_id,
        )
        if expected_state is not None and rebuilt.state != expected_state:
            raise ValueError(error_message)
        if expected_version is not None and rebuilt.version != expected_version:
            raise ValueError(error_message)
        if expected_binding and not _binding_matches(rebuilt, request):
            raise ValueError(error_message)
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc
    return rebuilt


def _strict_job_page(
    page: object,
    *,
    request: SchedulerDispatchBinding,
) -> _TrainingJobRecord | None:
    """校验单页 TrainingJob 查询响应形状；无命中返回 None。"""
    error_message = "TrainingJob Host 分页违反严格数据契约"
    if type(page) is not PageDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_page = tuple(page)
    if len(raw_page) != 4:
        raise TrainingJobDataContractViolation(error_message)
    try:
        exposed_page = (
            page.records,
            page.total,
            page.page,
            page.page_size,
        )
    except (IndexError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc
    if (
        exposed_page != raw_page
        or type(page.records) is not tuple
        or type(page.total) is not int
        or page.total not in {0, 1}
        or type(page.page) is not int
        or page.page != 1
        or type(page.page_size) is not int
        or page.page_size != 1
        or len(page.records) != page.total
    ):
        raise TrainingJobDataContractViolation(error_message)
    try:
        rebuilt_page = PageDTO(*raw_page)
    except (TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc
    if tuple(rebuilt_page) != raw_page:
        raise TrainingJobDataContractViolation(error_message)
    if not rebuilt_page.records:
        return None
    return _strict_job_record(rebuilt_page.records[0], request=request)


class _TrainingJobAttemptRecord(tuple):
    """仓储内部使用的当前 Attempt 严格投影。"""

    __slots__ = ()

    def __new__(
        cls: type["_TrainingJobAttemptRecord"],
        attempt_id: str,
        job_id: str,
        project_id: str,
        experiment_id: str,
        attempt_no: int,
        version: int,
        runner_exec_handle: str | None,
        runner_kind: str | None,
        state: str,
        assigned_node_uuids: tuple[str, ...],
        assigned_gpu_alloc_ids: tuple[str, ...],
        idempotency_key: str | None,
    ) -> "_TrainingJobAttemptRecord":
        """构造仓储内部使用的当前 Attempt 严格投影 tuple。"""
        if cls is not _TrainingJobAttemptRecord:
            raise TypeError("_TrainingJobAttemptRecord 不允许子类")
        return tuple.__new__(
            cls,
            (
                attempt_id,
                job_id,
                project_id,
                experiment_id,
                attempt_no,
                version,
                runner_exec_handle,
                runner_kind,
                state,
                assigned_node_uuids,
                assigned_gpu_alloc_ids,
                idempotency_key,
            ),
        )

    attempt_id = property(lambda self: self[0])
    job_id = property(lambda self: self[1])
    project_id = property(lambda self: self[2])
    experiment_id = property(lambda self: self[3])
    attempt_no = property(lambda self: self[4])
    version = property(lambda self: self[5])
    runner_exec_handle = property(lambda self: self[6])
    runner_kind = property(lambda self: self[7])
    state = property(lambda self: self[8])
    assigned_node_uuids = property(lambda self: self[9])
    assigned_gpu_alloc_ids = property(lambda self: self[10])
    idempotency_key = property(lambda self: self[11])


def _strict_attempt_record(
    record: object,
    *,
    request: SchedulerDispatchBinding,
    experiment_id: str,
) -> _TrainingJobAttemptRecord:
    """严格校验 Host 返回的 TrainingJobAttempt DTO，归属必须与请求绑定一致。"""
    error_message = "TrainingJobAttempt Host 记录违反严格数据契约"
    if type(record) is not RecordDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_record = tuple(record)
    if len(raw_record) != 5:
        raise TrainingJobDataContractViolation(error_message)
    try:
        if (
            (record.key, record.fields, record.version, record.relations, record.created)
            != raw_record
            or type(record.key) is not RecordKey
            or type(record.fields) is not MappingProxyType
            or type(record.relations) is not MappingProxyType
            or record.relations
            or type(record.created) is not bool
            or record.created
            or frozenset(record.fields) != _ATTEMPT_RECORD_FIELDS
        ):
            raise ValueError(error_message)
        raw_key = tuple(record.key)
        if len(raw_key) != 1 or (record.key.id,) != raw_key:
            raise ValueError(error_message)
        rebuilt_key = RecordKey(*raw_key)
        rebuilt_dto = RecordDTO(*raw_record)
        if tuple(rebuilt_dto) != raw_record:
            raise ValueError(error_message)
        fields = rebuilt_dto.fields
        attempt_id = _strict_identity(
            rebuilt_key.id,
            field_name="attempt_id",
            maximum=_MAX_IDENTIFIER_LENGTH,
        )
        job_id = _strict_identity(
            fields["job_id"],
            field_name="attempt.job_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        project_id = _strict_identity(
            fields["project_id"],
            field_name="attempt.project_id",
            maximum=_MAX_JOB_IDENTIFIER_LENGTH,
        )
        attempt_experiment_id = _strict_identity(
            fields["experiment_id"],
            field_name="attempt.experiment_id",
        )
        attempt_no = fields["attempt_no"]
        if type(attempt_no) is not int or attempt_no <= 0:
            raise ValueError(error_message)
        version = _strict_version(
            rebuilt_dto.version,
            field_name="attempt.version",
        )
        if type(fields["version"]) is not int or fields["version"] != version:
            raise ValueError(error_message)
        runner_exec_handle = _strict_optional_text(
            fields["runner_exec_handle"],
            field_name="attempt.runner_exec_handle",
            maximum=200,
        )
        runner_kind = _strict_optional_text(
            fields["runner_kind"],
            field_name="attempt.runner_kind",
            maximum=20,
        )
        state = fields["state"]
        if type(state) is not str or state not in _ATTEMPT_STATES:
            raise ValueError(error_message)
        assigned_nodes = _strict_json_identity_list(
            fields["assigned_node_uuids_json"],
            field_name="attempt.assigned_node_uuids_json",
            maximum_items=1,
        )
        assigned_allocations = _strict_json_identity_list(
            fields["assigned_gpu_alloc_ids_json"],
            field_name="attempt.assigned_gpu_alloc_ids_json",
            maximum_items=_MAX_ALLOCATIONS,
        )
        idempotency_key = _strict_optional_text(
            fields["idempotency_key"],
            field_name="attempt.idempotency_key",
            maximum=120,
        )
        if (
            job_id != request.job_id
            or project_id != request.project_id
            or attempt_experiment_id != experiment_id
        ):
            raise ValueError(error_message)
        return _TrainingJobAttemptRecord(
            attempt_id,
            job_id,
            project_id,
            attempt_experiment_id,
            attempt_no,
            version,
            runner_exec_handle,
            runner_kind,
            state,
            assigned_nodes,
            assigned_allocations,
            idempotency_key,
        )
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc


def _strict_attempt_page(
    page: object,
    *,
    request: SchedulerDispatchBinding,
    experiment_id: str,
    exact_handle_query: bool,
) -> _TrainingJobAttemptRecord | None:
    """校验单页 TrainingJobAttempt 查询响应；精确句柄查询最多一条。"""
    error_message = "TrainingJobAttempt Host 分页违反严格数据契约"
    if type(page) is not PageDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_page = tuple(page)
    if len(raw_page) != 4:
        raise TrainingJobDataContractViolation(error_message)
    try:
        exposed = (page.records, page.total, page.page, page.page_size)
        if (
            exposed != raw_page
            or type(page.records) is not tuple
            or type(page.total) is not int
            or page.total < 0
            or (exact_handle_query and page.total > 1)
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or len(page.records) != min(page.total, 1)
        ):
            raise ValueError(error_message)
        rebuilt = PageDTO(*raw_page)
        if tuple(rebuilt) != raw_page:
            raise ValueError(error_message)
    except (IndexError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc
    if not rebuilt.records:
        return None
    return _strict_attempt_record(
        rebuilt.records[0],
        request=request,
        experiment_id=experiment_id,
    )


def _attempt_binding_matches(
    attempt: _TrainingJobAttemptRecord,
    request: SchedulerDispatchBinding,
) -> bool:
    """判断 Attempt 的 Runner 绑定是否与派发请求完全一致。"""
    return (
        attempt.runner_kind == request.runner_kind
        and attempt.runner_exec_handle == request.exec_handle_id
        and attempt.assigned_node_uuids == (request.node_uuid,)
        and attempt.assigned_gpu_alloc_ids == request.allocation_ids
    )


def _attempt_binding_is_compatible(
    attempt: _TrainingJobAttemptRecord,
    request: SchedulerDispatchBinding,
) -> bool:
    """判断 Attempt 绑定与请求兼容：各字段为 None/空（尚未写入）或完全一致。"""
    return (
        attempt.runner_kind in {None, "", request.runner_kind}
        and attempt.runner_exec_handle in {None, "", request.exec_handle_id}
        and attempt.assigned_node_uuids in {(), (request.node_uuid,)}
        and attempt.assigned_gpu_alloc_ids in {(), request.allocation_ids}
    )


def _attempt_query(
    request: SchedulerDispatchBinding,
    *,
    runner_exec_handle: str | None,
) -> DataQuery:
    """构造 Attempt 查询：按项目与任务过滤，可选精确句柄，取最新一次尝试。"""
    filters = [
        DataFilter("project_id", "eq", request.project_id),
        DataFilter("job_id", "eq", request.job_id),
    ]
    if runner_exec_handle is not None:
        filters.append(
            DataFilter("runner_exec_handle", "eq", runner_exec_handle)
        )
    return DataQuery(
        filters=tuple(filters),
        ordering=(DataSort("attempt_no", "desc"),),
        page=1,
        page_size=1,
        select=tuple(sorted(_ATTEMPT_RECORD_FIELDS)),
    )


def _synchronize_dispatch_attempt(
    repository: object,
    *,
    request: SchedulerDispatchBinding,
    job: _TrainingJobRecord,
) -> _TrainingJobAttemptRecord:
    """读取并同步当前 Runner Attempt 的派发绑定；缺失或不兼容抛冲突。"""
    try:
        attempt = _strict_attempt_page(
            repository.list(
                _attempt_query(
                    request,
                    runner_exec_handle=request.exec_handle_id,
                )
            ),
            request=request,
            experiment_id=job.experiment_id,
            exact_handle_query=True,
        )
        if attempt is None:
            attempt = _strict_attempt_page(
                repository.list(
                    _attempt_query(request, runner_exec_handle=None)
                ),
                request=request,
                experiment_id=job.experiment_id,
                exact_handle_query=False,
            )
    except TrainingJobDataContractViolation:
        raise
    except Exception:
        raise TrainingJobDataAccessFailure(
            "TrainingJobAttempt 查询失败"
        ) from None
    if attempt is None:
        raise TrainingJobDispatchConflict("训练作业缺少当前 Runner Attempt")
    if not _attempt_binding_is_compatible(attempt, request):
        raise TrainingJobDispatchConflict("当前 Runner Attempt 派发绑定冲突")
    if _attempt_binding_matches(attempt, request):
        return attempt
    try:
        updated_response = repository.update(
            RecordKey(attempt.attempt_id),
            UpdateRecord({
                "runner_kind": request.runner_kind,
                "runner_exec_handle": request.exec_handle_id,
                "assigned_node_uuids_json": [request.node_uuid],
                "assigned_gpu_alloc_ids_json": list(request.allocation_ids),
            }),
            expected_version=attempt.version,
            select=tuple(sorted(_ATTEMPT_RECORD_FIELDS)),
        )
    except PluginConflictError:
        raise TrainingJobDispatchConflict(
            "当前 Runner Attempt CAS 更新冲突"
        ) from None
    except Exception:
        raise TrainingJobDataAccessFailure(
            "当前 Runner Attempt 数据访问失败"
        ) from None
    updated = _strict_attempt_record(
        updated_response,
        request=request,
        experiment_id=job.experiment_id,
    )
    if (
        updated.attempt_id != attempt.attempt_id
        or updated.attempt_no != attempt.attempt_no
        or updated.version != attempt.version + 1
        or updated.state != attempt.state
        or updated.idempotency_key != attempt.idempotency_key
        or not _attempt_binding_matches(updated, request)
    ):
        raise TrainingJobDataContractViolation(
            "TrainingJobAttempt CAS 响应违反严格数据契约"
        )
    return updated


def _dispatch_outbox_payload(
    *,
    request: SchedulerDispatchBinding,
    job: _TrainingJobRecord,
    attempt: _TrainingJobAttemptRecord,
) -> dict[str, object]:
    """构造派发提交 outbox 事件载荷；任务缺少迁移时间视为契约违规。"""
    if job.state_changed_at is None:
        raise TrainingJobDataContractViolation(
            "TrainingJob 缺少持久化派发迁移时间"
        )
    return {
        "allocation_ids": list(request.allocation_ids),
        "attempt_id": attempt.attempt_id,
        "attempt_no": attempt.attempt_no,
        "dispatch_id": request.dispatch_id,
        "exec_handle_id": request.exec_handle_id,
        "experiment_id": job.experiment_id,
        "job_id": job.job_id,
        "new_state": JobState.DISPATCHING,
        "node_uuid": request.node_uuid,
        "old_state": JobState.ALLOCATING,
        "project_id": job.project_id,
        "runner_kind": request.runner_kind,
        "runner_plugin_id": request.runner_plugin_id,
        "transitioned_at": job.state_changed_at.isoformat(),
    }


def _strict_dispatch_outbox_record(
    record: object,
    *,
    request: SchedulerDispatchBinding,
    payload: dict[str, object],
    existing_conflict: bool = False,
) -> None:
    """严格校验派发 outbox 记录：字段、载荷、幂等键与未发布状态。"""
    error_message = "JobOutboxEvent Host 记录违反严格数据契约"
    if type(record) is not RecordDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_record = tuple(record)
    if len(raw_record) != 5:
        raise TrainingJobDataContractViolation(error_message)
    try:
        if (
            (record.key, record.fields, record.version, record.relations, record.created)
            != raw_record
            or type(record.key) is not RecordKey
            or type(record.fields) is not MappingProxyType
            or type(record.relations) is not MappingProxyType
            or record.relations
            or type(record.created) is not bool
            or frozenset(record.fields) != _OUTBOX_RECORD_FIELDS
        ):
            raise ValueError(error_message)
        raw_key = tuple(record.key)
        if len(raw_key) != 1 or (record.key.id,) != raw_key:
            raise ValueError(error_message)
        rebuilt_key = RecordKey(*raw_key)
        rebuilt_dto = RecordDTO(*raw_record)
        if tuple(rebuilt_dto) != raw_record:
            raise ValueError(error_message)
        _strict_identity(
            rebuilt_key.id,
            field_name="outbox_event_id",
            maximum=_MAX_IDENTIFIER_LENGTH,
        )
        fields = rebuilt_dto.fields
        version = _strict_version(
            rebuilt_dto.version,
            field_name="outbox.version",
        )
        if type(fields["version"]) is not int or fields["version"] != version:
            raise ValueError(error_message)
        returned_payload = fields["payload_json"]
        if (
            type(returned_payload) is not dict
            or frozenset(returned_payload) != _DISPATCH_OUTBOX_PAYLOAD_FIELDS
            or type(returned_payload["attempt_no"]) is not int
            or returned_payload["attempt_no"] <= 0
            or type(returned_payload["allocation_ids"]) is not list
            or any(
                type(item) is not str
                for item in returned_payload["allocation_ids"]
            )
            or any(
                type(returned_payload[field_name]) is not str
                for field_name in _DISPATCH_OUTBOX_PAYLOAD_FIELDS
                - {"attempt_no", "allocation_ids"}
            )
        ):
            raise ValueError(error_message)
        expected_key = f"scheduler-dispatch:{request.dispatch_id}"
        for field_name in (
            "aggregate_id",
            "project_id",
            "event_type",
            "idempotency_key",
        ):
            _strict_identity(
                fields[field_name],
                field_name=f"outbox.{field_name}",
                maximum=128,
            )
        if (
            fields["aggregate_id"] != request.job_id
            or fields["project_id"] != request.project_id
            or fields["event_type"] != _DISPATCH_OUTBOX_EVENT
            or fields["idempotency_key"] != expected_key
            or returned_payload != payload
        ):
            if existing_conflict:
                raise TrainingJobDispatchConflict(
                    "派发 Outbox 幂等绑定冲突"
                )
            raise ValueError(error_message)
        if (
            fields["published"] is not False
            or fields["published_at"] is not None
            or type(fields["failure_count"]) is not int
            or fields["failure_count"] != 0
            or type(fields["last_error"]) is not str
            or fields["last_error"] != ""
            or fields["last_attempted_at"] is not None
            or fields["dead_lettered_at"] is not None
        ):
            raise ValueError(error_message)
        _strict_host_utc_datetime(
            fields["created_at"],
            field_name="outbox.created_at",
        )
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc


def _strict_dispatch_outbox_page(
    page: object,
    *,
    request: SchedulerDispatchBinding,
    payload: dict[str, object],
) -> bool:
    """校验派发 outbox 单页响应；有命中时严格比对既有记录并返回 True。"""
    error_message = "JobOutboxEvent Host 分页违反严格数据契约"
    if type(page) is not PageDTO:
        raise TrainingJobDataContractViolation(error_message)
    raw_page = tuple(page)
    if len(raw_page) != 4:
        raise TrainingJobDataContractViolation(error_message)
    try:
        exposed = (page.records, page.total, page.page, page.page_size)
        if (
            exposed != raw_page
            or type(page.records) is not tuple
            or type(page.total) is not int
            or page.total not in {0, 1}
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or len(page.records) != page.total
        ):
            raise ValueError(error_message)
        rebuilt = PageDTO(*raw_page)
        if tuple(rebuilt) != raw_page:
            raise ValueError(error_message)
    except (IndexError, TypeError, ValueError) as exc:
        raise TrainingJobDataContractViolation(error_message) from exc
    if not rebuilt.records:
        return False
    _strict_dispatch_outbox_record(
        rebuilt.records[0],
        request=request,
        payload=payload,
        existing_conflict=True,
    )
    return True


def _resolve_dispatch_outbox_create_conflict(
    repository: object,
    *,
    request: SchedulerDispatchBinding,
    payload: dict[str, object],
) -> None:
    """复核幂等键冲突：既有事件与本次派发一致则收敛，否则视为数据访问失败。"""
    idempotency_key = f"scheduler-dispatch:{request.dispatch_id}"
    try:
        page = repository.list(DataQuery(
            filters=(DataFilter("idempotency_key", "eq", idempotency_key),),
            page=1,
            page_size=1,
            select=tuple(sorted(_OUTBOX_RECORD_FIELDS)),
        ))
    except Exception:
        raise TrainingJobDataAccessFailure(
            "派发 Outbox 冲突复核失败"
        ) from None
    if not _strict_dispatch_outbox_page(
        page,
        request=request,
        payload=payload,
    ):
        raise TrainingJobDataAccessFailure(
            "派发 Outbox 创建并发失败"
        )


def _create_dispatch_outbox(
    repository: object,
    *,
    request: SchedulerDispatchBinding,
    job: _TrainingJobRecord,
    attempt: _TrainingJobAttemptRecord,
) -> None:
    """以派发 id 为幂等键写入派发提交事件；冲突时复核既有事件收敛。"""
    payload = _dispatch_outbox_payload(
        request=request,
        job=job,
        attempt=attempt,
    )
    idempotency_key = f"scheduler-dispatch:{request.dispatch_id}"
    try:
        response = repository.create(
            CreateRecord({
                "aggregate_id": job.job_id,
                "project_id": job.project_id,
                "event_type": _DISPATCH_OUTBOX_EVENT,
                "payload_json": payload,
                "published": False,
                "published_at": None,
                "failure_count": 0,
                "last_error": "",
                "last_attempted_at": None,
                "dead_lettered_at": None,
            }),
            idempotency_key=idempotency_key,
            select=tuple(sorted(_OUTBOX_RECORD_FIELDS)),
        )
    except PluginConflictError:
        _resolve_dispatch_outbox_create_conflict(
            repository,
            request=request,
            payload=payload,
        )
        return
    except Exception:
        raise TrainingJobDataAccessFailure("派发 Outbox 创建失败") from None
    _strict_dispatch_outbox_record(
        response,
        request=request,
        payload=payload,
    )


def _binding_matches(
    record: _TrainingJobRecord,
    request: SchedulerDispatchBinding,
) -> bool:
    """判断任务行的 Runner 绑定是否与派发请求完全一致。"""
    return (
        record.runner_kind == request.runner_kind
        and record.runner_exec_handle == request.exec_handle_id
        and record.assigned_node_uuids == (request.node_uuid,)
        and record.assigned_gpu_alloc_ids == request.allocation_ids
    )


def _prepared_binding_matches(
    record: _TrainingJobRecord,
    request: SchedulerDispatchBinding,
) -> bool:
    """prepared 重放用的宽松绑定校验。

    只比对真正决定「任务被派发到哪、由哪个 Runner 执行、占用哪些分配」的事实。
    ``runner_exec_handle`` 由 Scheduler 的 dispatch_id 派生，而 dispatch_id 覆盖
    队列条目版本，该版本在 prepare 后仍会推进；此处若沿用严格比对，任务会在
    ensure 阶段永久冲突（实测表现为 allocating 与 queued 之间无限重试）。
    """
    return (
        record.runner_kind == request.runner_kind
        and bool(record.runner_exec_handle)
        and record.assigned_node_uuids == (request.node_uuid,)
        and record.assigned_gpu_alloc_ids == request.allocation_ids
    )


def _projection(
    record: _TrainingJobRecord,
    request: SchedulerDispatchBinding,
    *,
    prepared_replay: bool = False,
) -> TrainingJobDispatchProjection:
    """构造派发投影；prepared 重放时回显本次绑定的时间戳（见函数内注释）。"""
    matches = (
        _prepared_binding_matches(record, request)
        if prepared_replay
        else _binding_matches(record, request)
    )
    if not matches or record.state_changed_at is None:
        raise TrainingJobDataContractViolation(
            "TrainingJob 派发绑定投影违反严格数据契约"
        )
    # prepared 重放不写行，行内 state_changed_at 仍是首次 ensure 的旧时间戳；
    # 派发失败补偿后队列条目重新领取会推进 transitioned_at（进而改变
    # dispatch_id/exec_handle），若响应回显行内旧值，调度器侧的严格等值校验
    # 每轮必失败，任务永久卡死在 allocating（实测三任务死锁且无任何日志）。
    # 与 dispatch_id/exec_handle_id 的既有重放收敛口径一致：回显本次绑定
    # 的时间戳，行值由 commit 阶段以同一 binding 时间戳落库对齐。
    state_changed_at = (
        request.transitioned_at if prepared_replay else record.state_changed_at
    )
    return TrainingJobDispatchProjection(
        job_id=record.job_id,
        project_id=record.project_id,
        experiment_id=record.experiment_id,
        state=record.state,
        version=record.version,
        runner_kind=request.runner_kind,
        runner_plugin_id=request.runner_plugin_id,
        dispatch_id=request.dispatch_id,
        exec_handle_id=request.exec_handle_id,
        node_uuid=request.node_uuid,
        allocation_ids=request.allocation_ids,
        state_changed_at=state_changed_at,
        submitted_by_user_id=record.submitted_by_user_id,
    )


def _require_transition_timestamp(
    record: _TrainingJobRecord,
    request: SchedulerDispatchBinding,
) -> None:
    """要求任务行的迁移时间与请求绑定一致，否则视为契约违规。"""
    if record.state_changed_at != request.transitioned_at:
        raise TrainingJobDataContractViolation(
            "TrainingJob 首次迁移时间违反严格数据契约"
        )


class TrainingJobDispatchStateRepository:
    """训练任务派发状态仓储：固定派发 CAS 与崩溃感知的 crash-aware ensure。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _query(request: SchedulerDispatchBinding) -> DataQuery:
        """构造按项目与任务 id 的单行查询。"""
        return DataQuery(
            filters=(
                DataFilter("project_id", "eq", request.project_id),
                DataFilter("id", "eq", request.job_id),
            ),
            page=1,
            page_size=1,
            select=tuple(sorted(_JOB_RECORD_FIELDS)),
        )

    def prepare_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> SchedulerJobDispatchResult:
        """派发第一阶段：queued 任务 CAS 迁移到 ALLOCATING 并写入派发绑定。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        try:
            with self.__data.transaction() as transaction:
                repository = transaction.repository("TrainingJob")
                current = _strict_job_page(
                    repository.list(self._query(binding)),
                    request=binding,
                )
                if current is None:
                    raise TrainingJobDispatchConflict(
                        "训练作业不存在或不属于当前项目"
                    )
                if (
                    current.state == JobState.ALLOCATING
                    and current.version == binding.expected_job_version + 1
                ):
                    if not _binding_matches(current, binding):
                        raise TrainingJobDispatchConflict(
                            "训练作业 prepare replay 派发绑定冲突"
                        )
                    return SchedulerJobDispatchResult(
                        _projection(current, binding),
                        "prepared",
                        True,
                    )
                if (
                    current.state != JobState.QUEUED
                    or current.version != binding.expected_job_version
                ):
                    raise TrainingJobDispatchConflict(
                        "训练作业 prepare 前置状态或版本已变化"
                    )
                try:
                    update_response = repository.update(
                        RecordKey(binding.job_id),
                        UpdateRecord({
                            "state": JobState.ALLOCATING,
                            "runner_kind": binding.runner_kind,
                            "runner_exec_handle": binding.exec_handle_id,
                            "assigned_node_uuids_json": [binding.node_uuid],
                            "assigned_gpu_alloc_ids_json": list(
                                binding.allocation_ids
                            ),
                            "state_changed_at": binding.transitioned_at,
                        }),
                        expected_version=current.version,
                        select=tuple(sorted(_JOB_RECORD_FIELDS)),
                    )
                except PluginConflictError:
                    raise TrainingJobDispatchConflict(
                        "训练作业 prepare CAS 更新冲突"
                    ) from None
                except Exception:
                    raise TrainingJobDataAccessFailure(
                        "训练作业 prepare 数据访问失败"
                    ) from None
                updated = _strict_job_record(
                    update_response,
                    request=binding,
                    expected_state=JobState.ALLOCATING,
                    expected_version=current.version + 1,
                    expected_binding=True,
                )
                _require_transition_timestamp(updated, binding)
                return SchedulerJobDispatchResult(
                    _projection(updated, binding),
                    "prepared",
                    False,
                )
        except (
            TrainingJobDispatchConflict,
            TrainingJobDataContractViolation,
            TrainingJobDataAccessFailure,
        ):
            raise
        except Exception:
            raise TrainingJobDataAccessFailure(
                "训练作业 prepare 数据访问失败"
            ) from None

    def ensure_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> _SchedulerJobEnsureDispatchOutcome:
        """崩溃感知的 ensure：按 prepared/committed 重放收敛或从 queued 首次迁移。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        try:
            with self.__data.transaction() as transaction:
                if binding.runner_kind == "venv":
                    from ..scheduler.repositories import SchedulerDataRepository, CANCEL_CLEANUP_PENDING_MARKER
                    from .cancellation_fence import pending_fence
                    scheduler = SchedulerDataRepository(self.__data)
                    scheduler._acquire_job_allocation_guard(transaction, binding.job_id)
                    entry = scheduler._terminal_queue_entry_by_job(
                        transaction.repository("QueueEntry"), binding.job_id,
                    )
                    if (entry is None or entry.state not in {"allocating", "dispatched"}
                            or entry.last_error == CANCEL_CLEANUP_PENDING_MARKER
                            or pending_fence(transaction, binding.job_id) is not None):
                        raise TrainingJobDispatchConflict("取消或队列变化后禁止继续派发")
                repository = transaction.repository("TrainingJob")
                current = _strict_job_page(
                    repository.list(self._query(binding)),
                    request=binding,
                )
                if current is None:
                    raise TrainingJobDispatchConflict(
                        "训练作业不存在或不属于当前项目"
                    )
                if (
                    current.state == JobState.ALLOCATING
                    and current.version == binding.expected_job_version + 1
                ):
                    # prepared 重放：任务已处于本次派发期望的 ALLOCATING 且版本
                    # 正确推进过一次。Scheduler 的 dispatch_id 覆盖队列条目版本，
                    # 而该版本会在 prepare 后继续推进，因此这里的 exec_handle 可能
                    # 与首次写入值不同；只要节点、runner 与分配集合一致，就应按
                    # 已 prepared 收敛，否则任务会在 ensure 阶段永久冲突。
                    if not _prepared_binding_matches(current, binding):
                        raise TrainingJobDispatchConflict(
                            "训练作业 ensure 前置状态、版本或派发绑定冲突"
                        )
                    return _SchedulerJobEnsureDispatchOutcome(
                        _projection(current, binding, prepared_replay=True),
                        "prepared_replay",
                    )
                if (
                    current.state == JobState.DISPATCHING
                    and current.version == binding.expected_job_version + 2
                ):
                    if not _binding_matches(current, binding):
                        raise TrainingJobDispatchConflict(
                            "训练作业 ensure 前置状态、版本或派发绑定冲突"
                        )
                    return _SchedulerJobEnsureDispatchOutcome(
                        _projection(current, binding),
                        "committed_replay",
                    )
                if (
                    current.state != JobState.QUEUED
                    or current.version != binding.expected_job_version
                ):
                    raise TrainingJobDispatchConflict(
                        "训练作业 ensure 前置状态、版本或派发绑定冲突"
                    )
                try:
                    update_response = repository.update(
                        RecordKey(binding.job_id),
                        UpdateRecord({
                            "state": JobState.ALLOCATING,
                            "runner_kind": binding.runner_kind,
                            "runner_exec_handle": binding.exec_handle_id,
                            "assigned_node_uuids_json": [binding.node_uuid],
                            "assigned_gpu_alloc_ids_json": list(
                                binding.allocation_ids
                            ),
                            "state_changed_at": binding.transitioned_at,
                        }),
                        expected_version=current.version,
                        select=tuple(sorted(_JOB_RECORD_FIELDS)),
                    )
                except PluginConflictError:
                    raise TrainingJobDispatchConflict(
                        "训练作业 ensure CAS 更新冲突"
                    ) from None
                except Exception:
                    raise TrainingJobDataAccessFailure(
                        "训练作业 ensure 数据访问失败"
                    ) from None
                updated = _strict_job_record(
                    update_response,
                    request=binding,
                    expected_state=JobState.ALLOCATING,
                    expected_version=binding.expected_job_version + 1,
                    expected_binding=True,
                )
                _require_transition_timestamp(updated, binding)
                if binding.runner_kind == "venv":
                    from .cancellation_fence import record_preissue_prepare
                    record_preissue_prepare(transaction, binding=binding, job_version=updated.version)

                return _SchedulerJobEnsureDispatchOutcome(
                    _projection(updated, binding),
                    "prepared_created",
                )
        except (
            TrainingJobDispatchConflict,
            TrainingJobDataContractViolation,
            TrainingJobDataAccessFailure,
        ):
            raise
        except Exception:
            raise TrainingJobDataAccessFailure(
                "训练作业 ensure 数据访问失败"
            ) from None

    def commit_dispatch(
        self,
        request: SchedulerDispatchBinding,
    ) -> SchedulerJobDispatchResult:
        """派发第二阶段：ALLOCATING CAS 迁移到 DISPATCHING，同步 Attempt 并写 outbox。"""
        binding = rebuild_scheduler_dispatch_binding(request)
        try:
            with self.__data.transaction() as transaction:
                from .dispatch_ledger import active, before_commit, set_phase
                from ..scheduler.repositories import SchedulerDataRepository
                ledger = active(transaction, binding.exec_handle_id)
                scheduler = SchedulerDataRepository(self.__data)
                if ledger is not None or binding.runner_kind == "venv":
                    scheduler._acquire_job_allocation_guard(transaction, binding.job_id)
                if ledger is not None:
                    try:
                        ledger = before_commit(transaction, binding)
                    except PluginConflictError:
                        raise TrainingJobDispatchConflict("派发账本绑定或版本证明冲突") from None
                    if ledger is None:
                        raise TrainingJobDispatchConflict("派发账本已失效")
                if binding.runner_kind == "venv":
                    from ..scheduler.repositories import CANCEL_CLEANUP_PENDING_MARKER
                    from .cancellation_fence import pending_fence
                    entry = scheduler._terminal_queue_entry_by_job(
                        transaction.repository("QueueEntry"), binding.job_id,
                    )
                    if (entry is None or entry.state not in {"allocating", "dispatched"}
                            or entry.last_error == CANCEL_CLEANUP_PENDING_MARKER
                            or pending_fence(transaction, binding.job_id) is not None):
                        raise TrainingJobDispatchConflict("取消或队列变化后禁止继续派发")
                job_repository = transaction.repository("TrainingJob")
                current = _strict_job_page(
                    job_repository.list(self._query(binding)),
                    request=binding,
                )
                if current is None:
                    raise TrainingJobDispatchConflict(
                        "训练作业不存在或不属于当前项目"
                    )
                if (
                    current.state == JobState.DISPATCHING
                    and current.version == binding.expected_job_version + 2
                ):
                    if not _binding_matches(current, binding):
                        raise TrainingJobDispatchConflict(
                            "训练作业 commit replay 派发绑定冲突"
                        )
                    committed_job = current
                    replayed = True
                else:
                    if (
                        current.state != JobState.ALLOCATING
                        or current.version != binding.expected_job_version + 1
                        or not _prepared_binding_matches(current, binding)
                    ):
                        raise TrainingJobDispatchConflict(
                            "训练作业 commit 前置状态、版本或派发绑定已变化"
                        )
                    try:
                        update_response = job_repository.update(
                            RecordKey(binding.job_id),
                            UpdateRecord({
                                "state": JobState.DISPATCHING,
                                # prepared 重放可能带来新的 dispatch_id 派生句柄。
                                # Core 记录与实际执行句柄必须一致：Runner 的
                                # register/log/artifact 三条链路都按
                                # runner_exec_handle 严格比对，只放宽 CAS 匹配
                                # 而不同步该列会让下游全部报冲突。
                                "runner_exec_handle": binding.exec_handle_id,
                                "state_changed_at": binding.transitioned_at,
                            }),
                            expected_version=current.version,
                            select=tuple(sorted(_JOB_RECORD_FIELDS)),
                        )
                    except PluginConflictError:
                        raise TrainingJobDispatchConflict(
                            "训练作业 commit CAS 更新冲突"
                        ) from None
                    except Exception:
                        raise TrainingJobDataAccessFailure(
                            "训练作业 commit 数据访问失败"
                        ) from None
                    committed_job = _strict_job_record(
                        update_response,
                        request=binding,
                        expected_state=JobState.DISPATCHING,
                        expected_version=current.version + 1,
                        expected_binding=True,
                    )
                    _require_transition_timestamp(committed_job, binding)
                    replayed = False
                attempt = _synchronize_dispatch_attempt(
                    transaction.repository("TrainingJobAttempt"),
                    request=binding,
                    job=committed_job,
                )
                _create_dispatch_outbox(
                    transaction.repository("JobOutboxEvent"),
                    request=binding,
                    job=committed_job,
                    attempt=attempt,
                )
                if ledger is not None:
                    set_phase(transaction,ledger[0],ledger[1],'committed')
                return SchedulerJobDispatchResult(
                    _projection(committed_job, binding),
                    "committed",
                    replayed,
                )
        except (
            TrainingJobDispatchConflict,
            TrainingJobDataContractViolation,
            TrainingJobDataAccessFailure,
        ):
            raise
        except Exception:
            raise TrainingJobDataAccessFailure(
                "训练作业 commit 数据访问失败"
            ) from None


__all__ = (
    "SchedulerDispatchBinding",
    "SchedulerJobDispatchResult",
    "TrainingJobDataAccessFailure",
    "TrainingJobDataContractViolation",
    "TrainingJobDispatchConflict",
    "TrainingJobDispatchProjection",
    "TrainingJobDispatchStateRepository",
)
