"""HPO 研究（Study）与试验（Trial）的声明式持久化与并发边界。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError


_STUDY_FIELDS = (
    "project_id", "experiment_id", "name", "strategy", "objective_metric", "direction",
    "max_trials", "max_concurrent_trials", "max_total_gpu_hours", "state", "approval_id",
    "search_space_json", "job_template_json", "asha_num_rungs", "asha_divisor",
    "asha_rung_interval", "created_by_user_id", "created_at", "updated_at",
    "controller_claim_id", "controller_claimed_at", "version", "idempotency_key",
)
_TRIAL_FIELDS = (
    "study_id", "project_id", "trial_no", "params_json", "state", "job_id",
    "objective_value", "rung", "pruned", "failure_type", "failure_code", "idempotency_key",
    "created_at", "updated_at", "version", "write_idempotency_key",
)
_SNAPSHOT_FIELDS = (
    "study_id", "project_id", "snapshot_json", "snapshot_no", "created_at",
    "idempotency_key",
)
_JOB_FIELDS = ("state", "estimated_gpu_hours")
_RUN_FIELDS = ("job_id",)
_METRIC_FIELDS = ("run_id", "name", "value_decimal", "step", "created_at")
_ADMISSION_FIELDS = ("project_id", "touched_at", "version", "idempotency_key")


def _key(prefix: str, *values: object) -> str:
    """以 SHA-256 摘要派生稳定的幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    """将 Host 返回的时间值解析为 datetime；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields, *, ordering=()):
    """读取满足过滤条件的第一条记录；无命中返回 None。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1, select=tuple(fields),
    ))
    return page.records[0] if page.records else None


def _all(repository, *, filters=(), ordering=(), fields=(), max_rows=10_000):
    """分页拉取全部匹配记录，行数超过 max_rows 上限时抛错。"""
    rows = []
    page_no = 1
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page_no,
            page_size=min(500, max_rows - len(rows)), select=tuple(fields),
        ))
        rows.extend(page.records)
        if len(rows) >= page.total:
            return tuple(rows)
        if len(rows) >= max_rows:
            raise ValueError(f"HPO 声明式读取超过上限 {max_rows}")
        page_no += 1


@dataclass(frozen=True, slots=True)
class HpoStudyRecord:
    """HPO 研究记录，含搜索空间、任务模板与控制器 claim 字段。"""

    id: str
    project_id: str
    experiment_id: str
    name: str
    strategy: str
    objective_metric: str
    direction: str
    max_trials: int
    max_concurrent_trials: int
    max_total_gpu_hours: Decimal
    state: str
    search_space_json: dict
    job_template_json: dict
    asha_num_rungs: int
    asha_divisor: int
    asha_rung_interval: int
    created_by_user_id: int
    created_at: datetime | None
    updated_at: datetime | None
    controller_claim_id: str
    controller_claimed_at: datetime | None
    version: int
    approval_id: str = ""

    @classmethod
    def from_dto(cls, value) -> "HpoStudyRecord":
        """从 Host 返回的 RecordDTO 构造研究记录，校验字段集与并发版本。"""
        fields = value.fields
        if set(fields) != set(_STUDY_FIELDS) or fields["version"] != value.version:
            raise ValueError("HpoStudy Host 返回字段无效")
        if not isinstance(fields["search_space_json"], dict) or not isinstance(
            fields["job_template_json"], dict,
        ):
            raise ValueError("HpoStudy JSON 字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), str(fields["experiment_id"]),
            str(fields["name"]), str(fields["strategy"]), str(fields["objective_metric"]),
            str(fields["direction"]), int(fields["max_trials"]),
            int(fields["max_concurrent_trials"]), Decimal(str(fields["max_total_gpu_hours"])),
            str(fields["state"]), dict(fields["search_space_json"]),
            dict(fields["job_template_json"]), int(fields["asha_num_rungs"]),
            int(fields["asha_divisor"]), int(fields["asha_rung_interval"]),
            int(fields["created_by_user_id"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), str(fields["controller_claim_id"] or ""),
            _time(fields["controller_claimed_at"]), value.version, str(fields["approval_id"] or ""),
        )


@dataclass(frozen=True, slots=True)
class HpoTrialRecord:
    """HPO 试验记录，含参数采样、目标值与早停剪枝字段。"""

    id: str
    study_id: str
    project_id: str
    trial_no: int
    params_json: dict
    state: str
    job_id: str | None
    objective_value: Decimal | None
    rung: int
    pruned: bool
    failure_type: str
    failure_code: str
    idempotency_key: str
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value) -> "HpoTrialRecord":
        """从 Host 返回的 RecordDTO 构造试验记录，校验字段集与类型。"""
        fields = value.fields
        if set(fields) != set(_TRIAL_FIELDS) or fields["version"] != value.version:
            raise ValueError("HpoTrial Host 返回字段无效")
        if not isinstance(fields["params_json"], dict) or type(fields["pruned"]) is not bool:
            raise ValueError("HpoTrial Host 返回类型无效")
        objective = fields["objective_value"]
        return cls(
            str(value.key.id), str(fields["study_id"]), str(fields["project_id"]),
            int(fields["trial_no"]), dict(fields["params_json"]), str(fields["state"]),
            str(fields["job_id"]) if fields["job_id"] else None,
            Decimal(str(objective)) if objective is not None else None,
            int(fields["rung"]), fields["pruned"], str(fields["failure_type"] or ""),
            str(fields["failure_code"] or ""),
            str(fields["idempotency_key"] or ""), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class HpoSnapshotRecord:
    """HPO 搜索器状态快照记录，供控制器断点续跑。"""

    id: str
    study_id: str
    project_id: str
    snapshot_json: dict
    snapshot_no: int
    created_at: datetime | None

    @classmethod
    def from_dto(cls, value) -> "HpoSnapshotRecord":
        """从 Host 返回的 RecordDTO 构造快照记录。"""
        fields = value.fields
        if set(fields) != set(_SNAPSHOT_FIELDS) or not isinstance(fields["snapshot_json"], dict):
            raise ValueError("HpoSearcherSnapshot Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["study_id"]), str(fields["project_id"]),
            dict(fields["snapshot_json"]), int(fields["snapshot_no"]),
            _time(fields["created_at"]),
        )


class HpoRepository:
    """HPO 仓储：Study/Trial 读写、控制器 claim、快照与预算核算。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存宿主数据网关引用，供后续仓储查询使用。"""
        self.__data = data

    @property
    def data(self):
        """返回底层插件数据端口。"""
        return self.__data

    def experiment_exists(self, project_id: str, experiment_id: str) -> bool:
        """判断指定实验是否存在于项目内。"""
        value = _one(
            self.__data.repository("Experiment"),
            (DataFilter("id", "eq", experiment_id), DataFilter("project_id", "eq", project_id)),
            ("project_id",),
        )
        return value is not None

    def project_approval_threshold(self, project_id: str) -> Decimal | None:
        """读取项目的 Agent 自动审批 GPU 小时阈值；未配置返回 None。"""
        value = _one(
            self.__data.repository("Project"), (DataFilter("id", "eq", project_id),),
            ("agent_auto_approve_threshold_gpu_hours",),
        )
        if value is None:
            return None
        threshold = value.fields["agent_auto_approve_threshold_gpu_hours"]
        return None if threshold is None else Decimal(str(threshold))

    def study(self, project_id: str, study_id: str) -> HpoStudyRecord | None:
        """在项目范围内读取单个 Study；越权或不存在返回 None。"""
        value = _one(
            self.__data.repository("HpoStudy"),
            (DataFilter("id", "eq", study_id), DataFilter("project_id", "eq", project_id)),
            _STUDY_FIELDS,
        )
        return None if value is None else HpoStudyRecord.from_dto(value)

    def study_by_id(self, study_id: str) -> HpoStudyRecord | None:
        """按主键读取单个 Study；不存在返回 None。"""
        value = self.__data.repository("HpoStudy").get(
            key=RecordKey(study_id), select=_STUDY_FIELDS,
        )
        return None if value is None else HpoStudyRecord.from_dto(value)

    def studies(self, project_id: str) -> tuple[HpoStudyRecord, ...]:
        """列出项目内全部 Study，按更新时间倒序。"""
        values = _all(
            self.__data.repository("HpoStudy"),
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            fields=_STUDY_FIELDS,
        )
        return tuple(HpoStudyRecord.from_dto(value) for value in values)

    def running_studies(self) -> tuple[HpoStudyRecord, ...]:
        """跨项目列出全部 running 状态 Study，供控制器轮询。"""
        values = _all(
            self.__data.repository("HpoStudy"),
            filters=(DataFilter("state", "eq", "running"),),
            ordering=(DataSort("updated_at"), DataSort("id")), fields=_STUDY_FIELDS,
        )
        return tuple(HpoStudyRecord.from_dto(value) for value in values)

    def create_study(self, values: dict) -> HpoStudyRecord:
        """创建 Study：先确保项目准入门禁存在，再在事务内执行数量与同名门禁。

        Args:
            values: 已组装好的 CreateRecord 字段。

        Returns:
            新建的 Study 记录。

        Raises:
            ValueError: Study 数达到上限或同名 Study 已存在。
            PluginConflictError: 门禁缺失或并发创建持续冲突。
        """
        project_id = str(values["project_id"])
        gates = self.__data.repository("HpoProjectAdmissionGate")
        gate = _one(gates, (DataFilter("project_id", "eq", project_id),), _ADMISSION_FIELDS)
        if gate is None:
            try:
                gates.create(
                    CreateRecord({
                        "project_id": project_id, "touched_at": datetime.now(timezone.utc),
                    }),
                    idempotency_key=_key("hpo-project-gate", project_id),
                    select=_ADMISSION_FIELDS,
                )
            except PluginConflictError:
                pass
        for attempt in range(4):
            try:
                with self.__data.transaction() as transaction:
                    gates = transaction.repository("HpoProjectAdmissionGate")
                    gate = _one(
                        gates, (DataFilter("project_id", "eq", project_id),),
                        _ADMISSION_FIELDS,
                    )
                    if gate is None:
                        raise PluginConflictError("HPO 项目准入门禁不存在")
                    gates.update(
                        RecordKey(gate.key.id),
                        UpdateRecord({"touched_at": datetime.now(timezone.utc)}),
                        expected_version=gate.version, select=_ADMISSION_FIELDS,
                    )
                    studies = transaction.repository("HpoStudy")
                    if studies.count(DataQuery(filters=(
                        DataFilter("project_id", "eq", project_id),
                    ))) >= 50:
                        raise ValueError("Study 数已达到上限 50")
                    duplicate = _one(studies, (
                        DataFilter("project_id", "eq", project_id),
                        DataFilter("name", "eq", values["name"]),
                    ), _STUDY_FIELDS)
                    if duplicate is not None:
                        raise ValueError(f"同名 Study 已存在: {values['name']}")
                    created = studies.create(
                        CreateRecord(values),
                        idempotency_key=_key("hpo-study", project_id, values["name"]),
                        select=_STUDY_FIELDS,
                    )
                    return HpoStudyRecord.from_dto(created)
            except PluginConflictError:
                if attempt == 3:
                    raise
        raise PluginConflictError("HPO Study 并发创建失败")

    def update_study_state(
        self, study: HpoStudyRecord, *, state: str, approval_id: str = "",
        job_template: dict[str, object] | None = None,
        claim_id: str | None = None, claimed_at: datetime | None = None,
    ) -> HpoStudyRecord:
        """以 CAS 更新 Study 状态、审批、任务模板与控制器 claim 字段。"""
        changes: dict[str, object] = {"state": state, "approval_id": approval_id}
        if job_template is not None:
            changes["job_template_json"] = job_template
        if claim_id is not None:
            changes["controller_claim_id"] = claim_id
            changes["controller_claimed_at"] = claimed_at
        updated = self.__data.repository("HpoStudy").update(
            RecordKey(study.id), UpdateRecord(changes), expected_version=study.version,
            select=_STUDY_FIELDS,
        )
        return HpoStudyRecord.from_dto(updated)

    def claim_study(
        self, study_id: str, *, claim_id: str, now: datetime, stale_before: datetime,
    ) -> HpoStudyRecord | None:
        """控制器抢占 Study：仅 running 且 claim 过期的可抢占，CAS 重试至多 4 次。"""
        for _attempt in range(4):
            study = self.study_by_id(study_id)
            if study is None or study.state != "running":
                return None
            if (
                study.controller_claim_id
                and study.controller_claimed_at is not None
                and study.controller_claimed_at > stale_before
            ):
                return None
            try:
                return self.update_study_state(
                    study, state="running", claim_id=claim_id, claimed_at=now,
                )
            except PluginConflictError:
                continue
        raise PluginConflictError("HPO Study 控制器 claim 并发冲突")

    def trials(self, study_id: str, *, states: tuple[str, ...] = ()) -> tuple[HpoTrialRecord, ...]:
        """列出 Study 的全部试验，可按状态过滤，按 trial_no 排序。"""
        filters = [DataFilter("study_id", "eq", study_id)]
        if states:
            filters.append(DataFilter("state", "in", states))
        values = _all(
            self.__data.repository("HpoTrial"), filters=tuple(filters),
            ordering=(DataSort("trial_no"), DataSort("id")), fields=_TRIAL_FIELDS,
        )
        return tuple(HpoTrialRecord.from_dto(value) for value in values)

    def trial(self, trial_id: str) -> HpoTrialRecord | None:
        """按主键读取单个试验；不存在返回 None。"""
        value = self.__data.repository("HpoTrial").get(
            key=RecordKey(trial_id), select=_TRIAL_FIELDS,
        )
        return None if value is None else HpoTrialRecord.from_dto(value)

    def create_trial(
        self, study: HpoStudyRecord, params: dict, trial_no: int,
    ) -> tuple[HpoTrialRecord, bool]:
        """幂等创建试验：同 Study 同 trial_no 命中已有记录时返回 (已有, False)。

        Returns:
            (试验记录, 是否本次新建) 元组。
        """
        business_key = f"hpo-trial-{study.id}-{trial_no}"
        trials = self.__data.repository("HpoTrial")
        existing = _one(trials, (
            DataFilter("study_id", "eq", study.id),
            DataFilter("idempotency_key", "eq", business_key),
        ), _TRIAL_FIELDS)
        if existing is not None:
            return HpoTrialRecord.from_dto(existing), False
        value = trials.create(
            CreateRecord({
                "study_id": study.id, "project_id": study.project_id,
                "trial_no": trial_no, "params_json": dict(params), "state": "pending",
                "job_id": None, "objective_value": None, "rung": 0, "pruned": False,
                "failure_type": "", "failure_code": "", "idempotency_key": business_key,
            }),
            idempotency_key=_key("hpo-trial-write", study.id, trial_no),
            select=_TRIAL_FIELDS,
        )
        return HpoTrialRecord.from_dto(value), True

    def update_trial(self, trial: HpoTrialRecord, **changes: object) -> HpoTrialRecord:
        """以 CAS 更新试验字段；版本不匹配时抛冲突。"""
        value = self.__data.repository("HpoTrial").update(
            RecordKey(trial.id), UpdateRecord(changes), expected_version=trial.version,
            select=_TRIAL_FIELDS,
        )
        return HpoTrialRecord.from_dto(value)

    def delete_trial(self, trial: HpoTrialRecord) -> None:
        """以 CAS 删除试验记录。"""
        self.__data.repository("HpoTrial").delete(
            RecordKey(trial.id), expected_version=trial.version,
        )

    def submit_and_link_trial(self, trial: HpoTrialRecord, prepared):
        """在同一事务内提交任务并把 trial 置为 submitted，保证原子关联。"""
        from ..repositories.submission import SubmissionUnitOfWork

        with self.__data.transaction() as transaction:
            trials = transaction.repository("HpoTrial")
            value = trials.get(key=RecordKey(trial.id), select=_TRIAL_FIELDS)
            if value is None:
                raise PluginConflictError("HPO Trial 已不存在")
            current = HpoTrialRecord.from_dto(value)
            if current.study_id != trial.study_id or current.state != "pending":
                raise PluginConflictError("HPO Trial 已不再等待提交")
            submitted = SubmissionUnitOfWork(self.__data).submit_in(transaction, prepared.write)
            updated = trials.update(
                RecordKey(current.id),
                UpdateRecord({"job_id": submitted.id, "state": "submitted"}),
                expected_version=current.version, select=_TRIAL_FIELDS,
            )
            return HpoTrialRecord.from_dto(updated), submitted

    def latest_snapshot(self, study_id: str) -> HpoSnapshotRecord | None:
        """读取 Study 的最新搜索器快照；无快照返回 None。"""
        value = _one(
            self.__data.repository("HpoSearcherSnapshot"),
            (DataFilter("study_id", "eq", study_id),), _SNAPSHOT_FIELDS,
            ordering=(DataSort("snapshot_no", "desc"), DataSort("id", "desc")),
        )
        return None if value is None else HpoSnapshotRecord.from_dto(value)

    def finish_tick(
        self, *, study_id: str, claim_id: str, tick_id: str, result: dict,
        snapshot: dict | None, state: str | None = None,
    ) -> HpoStudyRecord | None:
        """结束一次控制器 tick：校验 claim、落快照与 tick 记录，并释放 claim。"""
        with self.__data.transaction() as transaction:
            studies = transaction.repository("HpoStudy")
            value = studies.get(key=RecordKey(study_id), select=_STUDY_FIELDS)
            if value is None:
                return None
            study = HpoStudyRecord.from_dto(value)
            if study.controller_claim_id != claim_id:
                raise PluginConflictError("HPO Study 控制器 claim 已失效")
            if snapshot is not None:
                snapshots = transaction.repository("HpoSearcherSnapshot")
                latest = _one(
                    snapshots, (DataFilter("study_id", "eq", study.id),), _SNAPSHOT_FIELDS,
                    ordering=(DataSort("snapshot_no", "desc"), DataSort("id", "desc")),
                )
                snapshot_no = (
                    HpoSnapshotRecord.from_dto(latest).snapshot_no + 1 if latest else 1
                )
                snapshots.create(
                    CreateRecord({
                        "study_id": study.id, "project_id": study.project_id,
                        "snapshot_json": dict(snapshot), "snapshot_no": snapshot_no,
                    }),
                    idempotency_key=_key("hpo-snapshot", study.id, tick_id),
                    select=_SNAPSHOT_FIELDS,
                )
            transaction.repository("HpoControllerTick").create(
                CreateRecord({
                    "study_id": study.id, "project_id": study.project_id,
                    "tick_id": tick_id, "idempotency_key": f"hpo-tick-{study.id}-{tick_id}",
                    "result_json": dict(result),
                }),
                idempotency_key=_key("hpo-tick-write", study.id, tick_id),
                select=("tick_id",),
            )
            updated = studies.update(
                RecordKey(study.id), UpdateRecord({
                    "state": state or study.state,
                    "controller_claim_id": "", "controller_claimed_at": None,
                }), expected_version=study.version, select=_STUDY_FIELDS,
            )
            return HpoStudyRecord.from_dto(updated)

    def job_failure_type(self, job_id: str) -> str:
        """读取任务失败类型；任务不存在返回空串。"""
        value = self.__data.repository("TrainingJob").get(
            key=RecordKey(job_id), select=("failure_type",),
        )
        return "" if value is None else str(value.fields["failure_type"] or "")

    def job_state(self, job_id: str) -> str | None:
        """读取任务状态；任务不存在返回 None。"""
        value = self.__data.repository("TrainingJob").get(
            key=RecordKey(job_id), select=_JOB_FIELDS,
        )
        return None if value is None else str(value.fields["state"])

    def budget_exceeded(self, study: HpoStudyRecord) -> bool:
        """判断 Study 是否超出总 GPU 小时预算（累计各试验任务的估算时长）。"""
        if study.max_total_gpu_hours <= 0:
            return False
        total = Decimal("0")
        for trial in self.trials(study.id):
            if not trial.job_id or trial.state == "cancelled":
                continue
            value = self.__data.repository("TrainingJob").get(
                key=RecordKey(trial.job_id), select=_JOB_FIELDS,
            )
            if value is not None:
                total += Decimal(str(value.fields["estimated_gpu_hours"] or 0))
        return total >= study.max_total_gpu_hours

    def latest_observation(
        self, study: HpoStudyRecord, trial: HpoTrialRecord,
    ) -> tuple[Decimal, int] | None:
        """读取试验任务目标指标的最新观测值（按 step 与时间倒序取首条）。"""
        if not trial.job_id:
            return None
        runs = _all(
            self.__data.repository("TrackingRun"),
            filters=(DataFilter("job_id", "eq", trial.job_id),), fields=_RUN_FIELDS,
        )
        run_ids = tuple(str(value.key.id) for value in runs)
        if not run_ids:
            return None
        value = _one(
            self.__data.repository("TrackingMetricSample"),
            (
                DataFilter("run_id", "in", run_ids),
                DataFilter("name", "in", (study.objective_metric,)),
                DataFilter("value_decimal", "is_null", False),
            ), _METRIC_FIELDS,
            ordering=(DataSort("step", "desc"), DataSort("created_at", "desc")),
        )
        if value is None or value.fields["value_decimal"] is None:
            return None
        return Decimal(str(value.fields["value_decimal"])), int(value.fields["step"] or 0)


__all__ = (
    "HpoRepository", "HpoSnapshotRecord", "HpoStudyRecord", "HpoTrialRecord",
)
