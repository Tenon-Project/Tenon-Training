"""外部数据集树形导入的声明式状态机：lease 状态流转与版本落库。"""

from __future__ import annotations

import hashlib
from uuid import NAMESPACE_URL, uuid5
from dataclasses import dataclass
from datetime import datetime, timezone

from src.plugin_sdk.errors import PluginConflictError

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)

from ..dtos import DatasetVersionDTO, ExternalTreeImportEntry, ExternalTreeImportStart
from ..exceptions import Conflict, NotFound


_LEASE_FIELDS = (
    "project_id", "dataset_name", "version", "caller_plugin_id", "actor_user_id",
    "source_uri", "status", "lease_token_hash", "expires_at", "dataset_version_id",
    "candidate_blob_hashes_json", "created_at", "updated_at", "row_version",
    "idempotency_key", "target_dataset_id", "target_branch_id", "source_version_id", "bootstrap_main",
)
_VERSION_FIELDS = (
    "dataset_id", "project_id", "version", "content_hash", "manifest_object_key",
    "total_size_bytes", "source_uri", "branch_id", "parent_version_id",
    "created_by_id", "created_at", "row_version", "idempotency_key",
)
_BLOB_FIELDS = ("size_bytes", "ref_count", "last_referenced_at", "version", "idempotency_key")


def _time(value: object, field: str) -> datetime:
    """解析带时区的时间值；非 datetime 字符串按 ISO 格式解析。"""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    if isinstance(value, str):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is not None:
            return result
    raise ValueError(f"{field} 无效")


@dataclass(frozen=True, slots=True)
class ExternalImportLeaseRecord:
    """外部导入 lease 记录，承载从发起到完成的状态机字段。"""

    id: str
    project_id: str
    dataset_name: str
    version_name: str
    caller_plugin_id: str
    actor_user_id: int
    source_uri: str
    status: str
    lease_token_hash: str
    expires_at: datetime
    dataset_version_id: str | None
    candidate_blob_hashes: tuple[str, ...]
    created_at: datetime
    updated_at: datetime
    version: int
    target_dataset_id: str | None = None
    target_branch_id: str | None = None
    source_version_id: str | None = None
    bootstrap_main: bool = False

    @classmethod
    def from_dto(cls, value) -> "ExternalImportLeaseRecord":
        """从 Host 返回的 RecordDTO 构造 lease 记录，严格校验字段集与并发版本。"""
        fields = value.fields
        if set(fields) != set(_LEASE_FIELDS):
            raise ValueError("DatasetExternalImportLease Host 返回字段无效")
        if type(value.version) is not int or fields["row_version"] != value.version:
            raise ValueError("DatasetExternalImportLease Host 并发版本无效")
        hashes = fields["candidate_blob_hashes_json"]
        if not isinstance(hashes, list):
            raise ValueError("candidate_blob_hashes_json 无效")
        return cls(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            dataset_name=str(fields["dataset_name"]), version_name=str(fields["version"]),
            caller_plugin_id=str(fields["caller_plugin_id"]),
            actor_user_id=int(fields["actor_user_id"]), source_uri=str(fields["source_uri"]),
            status=str(fields["status"]), lease_token_hash=str(fields["lease_token_hash"]),
            expires_at=_time(fields["expires_at"], "expires_at"),
            dataset_version_id=(
                None if fields["dataset_version_id"] in (None, "")
                else str(fields["dataset_version_id"])
            ),
            candidate_blob_hashes=tuple(str(item) for item in hashes),
            created_at=_time(fields["created_at"], "created_at"),
            updated_at=_time(fields["updated_at"], "updated_at"), version=value.version,
            target_dataset_id=str(fields["target_dataset_id"] or "") or None,
            target_branch_id=str(fields["target_branch_id"] or "") or None,
            source_version_id=str(fields["source_version_id"] or "") or None,
            bootstrap_main=bool(fields["bootstrap_main"]),
        )


def version_dto(value) -> DatasetVersionDTO:
    """将 DatasetVersion 的 RecordDTO 转换为只读 DTO，校验字段集完整。"""
    fields = value.fields
    if set(fields) != set(_VERSION_FIELDS):
        raise ValueError("DatasetVersion Host 返回字段无效")
    return DatasetVersionDTO(
        id=str(value.key.id), dataset_id=str(fields["dataset_id"]),
        project_id=str(fields["project_id"]), version=str(fields["version"]),
        content_hash=str(fields["content_hash"]),
        manifest_object_key=str(fields["manifest_object_key"] or ""),
        total_size_bytes=int(fields["total_size_bytes"] or 0),
        source_uri=None if fields["source_uri"] in (None, "") else str(fields["source_uri"]),
        branch_id=str(fields["branch_id"] or ""),
        parent_version_id=str(fields["parent_version_id"] or ""),
        created_by_id=int(fields["created_by_id"]),
        created_at=_time(fields["created_at"], "created_at"),
    )


class ExternalTreeImportRepository:
    """外部数据集树形导入仓储：lease 状态机推进与最终版本提交。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        self.__data = data

    @staticmethod
    def _lease(repository, lease_id: str) -> ExternalImportLeaseRecord | None:
        """按主键读取 lease 记录；不存在时返回 None。"""
        value = repository.get(key=RecordKey(lease_id), select=_LEASE_FIELDS)
        return None if value is None else ExternalImportLeaseRecord.from_dto(value)

    def get_lease(self, lease_id: str) -> ExternalImportLeaseRecord | None:
        """按主键读取 lease 记录；不存在时返回 None。"""
        return self._lease(self.__data.repository("DatasetExternalImportLease"), lease_id)

    def create_lease(
        self, request: ExternalTreeImportStart, *, placeholder_hash: str, expires_at: datetime,
    ) -> ExternalImportLeaseRecord:
        """以占位哈希幂等创建 issuing 状态的导入 lease。

        Args:
            request: 外部导入启动请求。
            placeholder_hash: 占位哈希，用作幂等键与初始 token 哈希。
            expires_at: lease 过期时间。

        Returns:
            新建的 lease 记录。
        """
        from ..services.job_deletion import touch_project_scope
        with self.__data.transaction() as transaction:
            touch_project_scope(transaction, project_id=str(request.project_id))
            value = transaction.repository("DatasetExternalImportLease").create(CreateRecord({
                "project_id": request.project_id, "dataset_name": request.dataset_name.strip(),
                "version": request.version.strip(), "caller_plugin_id": request.caller_plugin_id,
                "actor_user_id": request.actor_user_id, "source_uri": request.source_uri.strip(),
                "status": "issuing", "lease_token_hash": placeholder_hash,
                "expires_at": expires_at, "dataset_version_id": None,
                "candidate_blob_hashes_json": [],
                "target_dataset_id": request.target_dataset_id or None,
                "target_branch_id": request.target_branch_id or None,
                "source_version_id": request.source_version_id or None,
                "bootstrap_main": request.bootstrap_main,
            }), idempotency_key=f"external-import-start:{placeholder_hash}", select=_LEASE_FIELDS)
        return ExternalImportLeaseRecord.from_dto(value)

    def update_lease(
        self, lease: ExternalImportLeaseRecord, changes: dict[str, object],
    ) -> ExternalImportLeaseRecord:
        """以 CAS 更新 lease 字段；版本不匹配时抛冲突。"""
        value = self.__data.repository("DatasetExternalImportLease").update(
            RecordKey(lease.id), UpdateRecord(changes), expected_version=lease.version,
            select=_LEASE_FIELDS,
        )
        return ExternalImportLeaseRecord.from_dto(value)

    def expire_lease_if_due(self, lease_id: str, *, now: datetime) -> ExternalImportLeaseRecord:
        """将到期的 lease 置为 expired 并持久化；CAS 失败时重读真正的胜出者。"""
        for _ in range(3):
            try:
                with self.__data.transaction() as transaction:
                    leases = transaction.repository("DatasetExternalImportLease")
                    current = self._lease(leases, lease_id)
                    if current is None:
                        raise NotFound("外部导入 lease 不存在")
                    if current.status not in {"issuing", "issued"} or current.expires_at > now:
                        return current
                    value = leases.update(RecordKey(current.id), UpdateRecord({"status": "expired"}),
                        expected_version=current.version, select=_LEASE_FIELDS)
                    return ExternalImportLeaseRecord.from_dto(value)
            except PluginConflictError:
                continue
        raise Conflict("外部导入 lease 状态持续变化，请重试")

    def claim_finalize(
        self, lease: ExternalImportLeaseRecord, hashes: tuple[str, ...], *, clock=None,
    ) -> ExternalImportLeaseRecord:
        """认领 lease 进入 finalizing：登记候选 blob 哈希集并做时效校验。

        Args:
            lease: 调用方持有的 lease 记录，用于版本比对。
            hashes: 本次导入的候选 blob 哈希集合。
            clock: 可注入时钟，默认 UTC 当前时间。

        Returns:
            进入 finalizing 后的 lease 记录。

        Raises:
            NotFound: lease 不存在。
            Conflict: 状态不允许、已过期、版本变化或已在提交其他文件集合。
        """
        clock = clock or (lambda: datetime.now(timezone.utc))
        with self.__data.transaction() as transaction:
            leases = transaction.repository("DatasetExternalImportLease")
            current = self._lease(leases, lease.id)
            if current is None:
                raise NotFound("外部导入 lease 不存在")
            if current.status == "completed" and current.dataset_version_id:
                return current
            if current.status not in {"issued", "finalizing"}:
                raise Conflict(f"lease 状态不允许 finalize: {current.status}")
            # 不复用此前回执校验的时间：派生的文件 IO 可能耗时很久，
            # 足以让 lease 过期或被别处认领。
            if current.expires_at <= clock():
                raise Conflict("外部导入 lease 已过期")
            if current.version != lease.version:
                raise Conflict("外部导入 lease 已发生变化，请核对原提交")
            if current.status == "finalizing":
                if set(current.candidate_blob_hashes) != set(hashes):
                    raise Conflict("外部导入 lease 正在提交其他文件集合")
                return current
            value = leases.update(RecordKey(current.id),
                UpdateRecord({"status": "finalizing", "candidate_blob_hashes_json": list(hashes)}),
                expected_version=current.version, select=_LEASE_FIELDS)
            return ExternalImportLeaseRecord.from_dto(value)

    @staticmethod
    def _find(repository, filters, select):
        """读取满足过滤条件的第一条记录；无命中返回 None。"""
        page = repository.list(DataQuery(filters=tuple(filters), page_size=1, select=select))
        return page.records[0] if page.records else None

    def version(self, version_id: str) -> DatasetVersionDTO | None:
        """按主键读取数据集版本 DTO；不存在时返回 None。"""
        value = self.__data.repository("DatasetVersion").get(
            key=RecordKey(version_id), select=_VERSION_FIELDS,
        )
        return None if value is None else version_dto(value)

    @classmethod
    def verified_source(cls, data, *, project_id, dataset_id, version_id, source_uri, caller_plugin_id):
        """核验外部导入来源：数据集、版本、source_uri 与已完成 lease 必须全部一致。

        Returns:
            (Dataset 记录, DatasetVersionDTO) 元组；任一校验失败返回 None。
        """
        dataset = data.repository("Dataset").get(key=RecordKey(dataset_id), select=("project_id", "name", "archived", "version"))
        version = data.repository("DatasetVersion").get(key=RecordKey(version_id), select=_VERSION_FIELDS)
        if not dataset or not version or str(dataset.fields["project_id"]) != project_id or str(version.fields["project_id"]) != project_id or str(version.fields["dataset_id"]) != dataset_id:
            return None
        if version.fields["source_uri"] != source_uri:
            return None
        lease = cls._find(data.repository("DatasetExternalImportLease"), (
            DataFilter("dataset_version_id", "eq", version_id),
            DataFilter("caller_plugin_id", "eq", caller_plugin_id),
            DataFilter("status", "eq", "completed"),
        ), _LEASE_FIELDS)
        if not lease or str(lease.fields["project_id"]) != project_id or lease.fields["source_uri"] != source_uri:
            return None
        return dataset, version_dto(version)

    @classmethod
    def update_target(cls, data, *, project_id, dataset_id, branch_id, source_version_id, source_uri, caller_plugin_id, bootstrap_main=False):
        """核验并锁定外部导入的更新目标：来源、分支锁定与分支头版本一致性。

        Args:
            data: 插件数据端口。
            project_id: 项目 ID。
            dataset_id: 目标数据集 ID。
            branch_id: 目标分支 ID。
            source_version_id: 来源版本 ID。
            source_uri: 来源 URI，用于核验。
            caller_plugin_id: 调用方插件 ID。
            bootstrap_main: 是否走默认 main 分支引导路径。

        Returns:
            (Dataset 记录, 分支记录或 None, 来源版本 DTO) 元组。

        Raises:
            Conflict: 来源未核验、归档数据集、分支冲突等。
            NotFound: 指定的数据集分支不存在。
        """
        info = cls.verified_source(data, project_id=project_id, dataset_id=dataset_id,
            version_id=source_version_id, source_uri=source_uri, caller_plugin_id=caller_plugin_id)
        if not info:
            raise Conflict("数据集原始导入来源未核验或已变更")
        dataset, source_version = info
        if dataset.fields["archived"]:
            raise Conflict("归档数据集不能更新")
        if bootstrap_main:
            if branch_id != str(uuid5(NAMESPACE_URL, f"training-core:dataset-main:{dataset_id}")):
                raise Conflict("默认分支标识不匹配")
            existing_branch = cls._find(data.repository("DatasetBranch"),
                (DataFilter("dataset_id", "eq", dataset_id),), ("dataset_id",))
            if existing_branch is not None:
                raise Conflict("数据集已有分支，请刷新后选择更新目标")
            recent = data.repository("DatasetVersion").list(DataQuery(
                filters=(DataFilter("dataset_id", "eq", dataset_id),),
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                page_size=1, select=("dataset_id",)))
            if not recent.records or str(recent.records[0].key.id) != source_version_id:
                raise Conflict("来源版本不是最新版本，请刷新")
            return dataset, None, source_version
        branch = data.repository("DatasetBranch").get(key=RecordKey(branch_id),
            select=("dataset_id", "head_version_id", "is_locked", "version"))
        if not branch or str(branch.fields["dataset_id"]) != dataset_id:
            raise NotFound("指定的数据集分支不存在")
        if branch.fields["is_locked"]:
            raise Conflict("目标分支已锁定")
        head = str(branch.fields["head_version_id"] or "")
        if head and head != source_version_id:
            raise Conflict("目标分支的最新版本已变化，请刷新后更新")
        return dataset, branch, source_version

    def finalize(
        self, lease: ExternalImportLeaseRecord, *, entries: tuple[ExternalTreeImportEntry, ...],
        content_hash: str, manifest_object_key: str, total_size_bytes: int,
        actor_user_id: int,
    ) -> DatasetVersionDTO:
        """提交 finalizing lease：落库数据集版本、文件与 blob 引用，并写创建事件。

        Args:
            lease: 处于 finalizing 的 lease 记录。
            entries: 导入的文件条目列表。
            content_hash: 数据集内容哈希，用于去重判断。
            manifest_object_key: manifest 对象存储 key。
            total_size_bytes: 数据集总大小。
            actor_user_id: 操作者用户 ID。

        Returns:
            提交完成（或重放命中）的数据集版本 DTO。

        Raises:
            NotFound: lease 不存在。
            Conflict: 状态不允许、版本冲突或同名数据集冲突。
        """
        with self.__data.transaction() as transaction:
            leases = transaction.repository("DatasetExternalImportLease")
            current = self._lease(leases, lease.id)
            if current is None:
                raise NotFound("外部导入 lease 不存在")
            if current.status == "completed" and current.dataset_version_id:
                versions = transaction.repository("DatasetVersion")
                value = versions.get(key=RecordKey(current.dataset_version_id), select=_VERSION_FIELDS)
                if value is None:
                    raise Conflict("已完成 lease 缺少 DatasetVersion")
                return version_dto(value)
            if current.status != "finalizing":
                raise Conflict(f"lease 状态不允许 finalize: {current.status}")

            datasets = transaction.repository("Dataset")
            branch = None
            if current.target_dataset_id:
                dataset, branch, _ = self.update_target(transaction, project_id=current.project_id,
                    dataset_id=current.target_dataset_id, branch_id=current.target_branch_id,
                    source_version_id=current.source_version_id, source_uri=current.source_uri,
                    caller_plugin_id=current.caller_plugin_id, bootstrap_main=current.bootstrap_main)
                if current.bootstrap_main:
                    # 与普通建分支路径串行化：该路径同样对 Dataset 做 CAS。
                    datasets.update(dataset.key, UpdateRecord({"archived": False}),
                        expected_version=dataset.version, select=("project_id", "name", "archived", "version"))
                    dataset, branch, _ = self.update_target(transaction, project_id=current.project_id,
                        dataset_id=current.target_dataset_id, branch_id=current.target_branch_id,
                        source_version_id=current.source_version_id, source_uri=current.source_uri,
                        caller_plugin_id=current.caller_plugin_id, bootstrap_main=True)
            else:
                dataset = self._find(datasets, (
                    DataFilter("project_id", "eq", current.project_id),
                    DataFilter("name", "eq", current.dataset_name),
                ), ("project_id", "name", "archived", "version", "idempotency_key"))
                if dataset is not None:
                    if dataset.fields["archived"]:
                        raise Conflict("归档数据集不能导入")
                    source = self._find(transaction.repository("DatasetVersion"), (
                        DataFilter("dataset_id", "eq", str(dataset.key.id)),
                        DataFilter("source_uri", "eq", current.source_uri),
                    ), _VERSION_FIELDS)
                    if not source or not self.verified_source(transaction, project_id=current.project_id,
                        dataset_id=str(dataset.key.id), version_id=str(source.key.id),
                        source_uri=current.source_uri, caller_plugin_id=current.caller_plugin_id):
                        raise Conflict("同名数据集已存在，请更改名称或从数据集详情更新")
                else:
                    dataset = datasets.create(CreateRecord({
                        "project_id": current.project_id, "name": current.dataset_name, "archived": False,
                    }), idempotency_key=("external-dataset:" + hashlib.sha256(
                        f"{current.project_id}:{current.dataset_name}".encode()).hexdigest()),
                        select=("project_id", "name", "archived", "version", "idempotency_key"))
                    if not dataset.created:
                        raise Conflict("同名数据集已存在，请从数据集详情更新")

            versions = transaction.repository("DatasetVersion")
            existing = self._find(versions, (
                DataFilter("dataset_id", "eq", str(dataset.key.id)),
                DataFilter("content_hash", "eq", content_hash),
            ), _VERSION_FIELDS)
            if existing is not None and current.target_dataset_id:
                raise Conflict("源数据暂无变化，未创建新版本", code="training.dataset_content_exists")
            if existing is None:
                conflict = self._find(versions, (
                    DataFilter("dataset_id", "eq", str(dataset.key.id)),
                    DataFilter("version", "eq", current.version_name),
                ), _VERSION_FIELDS)
                if conflict is not None:
                    raise Conflict("Dataset 版本号已存在且内容不同")
                if current.bootstrap_main:
                    branch = transaction.repository("DatasetBranch").create(CreateRecord({
                        "dataset_id": current.target_dataset_id, "name": "main",
                        "parent_version_id": current.source_version_id, "head_version_id": current.source_version_id,
                        "is_locked": False, "created_by_id": actor_user_id,
                    }), key=RecordKey(current.target_branch_id),
                        idempotency_key=f"external-main-branch:{current.target_dataset_id}",
                        select=("dataset_id", "head_version_id", "is_locked", "version"))
                    if not branch.created:
                        raise Conflict("默认分支已存在，请刷新后重试")
                value = versions.create(CreateRecord({
                    "dataset_id": str(dataset.key.id), "project_id": current.project_id,
                    "version": current.version_name, "content_hash": content_hash,
                    "manifest_object_key": manifest_object_key,
                    "total_size_bytes": total_size_bytes, "source_uri": current.source_uri,
                    "branch_id": current.target_branch_id or "", "parent_version_id": str(branch.fields["head_version_id"] or "") if branch else "", "created_by_id": actor_user_id,
                }), idempotency_key=f"external-version:{current.id}", select=_VERSION_FIELDS)
                version = version_dto(value)
                if not value.created:
                    raise Conflict("Dataset 版本号已存在，未创建新版本")
                if branch is not None:
                    transaction.repository("DatasetBranch").update(branch.key,
                        UpdateRecord({"head_version_id": version.id}), expected_version=branch.version,
                        select=("dataset_id", "head_version_id", "is_locked", "version"))
                files = transaction.repository("DatasetFile")
                blobs = transaction.repository("DatasetBlobReference")
                for entry in entries:
                    files.create(CreateRecord({
                        "version_id": version.id, "path": entry.path,
                        "blob_hash": entry.blob_hash, "size_bytes": entry.size_bytes,
                        "mime_type": entry.mime_type, "is_symlink": False, "link_target": "",
                    }), idempotency_key=(
                        "external-file:" + hashlib.sha256(
                            f"{version.id}:{entry.path}".encode(),
                        ).hexdigest()
                    ))
                    blob = blobs.get(
                        key=RecordKey(entry.blob_hash), select=_BLOB_FIELDS,
                    )
                    if blob is None:
                        blob = blobs.create(CreateRecord({
                            "blob_hash": entry.blob_hash,
                            "size_bytes": entry.size_bytes, "ref_count": 0,
                        }), idempotency_key=f"blob:{entry.blob_hash}", select=_BLOB_FIELDS)
                    if int(blob.fields["size_bytes"]) != entry.size_bytes:
                        raise Conflict("相同 blob_hash 的 size_bytes 不一致")
                    blobs.update(
                        RecordKey(entry.blob_hash),
                        UpdateRecord({"ref_count": int(blob.fields["ref_count"] or 0) + 1}),
                        expected_version=blob.version, select=_BLOB_FIELDS,
                    )
                transaction.repository("JobOutboxEvent").create(CreateRecord({
                    "aggregate_id": version.id, "project_id": current.project_id,
                    "event_type": "training.dataset.version.created",
                    "payload_json": {
                        "dataset_id": version.dataset_id, "version_id": version.id,
                        "version": version.version, "content_hash": content_hash,
                        "project_id": current.project_id, "created_by_id": actor_user_id,
                    }, "published": False,
                }), idempotency_key=f"external-version-created:{version.id}")
            else:
                version = version_dto(existing)

            leases.update(
                RecordKey(current.id), UpdateRecord({
                    "status": "completed", "dataset_version_id": version.id,
                    "candidate_blob_hashes_json": [],
                }), expected_version=current.version, select=_LEASE_FIELDS,
            )
            return version

    def mark_aborted(self, lease_id: str, hashes: tuple[str, ...]) -> ExternalImportLeaseRecord | None:
        """将 lease 标记为 aborted 并登记候选 blob 哈希，供后续 GC 回收。"""
        lease = self.get_lease(lease_id)
        if lease is None:
            return None
        if lease.status == "completed":
            raise Conflict("已完成的外部导入不能 abort")
        return self.update_lease(lease, {
            "status": "aborted", "candidate_blob_hashes_json": list(hashes),
        })

    def gc_leases(self, *, lease_id: str, now: datetime) -> tuple[ExternalImportLeaseRecord, ...]:
        """GC 入口：先到期未决 lease，再返回 aborted/expired 供上层清理。"""
        repository = self.__data.repository("DatasetExternalImportLease")
        scope = (DataFilter("id", "eq", lease_id),) if lease_id else ()
        for status in ("issuing", "issued"):
            page = repository.list(DataQuery(
                filters=(*scope, DataFilter("status", "eq", status), DataFilter("expires_at", "lte", now)),
                page_size=200, select=_LEASE_FIELDS,
            ))
            for value in page.records:
                lease = ExternalImportLeaseRecord.from_dto(value)
                self.expire_lease_if_due(lease.id, now=now)
        filters = [DataFilter("status", "in", ("aborted", "expired"))]
        if lease_id:
            filters.append(DataFilter("id", "eq", lease_id))
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("updated_at"), DataSort("id")),
            page_size=200, select=_LEASE_FIELDS,
        ))
        return tuple(ExternalImportLeaseRecord.from_dto(item) for item in page.records)

    def referenced_hashes(self, hashes):
        if not hashes:
            return set()
        referenced = set()
        for model in ("DatasetBlobReference", "DatasetFile", "DatasetBlobGrant"):
            pending = tuple(digest for digest in hashes if digest not in referenced)
            while pending:
                filters = (DataFilter("blob_hash", "in", pending),)
                if model == "DatasetBlobReference":
                    filters += (DataFilter("ref_count", "gt", 0),)
                page = self.__data.repository(model).list(DataQuery(
                    filters=filters, select=("blob_hash",), page_size=200,
                ))
                found = {row.fields["blob_hash"] for row in page.records}
                if len(page.records) != min(200, page.total) or not found.issubset(pending):
                    raise Conflict("文件引用检查结果不完整")
                referenced.update(found)
                if len(page.records) == page.total:
                    break
                pending = tuple(value for value in pending if value not in found)
        return referenced


__all__ = ("ExternalImportLeaseRecord", "ExternalTreeImportRepository", "version_dto")
