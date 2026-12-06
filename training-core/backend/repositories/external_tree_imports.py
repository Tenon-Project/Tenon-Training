"""Declared state machine for external Dataset tree imports."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)

from ..dtos import DatasetVersionDTO, ExternalTreeImportEntry, ExternalTreeImportStart
from ..exceptions import Conflict, NotFound


_LEASE_FIELDS = (
    "project_id", "dataset_name", "version", "caller_plugin_id", "actor_user_id",
    "source_uri", "status", "lease_token_hash", "expires_at", "dataset_version_id",
    "candidate_blob_hashes_json", "created_at", "updated_at", "row_version",
    "idempotency_key",
)
_VERSION_FIELDS = (
    "dataset_id", "project_id", "version", "content_hash", "manifest_object_key",
    "total_size_bytes", "source_uri", "branch_id", "parent_version_id",
    "created_by_id", "created_at", "row_version", "idempotency_key",
)
_BLOB_FIELDS = ("size_bytes", "ref_count", "last_referenced_at", "version", "idempotency_key")


def _time(value: object, field: str) -> datetime:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    if isinstance(value, str):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is not None:
            return result
    raise ValueError(f"{field} 无效")


@dataclass(frozen=True, slots=True)
class ExternalImportLeaseRecord:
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

    @classmethod
    def from_dto(cls, value) -> "ExternalImportLeaseRecord":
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
        )


def version_dto(value) -> DatasetVersionDTO:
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
    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        self.__data = data

    @staticmethod
    def _lease(repository, lease_id: str) -> ExternalImportLeaseRecord | None:
        value = repository.get(key=RecordKey(lease_id), select=_LEASE_FIELDS)
        return None if value is None else ExternalImportLeaseRecord.from_dto(value)

    def get_lease(self, lease_id: str) -> ExternalImportLeaseRecord | None:
        return self._lease(self.__data.repository("DatasetExternalImportLease"), lease_id)

    def create_lease(
        self, request: ExternalTreeImportStart, *, placeholder_hash: str, expires_at: datetime,
    ) -> ExternalImportLeaseRecord:
        value = self.__data.repository("DatasetExternalImportLease").create(CreateRecord({
            "project_id": request.project_id, "dataset_name": request.dataset_name.strip(),
            "version": request.version.strip(), "caller_plugin_id": request.caller_plugin_id,
            "actor_user_id": request.actor_user_id, "source_uri": request.source_uri.strip(),
            "status": "issuing", "lease_token_hash": placeholder_hash,
            "expires_at": expires_at, "dataset_version_id": None,
            "candidate_blob_hashes_json": [],
        }), idempotency_key=f"external-import-start:{placeholder_hash}", select=_LEASE_FIELDS)
        return ExternalImportLeaseRecord.from_dto(value)

    def update_lease(
        self, lease: ExternalImportLeaseRecord, changes: dict[str, object],
    ) -> ExternalImportLeaseRecord:
        value = self.__data.repository("DatasetExternalImportLease").update(
            RecordKey(lease.id), UpdateRecord(changes), expected_version=lease.version,
            select=_LEASE_FIELDS,
        )
        return ExternalImportLeaseRecord.from_dto(value)

    def claim_finalize(
        self, lease: ExternalImportLeaseRecord, hashes: tuple[str, ...],
    ) -> ExternalImportLeaseRecord:
        if lease.status == "finalizing":
            return lease
        if lease.status != "issued":
            raise Conflict(f"lease 状态不允许 finalize: {lease.status}")
        return self.update_lease(lease, {
            "status": "finalizing", "candidate_blob_hashes_json": list(hashes),
        })

    @staticmethod
    def _find(repository, filters, select):
        page = repository.list(DataQuery(filters=tuple(filters), page_size=1, select=select))
        return page.records[0] if page.records else None

    def version(self, version_id: str) -> DatasetVersionDTO | None:
        value = self.__data.repository("DatasetVersion").get(
            key=RecordKey(version_id), select=_VERSION_FIELDS,
        )
        return None if value is None else version_dto(value)

    def finalize(
        self, lease: ExternalImportLeaseRecord, *, entries: tuple[ExternalTreeImportEntry, ...],
        content_hash: str, manifest_object_key: str, total_size_bytes: int,
        actor_user_id: int,
    ) -> DatasetVersionDTO:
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
            dataset = self._find(datasets, (
                DataFilter("project_id", "eq", current.project_id),
                DataFilter("name", "eq", current.dataset_name),
            ), ("project_id", "name", "archived", "version", "idempotency_key"))
            if dataset is None:
                dataset = datasets.create(CreateRecord({
                    "project_id": current.project_id, "name": current.dataset_name,
                    "archived": False,
                }), idempotency_key=(
                    "external-dataset:" + hashlib.sha256(
                        f"{current.project_id}:{current.dataset_name}".encode(),
                    ).hexdigest()
                ), select=("project_id", "name", "archived", "version", "idempotency_key"))

            versions = transaction.repository("DatasetVersion")
            existing = self._find(versions, (
                DataFilter("dataset_id", "eq", str(dataset.key.id)),
                DataFilter("content_hash", "eq", content_hash),
            ), _VERSION_FIELDS)
            if existing is None:
                conflict = self._find(versions, (
                    DataFilter("dataset_id", "eq", str(dataset.key.id)),
                    DataFilter("version", "eq", current.version_name),
                ), _VERSION_FIELDS)
                if conflict is not None:
                    raise Conflict("Dataset 版本号已存在且内容不同")
                value = versions.create(CreateRecord({
                    "dataset_id": str(dataset.key.id), "project_id": current.project_id,
                    "version": current.version_name, "content_hash": content_hash,
                    "manifest_object_key": manifest_object_key,
                    "total_size_bytes": total_size_bytes, "source_uri": current.source_uri,
                    "branch_id": "", "parent_version_id": "", "created_by_id": actor_user_id,
                }), idempotency_key=f"external-version:{current.id}", select=_VERSION_FIELDS)
                version = version_dto(value)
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
        lease = self.get_lease(lease_id)
        if lease is None:
            return None
        if lease.status == "completed":
            raise Conflict("已完成的外部导入不能 abort")
        return self.update_lease(lease, {
            "status": "aborted", "candidate_blob_hashes_json": list(hashes),
        })

    def gc_leases(self, *, lease_id: str, now: datetime) -> tuple[ExternalImportLeaseRecord, ...]:
        repository = self.__data.repository("DatasetExternalImportLease")
        for status in ("issuing", "issued"):
            page = repository.list(DataQuery(
                filters=(DataFilter("status", "eq", status), DataFilter("expires_at", "lte", now)),
                page_size=200, select=_LEASE_FIELDS,
            ))
            for value in page.records:
                lease = ExternalImportLeaseRecord.from_dto(value)
                self.update_lease(lease, {"status": "expired"})
        filters = [DataFilter("status", "in", ("aborted", "expired"))]
        if lease_id:
            filters.append(DataFilter("id", "eq", lease_id))
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=(DataSort("updated_at"), DataSort("id")),
            page_size=200, select=_LEASE_FIELDS,
        ))
        return tuple(ExternalImportLeaseRecord.from_dto(item) for item in page.records)

    def blob_referenced(self, blob_hash: str) -> bool:
        blob = self.__data.repository("DatasetBlobReference").get(
            key=RecordKey(blob_hash), select=_BLOB_FIELDS,
        )
        if blob is not None and int(blob.fields["ref_count"] or 0) > 0:
            return True
        files = self.__data.repository("DatasetFile").list(DataQuery(
            filters=(DataFilter("blob_hash", "eq", blob_hash),), page_size=1,
            select=("blob_hash",),
        ))
        return bool(files.records)


__all__ = ("ExternalImportLeaseRecord", "ExternalTreeImportRepository", "version_dto")
