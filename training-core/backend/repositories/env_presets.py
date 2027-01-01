"""声明环境预设及其不可变版本的持久化仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, NamedQueryRequest,
    PageDTO, RecordDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import Conflict, NotFound
from ..env_preset_status import (
    ENV_PRESET_RUNTIME_STATUSES,
    resolve_env_preset_status,
)
from .wheelhouses import WheelhouseRepository


_PRESET_FIELDS = (
    "project_id", "name", "archived", "created_at", "version", "idempotency_key",
)
_VERSION_FIELDS = (
    "preset_id", "project_id", "version", "kind", "spec_json", "created_by_id",
    "created_at", "row_version", "idempotency_key",
)
_LATEST_VERSION_NUMBER_QUERY = "envpreset_latest_version_number_by_preset"
_VERSION_COUNT_QUERY = "envpreset_version_count_by_preset"
_JOB_COUNT_QUERY = "envpreset_job_count_by_version"
_LATEST_VERSION_BATCH_SIZE = 200
_VERSION_SCAN_PAGE_SIZE = 200
_VERSION_SCAN_MAX_TOTAL = 5000
_JOB_COUNT_BATCH_SIZE = 400


def _batches(values: tuple[str, ...], *, size: int = _LATEST_VERSION_BATCH_SIZE):
    """按固定大小切分元组，用于分批查询避免单次请求超限。"""
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _datetime(value: object) -> datetime | None:
    """将 Host 返回的时间值解析为 datetime；空值返回 None，ISO 字符串按 UTC 处理。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


@dataclass(frozen=True, slots=True)
class EnvPresetRecord:
    """环境预设记录，含 Host 分配的并发版本号与幂等创建标记。"""

    id: str
    project_id: str
    name: str
    archived: bool
    created_at: datetime | None
    version: int
    idempotency_key: str
    created: bool = False

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "EnvPresetRecord":
        """从 Host 返回的 RecordDTO 构造记录，并校验 Host 并发版本号有效。"""
        fields = value.fields
        if type(value.version) is not int or int(fields["version"]) != value.version:
            raise ValueError("EnvPreset Host 并发版本无效")
        return cls(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            name=str(fields["name"]), archived=bool(fields["archived"]),
            created_at=_datetime(fields.get("created_at")), version=value.version,
            idempotency_key=str(fields.get("idempotency_key") or ""), created=value.created,
        )


@dataclass(frozen=True, slots=True)
class EnvPresetVersionRecord:
    """环境预设的不可变版本记录，含 spec 快照与行级并发版本号。"""

    id: str
    preset_id: str
    project_id: str
    version: int
    kind: str
    spec_json: Mapping[str, object]
    created_by_id: int
    created_at: datetime | None
    row_version: int
    idempotency_key: str
    created: bool = False

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "EnvPresetVersionRecord":
        """从 Host 返回的 RecordDTO 构造版本记录，校验 spec 快照与并发版本号。"""
        fields = value.fields
        spec = fields.get("spec_json")
        if not isinstance(spec, Mapping):
            raise ValueError("EnvPresetVersion spec_json 无效")
        if type(value.version) is not int or int(fields["row_version"]) != value.version:
            raise ValueError("EnvPresetVersion Host 并发版本无效")
        return cls(
            id=str(value.key.id), preset_id=str(fields["preset_id"]),
            project_id=str(fields["project_id"]), version=int(fields["version"]),
            kind=str(fields["kind"]), spec_json=dict(spec),
            created_by_id=int(fields["created_by_id"]),
            created_at=_datetime(fields.get("created_at")), row_version=value.version,
            idempotency_key=str(fields.get("idempotency_key") or ""), created=value.created,
        )


@dataclass(frozen=True, slots=True)
class EnvPresetPage:
    """环境预设分页结果，可附带最新版本、版本数、任务引用数与展示状态。"""

    records: tuple[EnvPresetRecord, ...]
    total: int
    page: int
    page_size: int
    project_name: str = ""
    latest_versions: Mapping[str, EnvPresetVersionRecord] | None = None
    version_counts: Mapping[str, int] | None = None
    job_counts: Mapping[str, int] | None = None
    statuses: Mapping[str, str] | None = None
    other_version_status_counts: Mapping[str, Mapping[str, int]] | None = None


@dataclass(frozen=True, slots=True)
class EnvPresetVersionPage:
    """环境预设版本的分页结果。"""

    records: tuple[EnvPresetVersionRecord, ...]
    total: int
    page: int
    page_size: int


class EnvPresetRepository:
    """环境预设仓储：经插件数据端口读写预设与版本，写入走事务与幂等键。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存数据客户端。"""
        self.__data = data

    def get_preset(self, preset_id: str, *, repository=None) -> EnvPresetRecord | None:
        """按主键读取单个环境预设；不存在时返回 None。"""
        target = repository or self.__data.repository("EnvPreset")
        value = target.get(key=RecordKey(preset_id), select=_PRESET_FIELDS)
        return None if value is None else EnvPresetRecord.from_dto(value)

    def get_version(self, version_id: str, *, repository=None) -> EnvPresetVersionRecord | None:
        """按主键读取单个环境预设版本；不存在时返回 None。"""
        target = repository or self.__data.repository("EnvPresetVersion")
        value = target.get(key=RecordKey(version_id), select=_VERSION_FIELDS)
        return None if value is None else EnvPresetVersionRecord.from_dto(value)

    def list_presets(
        self,
        project_id: str,
        *,
        page: int,
        page_size: int,
        search: str = "",
        framework: str = "",
        archived: bool | None = None,
        status: str = "",
    ) -> EnvPresetPage:
        """分页查询项目内环境预设，支持搜索、框架与运行时状态筛选。

        Args:
            project_id: 项目 ID。
            page: 页码。
            page_size: 每页大小。
            search: 名称模糊搜索词。
            framework: 框架筛选词，按最新版本 spec 匹配。
            archived: 归档状态过滤；None 表示不过滤。
            status: 运行时状态筛选，走扫描分支。

        Returns:
            过滤并分页后的环境预设页。
        """
        filters = [DataFilter("project_id", "eq", project_id)]
        if search:
            filters.append(DataFilter("name", "contains", search))
        framework_preset_ids: set[str] | None = None
        if framework:
            framework_preset_ids = self.preset_ids_for_framework(project_id, framework)
            if not framework_preset_ids:
                return EnvPresetPage((), 0, 1, page_size)
        if status:
            if status not in ENV_PRESET_RUNTIME_STATUSES or archived is True:
                return EnvPresetPage((), 0, 1, page_size)
            return self._list_presets_by_runtime_status(
                filters,
                status=status,
                page=page,
                page_size=page_size,
                allowed_preset_ids=framework_preset_ids,
            )
        if framework_preset_ids is not None:
            filters.append(DataFilter("id", "in", tuple(sorted(framework_preset_ids))))
        if archived is not None:
            filters.append(DataFilter("archived", "eq", archived))
        result = self.__data.repository("EnvPreset").list(DataQuery(
            filters=tuple(filters),
            ordering=(DataSort("name"), DataSort("id")), page=page, page_size=page_size,
            select=_PRESET_FIELDS,
        ))
        return EnvPresetPage(
            tuple(EnvPresetRecord.from_dto(item) for item in result.records),
            result.total, result.page, result.page_size,
        )

    def _list_presets_by_runtime_status(
        self,
        filters: list[DataFilter],
        *,
        status: str,
        page: int,
        page_size: int,
        allowed_preset_ids: set[str] | None = None,
    ) -> EnvPresetPage:
        """按最新版本运行时状态扫描筛选并分页，避免大批量 id 过滤超限。

        Args:
            filters: 已包含项目与搜索条件的过滤列表。
            status: 目标运行时状态。
            page: 页码。
            page_size: 每页大小。
            allowed_preset_ids: 框架筛选命中的预设 ID 集合；为 None 表示不限。

        Returns:
            过滤并分页后的环境预设页。
        """
        runtime_filters = [*filters, DataFilter("archived", "eq", False)]
        presets = self.__data.repository("EnvPreset")
        records: list[EnvPresetRecord] = []
        scan_page = 1
        scanned = 0
        while True:
            result = presets.list(DataQuery(
                filters=tuple(runtime_filters),
                ordering=(DataSort("name"), DataSort("id")),
                page=scan_page,
                page_size=_VERSION_SCAN_PAGE_SIZE,
                select=_PRESET_FIELDS,
            ))
            scanned += len(result.records)
            if scanned > _VERSION_SCAN_MAX_TOTAL:
                raise ValueError("环境预设状态筛选数据超过安全上限")
            records.extend(EnvPresetRecord.from_dto(item) for item in result.records)
            if len(result.records) < _VERSION_SCAN_PAGE_SIZE:
                break
            scan_page += 1
        if allowed_preset_ids is not None:
            records = [record for record in records if record.id in allowed_preset_ids]
        latest_versions = self.latest_versions_for_presets(
            [record.id for record in records],
        )
        statuses = self.preset_statuses(records, latest_versions)
        matched = [record for record in records if statuses.get(record.id) == status]
        start = (page - 1) * page_size
        return EnvPresetPage(
            tuple(matched[start:start + page_size]),
            len(matched), page, page_size,
        )

    def preset_ids_for_framework(self, project_id: str, framework: str) -> set[str]:
        """按框架筛选环境预设 ID 集合。

        EnvPreset 本身不存可变的 framework 列。这里经插件数据端口扫描项目
        范围内的版本快照，再交给 EnvPreset 查询处理名称/状态过滤与分页。
        """
        target_framework = str(framework or "").strip().casefold()
        if not target_framework:
            return set()
        versions = self.__data.repository("EnvPresetVersion")
        latest_by_preset: dict[str, tuple[int, str]] = {}
        page = 1
        scanned = 0
        while True:
            result = versions.list(DataQuery(
                filters=(DataFilter("project_id", "eq", project_id),),
                ordering=(DataSort("id"),),
                page=page,
                page_size=_VERSION_SCAN_PAGE_SIZE,
                select=("preset_id", "version", "spec_json"),
            ))
            scanned += len(result.records)
            if scanned > _VERSION_SCAN_MAX_TOTAL:
                raise ValueError("环境预设框架筛选数据超过安全上限")
            for value in result.records:
                spec = value.fields.get("spec_json")
                candidate = spec.get("framework") if isinstance(spec, dict) else None
                preset_id = str(value.fields.get("preset_id") or "")
                version = value.fields.get("version")
                if not preset_id or type(version) is not int or version < 1:
                    raise ValueError("环境预设框架筛选数据无效")
                if not isinstance(candidate, str):
                    candidate = ""
                current = latest_by_preset.get(preset_id)
                if current is None or version > current[0]:
                    latest_by_preset[preset_id] = (version, candidate.strip())
            if len(result.records) < _VERSION_SCAN_PAGE_SIZE:
                break
            page += 1
        return {
            preset_id for preset_id, (_version, candidate) in latest_by_preset.items()
            if candidate.casefold() == target_framework
        }

    def preset_statuses(
        self,
        records: Sequence[EnvPresetRecord],
        latest_versions: Mapping[str, EnvPresetVersionRecord],
    ) -> dict[str, str]:
        """计算预设列表行的展示状态，聚合最新版本的 wheel 缓存构建状态。

        Args:
            records: 当前页的预设记录。
            latest_versions: 预设 ID 到最新版本记录的映射。

        Returns:
            预设 ID 到状态值（ENV_PRESET_STATUSES）的映射。
        """
        version_ids = [
            latest_versions[str(record.id)].id
            for record in records
            if str(record.id) in latest_versions
        ]
        statuses_by_version: Mapping[str, str] = (
            WheelhouseRepository(self.__data).latest_status_by_version(version_ids)
            if version_ids else {}
        )
        resolved: dict[str, str] = {}
        for record in records:
            latest = latest_versions.get(str(record.id))
            resolved[str(record.id)] = resolve_env_preset_status(
                archived=bool(record.archived),
                kind=latest.kind if latest is not None else None,
                spec_json=latest.spec_json if latest is not None else None,
                wheelhouse_status=(
                    statuses_by_version.get(latest.id)
                    if latest is not None else None
                ),
            )
        return resolved

    def other_version_status_counts(
        self, latest_versions: Mapping[str, EnvPresetVersionRecord],
        version_index: Mapping[str, tuple[str, int, str]],
    ) -> dict[str, dict[str, int]]:
        """Count older known runtime states from narrow version/build projections."""
        older = {
            version_id: (preset_id, kind)
            for version_id, (preset_id, version, kind) in version_index.items()
            if preset_id in latest_versions and version < latest_versions[preset_id].version
        }
        builds = WheelhouseRepository(self.__data).latest_status_by_version(
            [version_id for version_id, (_, kind) in older.items() if kind == "venv"],
        )
        counts: dict[str, dict[str, int]] = {}
        for version_id, (preset_id, kind) in older.items():
            raw = builds.get(version_id)
            if kind == "docker" or raw == "ready":
                status = "available"
            elif raw in {"pending", "building"}:
                status = "building"
            elif raw == "failed":
                status = "failed"
            else:
                continue
            bucket = counts.setdefault(preset_id, {})
            bucket[status] = bucket.get(status, 0) + 1
        return counts

    def latest_versions_for_presets(
        self, preset_ids: Sequence[str],
    ) -> dict[str, EnvPresetVersionRecord]:
        """批量解析各预设的最新版本记录，返回预设 ID 到版本记录的映射。"""
        ids = tuple(dict.fromkeys(str(item) for item in preset_ids if str(item)))
        if not ids:
            return {}
        target = self.__data.repository("EnvPresetVersion")
        latest: dict[str, EnvPresetVersionRecord] = {}
        for batch in _batches(ids):
            grouped = target.query_named(NamedQueryRequest(
                name=_LATEST_VERSION_NUMBER_QUERY,
                filters=DataPredicate.all_of(DataFilter("preset_id", "in", batch)),
            ))
            if not isinstance(grouped, PageDTO):
                raise ValueError("环境预设最新版本聚合 Host 返回无效")
            versions_by_preset: dict[str, int] = {}
            for value in grouped.records:
                preset_id = str(value.fields.get("preset_id") or "")
                version = value.fields.get("value")
                if preset_id not in batch or type(version) is not int or version < 1:
                    raise ValueError("环境预设最新版本聚合数据无效")
                versions_by_preset[preset_id] = version
            if not versions_by_preset:
                continue
            pairs = tuple(
                DataPredicate.all_of(
                    DataFilter("preset_id", "eq", preset_id),
                    DataFilter("version", "eq", version),
                )
                for preset_id, version in versions_by_preset.items()
            )
            result = target.list(DataQuery(
                predicate=DataPredicate.any_of(*pairs),
                ordering=(DataSort("id"),),
                page=1,
                page_size=len(pairs),
                select=_VERSION_FIELDS,
            ))
            if result.total != len(result.records) or result.total != len(pairs):
                raise ValueError("环境预设最新版本读取结果不完整")
            for value in result.records:
                record = EnvPresetVersionRecord.from_dto(value)
                expected_version = versions_by_preset.get(record.preset_id)
                if expected_version is None or record.version != expected_version:
                    raise ValueError("环境预设最新版本读取结果无效")
                latest[record.preset_id] = record
        return latest

    def preset_version_index(self, preset_ids: Sequence[str]) -> dict[str, tuple[str, int, str]]:
        """Read version identifiers and kind once for list reference/status projections."""
        ids = tuple(dict.fromkeys(str(item) for item in preset_ids if str(item)))
        if not ids:
            return {}
        versions_repo = self.__data.repository("EnvPresetVersion")
        version_index: dict[str, tuple[str, int, str]] = {}
        for batch in _batches(ids):
            page = 1
            while True:
                result = versions_repo.list(DataQuery(
                    filters=(DataFilter("preset_id", "in", batch),),
                    ordering=(DataSort("id"),),
                    page=page,
                    page_size=_VERSION_SCAN_PAGE_SIZE,
                    select=("id", "preset_id", "version", "kind"),
                ))
                for value in result.records:
                    preset_id = str(value.fields.get("preset_id") or "")
                    if preset_id not in batch:
                        raise ValueError("环境预设版本聚合数据无效")
                    version_index[str(value.key.id)] = (preset_id, int(value.fields["version"]), str(value.fields["kind"]))
                if page * _VERSION_SCAN_PAGE_SIZE >= result.total:
                    break
                if page * _VERSION_SCAN_PAGE_SIZE >= _VERSION_SCAN_MAX_TOTAL:
                    raise ValueError("环境预设版本数超出引用计数扫描上限")
                page += 1
        return version_index

    def job_counts_by_preset(self, preset_ids: Sequence[str], *, version_index=None) -> dict[str, int]:
        """Count references by preset using the shared version index."""
        if version_index is None:
            version_index = self.preset_version_index(preset_ids)
        version_to_preset = {version_id: row[0] for version_id, row in version_index.items()}
        if not version_to_preset:
            return {}
        counts: dict[str, int] = {}
        target = self.__data.repository("TrainingJob")
        version_ids = tuple(version_to_preset)
        for start in range(0, len(version_ids), _JOB_COUNT_BATCH_SIZE):
            chunk = version_ids[start:start + _JOB_COUNT_BATCH_SIZE]
            grouped = target.query_named(NamedQueryRequest(
                name=_JOB_COUNT_QUERY,
                filters=DataPredicate.all_of(DataFilter("env_preset_version_id", "in", chunk)),
            ))
            if not isinstance(grouped, PageDTO):
                raise ValueError("环境预设任务引用聚合 Host 返回无效")
            for value in grouped.records:
                version_id = str(value.fields.get("env_preset_version_id") or "")
                count_value = value.fields.get("value")
                if version_id not in version_to_preset:
                    raise ValueError("环境预设任务引用聚合数据无效")
                if type(count_value) is not int or count_value < 0:
                    raise ValueError("环境预设任务引用聚合数据无效")
                preset_id = version_to_preset[version_id]
                counts[preset_id] = counts.get(preset_id, 0) + count_value
        return counts

    def version_counts_by_preset(self, preset_ids: Sequence[str]) -> dict[str, int]:
        """按预设聚合不可变版本数量，供列表页展示真实版本数。"""
        ids = tuple(dict.fromkeys(str(item) for item in preset_ids if str(item)))
        if not ids:
            return {}
        counts: dict[str, int] = {}
        target = self.__data.repository("EnvPresetVersion")
        for batch in _batches(ids):
            grouped = target.query_named(NamedQueryRequest(
                name=_VERSION_COUNT_QUERY,
                filters=DataPredicate.all_of(DataFilter("preset_id", "in", batch)),
            ))
            if not isinstance(grouped, PageDTO):
                raise ValueError("环境预设版本数量聚合 Host 返回无效")
            for value in grouped.records:
                preset_id = str(value.fields.get("preset_id") or "")
                count_value = value.fields.get("value")
                if preset_id not in batch or type(count_value) is not int or count_value < 0:
                    raise ValueError("环境预设版本数量聚合数据无效")
                counts[preset_id] = count_value
        return counts

    def list_versions(self, preset_id: str, *, page: int, page_size: int) -> EnvPresetVersionPage:
        """分页列出指定预设的不可变版本。"""
        result = self.__data.repository("EnvPresetVersion").list(DataQuery(
            filters=(DataFilter("preset_id", "eq", preset_id),),
            # 版本详情按最新发布版本优先，避免首屏落到旧版本；版本号是单调递增的业务事实。
            ordering=(DataSort("version", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size,
            select=_VERSION_FIELDS,
        ))
        return EnvPresetVersionPage(
            tuple(EnvPresetVersionRecord.from_dto(item) for item in result.records),
            result.total, result.page, result.page_size,
        )

    @staticmethod
    def _create_outbox(repository, record: EnvPresetVersionRecord, event_key: str) -> None:
        """在事务内写入版本创建 outbox 事件，由发布器异步投递。"""
        repository.create(CreateRecord({
            "aggregate_id": record.id, "project_id": record.project_id,
            "event_type": "training.envpreset.version.created",
            "payload_json": {
                "preset_id": record.preset_id, "version_id": record.id,
                "version": record.version, "project_id": record.project_id,
                "created_by_id": record.created_by_id,
            },
            "published": False,
        }), idempotency_key=event_key)

    def create_preset(
        self, *, project_id: str, name: str, kind: str, spec_json: Mapping[str, object],
        created_by_id: int, idempotency_key: str,
    ) -> EnvPresetVersionRecord:
        """在同一事务内创建预设及其第 1 个版本，并写入版本创建 outbox 事件。

        Args:
            project_id: 项目 ID。
            name: 预设名称。
            kind: 版本类型。
            spec_json: 环境 spec 快照。
            created_by_id: 创建者用户 ID。
            idempotency_key: 幂等键。

        Returns:
            新建的版本记录。
        """
        with self.__data.transaction() as transaction:
            preset_value = transaction.repository("EnvPreset").create(CreateRecord({
                "project_id": project_id, "name": name, "archived": False,
            }), idempotency_key=f"env-preset:{idempotency_key}", select=_PRESET_FIELDS)
            preset = EnvPresetRecord.from_dto(preset_value)
            version_value = transaction.repository("EnvPresetVersion").create(CreateRecord({
                "preset_id": preset.id, "project_id": project_id, "version": 1,
                "kind": kind, "spec_json": dict(spec_json), "created_by_id": created_by_id,
            }), idempotency_key=f"env-version:{idempotency_key}", select=_VERSION_FIELDS)
            version = EnvPresetVersionRecord.from_dto(version_value)
            self._create_outbox(
                transaction.repository("JobOutboxEvent"), version,
                f"env-version-created:{idempotency_key}",
            )
            return version

    def _find_idempotent_version(self, idempotency_key: str) -> EnvPresetVersionRecord | None:
        """按幂等键查找已创建的版本，用于重放去重。"""
        result = self.__data.repository("EnvPresetVersion").list(DataQuery(
            filters=(DataFilter("idempotency_key", "eq", f"env-version:{idempotency_key}"),),
            page_size=1, select=_VERSION_FIELDS,
        ))
        return EnvPresetVersionRecord.from_dto(result.records[0]) if result.records else None

    def _create_version_once(
        self, preset: EnvPresetRecord, *, kind: str, spec_json: Mapping[str, object],
        created_by_id: int, idempotency_key: str,
    ) -> EnvPresetVersionRecord:
        """单次尝试：事务内递增版本号创建版本并写 outbox，冲突时由调用方重试。"""
        with self.__data.transaction() as transaction:
            presets = transaction.repository("EnvPreset")
            current = self.get_preset(preset.id, repository=presets)
            if current is None:
                raise NotFound("EnvPreset 不存在")
            presets.update(
                RecordKey(current.id), UpdateRecord({"archived": current.archived}),
                expected_version=current.version, select=_PRESET_FIELDS,
            )
            versions = transaction.repository("EnvPresetVersion")
            latest = versions.list(DataQuery(
                filters=(DataFilter("preset_id", "eq", current.id),),
                ordering=(DataSort("version", "desc"), DataSort("id", "desc")),
                page_size=1, select=_VERSION_FIELDS,
            ))
            next_version = int(latest.records[0].fields["version"]) + 1 if latest.records else 1
            value = versions.create(CreateRecord({
                "preset_id": current.id, "project_id": current.project_id,
                "version": next_version, "kind": kind, "spec_json": dict(spec_json),
                "created_by_id": created_by_id,
            }), idempotency_key=f"env-version:{idempotency_key}", select=_VERSION_FIELDS)
            record = EnvPresetVersionRecord.from_dto(value)
            self._create_outbox(
                transaction.repository("JobOutboxEvent"), record,
                f"env-version-created:{idempotency_key}",
            )
            return record

    def create_version(
        self, preset: EnvPresetRecord, *, kind: str, spec_json: Mapping[str, object],
        created_by_id: int, idempotency_key: str,
    ) -> EnvPresetVersionRecord:
        """为既有预设创建新不可变版本，带幂等重放与版本冲突重试。

        Args:
            preset: 目标预设记录。
            kind: 版本类型。
            spec_json: 环境 spec 快照。
            created_by_id: 创建者用户 ID。
            idempotency_key: 幂等键。

        Returns:
            新建的版本记录。

        Raises:
            Conflict: 连续三次版本冲突仍无法收敛时抛出。
        """
        replay = self._find_idempotent_version(idempotency_key)
        if replay is not None:
            return replay
        for attempt in range(3):
            try:
                return self._create_version_once(
                    preset, kind=kind, spec_json=spec_json,
                    created_by_id=created_by_id, idempotency_key=idempotency_key,
                )
            except PluginConflictError as exc:
                replay = self._find_idempotent_version(idempotency_key)
                if replay is not None:
                    return replay
                if attempt == 2:
                    raise Conflict("版本号冲突，请重试") from exc
        raise AssertionError("unreachable")

    @staticmethod
    def _job_uses_version(repository, version_ids: tuple[str, ...]) -> bool:
        """判断给定版本中是否有任一个仍被训练任务引用。"""
        if not version_ids:
            return False
        result = repository.list(DataQuery(
            filters=(DataFilter("env_preset_version_id", "in", version_ids),),
            page_size=1, select=("env_preset_version_id",),
        ))
        return bool(result.records)

    def has_deletion_event(
        self,
        aggregate_id: str,
        *,
        event_type: str,
        approval_id: str,
        project_id: str,
    ) -> bool:
        """确认一次已提交的删除事务，供 Guard 执行器重放恢复使用。

        物理删除和删除 outbox 必须在同一个插件事务中提交。执行器在审批
        派发后重放时可能看不到主体，但可以用同一审批 ID 的 outbox 记录证明
        删除已经完成，从而安全地按幂等成功收敛；没有这个证明时不能把任意
        缺失资源当成成功，避免 IDOR/错误请求被吞掉。
        """
        if not aggregate_id or not event_type or not approval_id or not project_id:
            return False
        result = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=(
                DataFilter("aggregate_id", "eq", aggregate_id),
                DataFilter("project_id", "eq", project_id),
                DataFilter("event_type", "eq", event_type),
            ),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=1,
            page_size=20,
            select=("project_id", "payload_json"),
        ))
        for value in result.records:
            payload = value.fields.get("payload_json")
            if isinstance(payload, dict) and str(payload.get("approval_id") or "") == approval_id:
                return True
        return False

    def delete_preset(
        self, preset: EnvPresetRecord, *, approval_id: str, actor_user_id: int,
    ) -> None:
        """物理删除预设及其全部不可变版本，并写入删除 outbox 事件。

        Args:
            preset: 目标预设记录。
            approval_id: 关联审批 ID，写入 outbox 载荷。
            actor_user_id: 操作者用户 ID，写入 outbox 载荷。

        Raises:
            NotFound: 预设不存在。
            Conflict: 版本数超单次安全上限，或仍被任务引用。
        """
        with self.__data.transaction() as transaction:
            presets = transaction.repository("EnvPreset")
            current = self.get_preset(preset.id, repository=presets)
            if current is None:
                raise NotFound("EnvPreset 不存在")
            versions_repo = transaction.repository("EnvPresetVersion")
            versions_page = versions_repo.list(DataQuery(
                filters=(DataFilter("preset_id", "eq", current.id),), page_size=200,
                select=_VERSION_FIELDS,
            ))
            if versions_page.total > len(versions_page.records):
                raise Conflict("EnvPreset 版本数超过单次安全删除上限")
            versions = tuple(EnvPresetVersionRecord.from_dto(item) for item in versions_page.records)
            if self._job_uses_version(
                transaction.repository("TrainingJob"), tuple(item.id for item in versions),
            ):
                raise Conflict("EnvPreset 仍被任务引用（包括终态任务的 repro_bundle），无法物理删除")
            from .wheelhouses import retire_dependencies
            retire_dependencies(transaction, tuple(item.id for item in versions))
            for version in versions:
                versions_repo.delete(RecordKey(version.id), expected_version=version.row_version)
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": current.id, "project_id": current.project_id,
                "event_type": "training.envpreset.deleted",
                "payload_json": {
                    "preset_id": current.id, "project_id": current.project_id,
                    "name": current.name, "approval_id": approval_id,
                    "actor_user_id": actor_user_id,
                },
                "published": False,
            }), idempotency_key=f"env-preset-deleted:{current.id}:{current.version}")
            presets.delete(RecordKey(current.id), expected_version=current.version)

    def delete_version(
        self, version: EnvPresetVersionRecord, *, approval_id: str, actor_user_id: int,
    ) -> None:
        """物理删除单个版本，写入删除 outbox 事件；被任务引用时拒绝。

        Args:
            version: 目标版本记录。
            approval_id: 关联审批 ID，写入 outbox 载荷。
            actor_user_id: 操作者用户 ID，写入 outbox 载荷。

        Raises:
            NotFound: 版本不存在。
            Conflict: 版本仍被任务引用。
        """
        with self.__data.transaction() as transaction:
            versions = transaction.repository("EnvPresetVersion")
            current = self.get_version(version.id, repository=versions)
            if current is None:
                raise NotFound("EnvPreset 版本不存在")
            if self._job_uses_version(transaction.repository("TrainingJob"), (current.id,)):
                raise Conflict("EnvPreset 版本仍被任务引用（包括终态任务的 repro_bundle），无法物理删除")
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": current.id, "project_id": current.project_id,
                "event_type": "training.envpreset.version.deleted",
                "payload_json": {
                    "preset_id": current.preset_id, "version_id": current.id,
                    "project_id": current.project_id, "approval_id": approval_id,
                    "actor_user_id": actor_user_id,
                },
                "published": False,
            }), idempotency_key=f"env-version-deleted:{current.id}:{current.row_version}")
            from .wheelhouses import retire_dependencies
            retire_dependencies(transaction, (current.id,))
            versions.delete(RecordKey(current.id), expected_version=current.row_version)


__all__ = (
    "EnvPresetPage", "EnvPresetRecord", "EnvPresetRepository",
    "EnvPresetVersionPage", "EnvPresetVersionRecord",
)
