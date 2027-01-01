"""环境预设 wheelhouse 构建状态的声明式数据持久化。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)

from ..exceptions import Conflict, NotFound, OptimisticLockConflict


_BUILD_FIELDS = (
    "env_preset_version_id", "preset_id", "project_id", "status", "cache_key",
    "python_version", "platform", "architecture", "cuda_version",
    "requirements_object_key", "requirements_sha256", "wheelhouse_object_key",
    "wheelhouse_sha256", "wheel_count", "size_bytes", "build_task_id",
    "error_message", "created_by_id", "created_at", "updated_at", "version",
    "idempotency_key",
)
_ENV_FIELDS = ("preset_id", "project_id", "kind", "spec_json")


def _datetime(value: object, field: str) -> datetime:
    """解析必须带时区的时间值；无效抛 ValueError。"""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
    raise ValueError(f"{field} 无效")


@dataclass(frozen=True, slots=True)
class WheelhouseBuildRecord:
    """wheelhouse 构建记录：构建目标、产物对象键与状态。"""

    id: str
    env_preset_version_id: str
    preset_id: str
    project_id: str
    status: str
    cache_key: str
    python_version: str
    platform: str
    architecture: str
    cuda_version: str
    requirements_object_key: str
    requirements_sha256: str
    wheelhouse_object_key: str
    wheelhouse_sha256: str
    wheel_count: int
    size_bytes: int
    build_task_id: str
    error_message: str
    created_by_id: int
    created_at: datetime
    updated_at: datetime
    version: int
    idempotency_key: str
    created: bool

    @classmethod
    def from_dto(cls, value) -> "WheelhouseBuildRecord":
        """从 Host 返回的 RecordDTO 构造构建记录；严格校验字段集与并发版本。"""
        fields = value.fields
        if set(fields) != set(_BUILD_FIELDS):
            raise ValueError("EnvWheelhouseBuild Host 返回字段无效")
        if type(value.version) is not int or fields["version"] != value.version:
            raise ValueError("EnvWheelhouseBuild Host 并发版本无效")
        return cls(
            id=str(value.key.id),
            env_preset_version_id=str(fields["env_preset_version_id"]),
            preset_id=str(fields["preset_id"]), project_id=str(fields["project_id"]),
            status=str(fields["status"]), cache_key=str(fields["cache_key"]),
            python_version=str(fields["python_version"]), platform=str(fields["platform"]),
            architecture=str(fields["architecture"]), cuda_version=str(fields["cuda_version"]),
            requirements_object_key=str(fields["requirements_object_key"]),
            requirements_sha256=str(fields["requirements_sha256"]),
            wheelhouse_object_key=str(fields["wheelhouse_object_key"]),
            wheelhouse_sha256=str(fields["wheelhouse_sha256"]),
            wheel_count=int(fields["wheel_count"] or 0), size_bytes=int(fields["size_bytes"] or 0),
            build_task_id=str(fields["build_task_id"] or ""),
            error_message=str(fields["error_message"] or ""),
            created_by_id=int(fields["created_by_id"]),
            created_at=_datetime(fields["created_at"], "created_at"),
            updated_at=_datetime(fields["updated_at"], "updated_at"),
            version=value.version, idempotency_key=str(fields["idempotency_key"] or ""),
            created=bool(value.created),
        )


@dataclass(frozen=True, slots=True)
class WheelhouseEnvRecord:
    """wheelhouse 构建所需的环境预设版本信息。"""

    id: str
    preset_id: str
    project_id: str
    kind: str
    spec: Mapping[str, object]

    @classmethod
    def from_dto(cls, value) -> "WheelhouseEnvRecord":
        """从 Host 返回的 RecordDTO 构造环境版本记录；spec_json 必须是对象。"""
        fields = value.fields
        if set(fields) != set(_ENV_FIELDS) or not isinstance(fields["spec_json"], Mapping):
            raise ValueError("EnvPresetVersion Host 返回字段无效")
        return cls(
            id=str(value.key.id), preset_id=str(fields["preset_id"]),
            project_id=str(fields["project_id"]), kind=str(fields["kind"]),
            spec=dict(fields["spec_json"]),
        )


@dataclass(frozen=True, slots=True)
class WheelhouseRequestResult:
    """构建请求结果：构建记录、事件 id 与是否新请求。"""

    build: WheelhouseBuildRecord
    event_id: str
    requested: bool


@dataclass(frozen=True, slots=True)
class WheelhouseClaim:
    """构建认领结果：构建记录与是否成功认领。"""

    build: WheelhouseBuildRecord | None
    claimed: bool


def _release_preheat(transaction, build):
    if not build.wheelhouse_object_key.startswith("preheat:"):
        return
    job_id = build.wheelhouse_object_key[8:]
    transaction.repository("JobOutboxEvent").create(CreateRecord({
        "aggregate_id": build.id, "project_id": build.project_id,
        "event_type": "training.env.preheat.release",
        "payload_json": {"job_id": job_id, "build_id": build.id},
        "published": False,
    }), idempotency_key=f"preheat-release:{build.id}:{job_id}")


def retire_dependencies(transaction, version_ids):
    if not version_ids:
        return
    builds = transaction.repository("EnvWheelhouseBuild")
    for start in range(0, len(version_ids), 100):
        page = builds.list(DataQuery(
            filters=(DataFilter("env_preset_version_id", "in", tuple(version_ids[start:start+100])),),
            select=_BUILD_FIELDS, page_size=500,
        ))
        if page.total != len(page.records):
            raise Conflict("环境依赖记录超出单次删除范围")
        for row in page.records:
            build = WheelhouseBuildRecord.from_dto(row)
            if build.status in {"pending", "building"} or build.wheelhouse_object_key.startswith("preheat:"):
                builds.update(RecordKey(build.id), UpdateRecord({
                    "status": "failed", "error_message": "环境版本已删除", "wheelhouse_object_key": "",
                }), expected_version=build.version, select=_BUILD_FIELDS)
                _release_preheat(transaction, build)


class WheelhouseRepository:
    """wheelhouse 构建仓储：请求、认领、完成、失败与状态聚合。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存 DataClient 句柄。"""
        self.__data = data

    def env_version(self, version_id: str) -> WheelhouseEnvRecord | None:
        """按主键读取环境预设版本记录；不存在返回 None。"""
        value = self.__data.repository("EnvPresetVersion").get(
            key=RecordKey(version_id), select=_ENV_FIELDS,
        )
        return None if value is None else WheelhouseEnvRecord.from_dto(value)

    @staticmethod
    def _get(repository, build_id: str) -> WheelhouseBuildRecord | None:
        """按主键读取构建记录；不存在返回 None。"""
        value = repository.get(key=RecordKey(build_id), select=_BUILD_FIELDS)
        return None if value is None else WheelhouseBuildRecord.from_dto(value)

    def get(self, build_id: str) -> WheelhouseBuildRecord | None:
        """按主键读取构建记录；不存在返回 None。"""
        return self._get(self.__data.repository("EnvWheelhouseBuild"), build_id)

    def list_for_version(
        self, version_id: str, *, status: str | None = None, newest_field: str = "created_at",
    ) -> tuple[WheelhouseBuildRecord, ...]:
        """列出环境版本的构建记录，可选按状态过滤，按指定字段倒序。"""
        filters = [DataFilter("env_preset_version_id", "eq", version_id)]
        if status is not None:
            filters.append(DataFilter("status", "eq", status))
        result = self.__data.repository("EnvWheelhouseBuild").list(DataQuery(
            filters=tuple(filters),
            ordering=(DataSort(newest_field, "desc"), DataSort("id", "desc")),
            page_size=500, select=_BUILD_FIELDS,
        ))
        if result.total > 500 or result.total != len(result.records):
            raise Conflict("单个环境版本的 wheelhouse 记录超过上限")
        return tuple(WheelhouseBuildRecord.from_dto(item) for item in result.records)

    def latest_status_by_version(
        self, version_ids: Sequence[str],
    ) -> dict[str, str]:
        """按环境版本批量读取最新一条构建记录状态，用于列表状态聚合。

        与详情接口 ``get_wheelhouse_for_version`` 采用同一排序口径
        （created_at 降序、id 降序），保证列表状态与版本详情展示一致。

        Args:
            version_ids: 环境预设版本 ID 序列。

        Returns:
            键为环境版本 ID、值为最新构建记录状态的映射。
        """
        ids = tuple(dict.fromkeys(str(item) for item in version_ids if str(item)))
        if not ids:
            return {}
        target = self.__data.repository("EnvWheelhouseBuild")
        latest: dict[str, str] = {}
        for start in range(0, len(ids), 200):
            batch = ids[start:start + 200]
            page = 1
            scanned = 0
            while True:
                result = target.list(DataQuery(
                    filters=(DataFilter("env_preset_version_id", "in", batch),),
                    ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                    page=page, page_size=500, select=("env_preset_version_id", "status"),
                ))
                scanned += len(result.records)
                if scanned > 20000:
                    raise Conflict("环境版本 wheelhouse 记录数超过安全上限")
                for item in result.records:
                    version_id = str(item.fields["env_preset_version_id"])
                    if version_id not in batch:
                        raise ValueError("环境版本 wheelhouse 聚合数据无效")
                    latest.setdefault(version_id, str(item.fields["status"]))
                if page * 500 >= result.total or all(version_id in latest for version_id in batch):
                    break
                page += 1
        return latest

    @staticmethod
    def _find(repository, version_id: str, cache_key: str) -> WheelhouseBuildRecord | None:
        """按环境版本与缓存键查找构建记录；不存在返回 None。"""
        result = repository.list(DataQuery(
            filters=(
                DataFilter("env_preset_version_id", "eq", version_id),
                DataFilter("cache_key", "eq", cache_key),
            ), page_size=1, select=_BUILD_FIELDS,
        ))
        return WheelhouseBuildRecord.from_dto(result.records[0]) if result.records else None

    def request(
        self, env: WheelhouseEnvRecord, *, cache_key: str, requirements_key: str,
        requirements_sha: str, python_version: str, platform: str, architecture: str,
        cuda_version: str, actor_user_id: int, force: bool, now: datetime,
    ) -> WheelhouseRequestResult:
        """请求 wheelhouse 构建：复用未过期记录或重置为 pending，并写请求事件。"""
        with self.__data.transaction() as transaction:
            builds = transaction.repository("EnvWheelhouseBuild")
            existing = self._find(builds, env.id, cache_key)
            stale = bool(
                existing and existing.status == "building"
                and existing.updated_at <= now
            )
            if existing and not force and not stale and existing.status in {
                "pending", "building", "ready",
            }:
                return WheelhouseRequestResult(existing, "", False)
            values = {
                "env_preset_version_id": env.id, "preset_id": env.preset_id,
                "project_id": env.project_id, "status": "pending", "cache_key": cache_key,
                "python_version": python_version, "platform": platform,
                "architecture": architecture, "cuda_version": cuda_version,
                "requirements_object_key": requirements_key,
                "requirements_sha256": requirements_sha, "wheelhouse_object_key": "",
                "wheelhouse_sha256": "", "wheel_count": 0, "size_bytes": 0,
                "build_task_id": "", "error_message": "", "created_by_id": actor_user_id,
            }
            if existing is None:
                value = builds.create(
                    CreateRecord(values), idempotency_key=f"wheelhouse:{env.id}:{cache_key}",
                    select=_BUILD_FIELDS,
                )
                build = WheelhouseBuildRecord.from_dto(value)
                requested = bool(value.created)
            else:
                value = builds.update(
                    RecordKey(existing.id), UpdateRecord({
                        key: values[key] for key in (
                            "status", "requirements_object_key", "requirements_sha256",
                            "wheelhouse_object_key", "wheelhouse_sha256", "wheel_count",
                            "size_bytes", "build_task_id", "error_message", "created_by_id",
                        )
                    }), expected_version=existing.version, select=_BUILD_FIELDS,
                )
                build = WheelhouseBuildRecord.from_dto(value)
                requested = True
            if not requested:
                return WheelhouseRequestResult(build, "", False)
            if existing is not None:
                _release_preheat(transaction, existing)
            event = transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": build.id, "project_id": env.project_id,
                "event_type": "training.env.wheelhouse.requested",
                "payload_json": {
                    "build_id": build.id, "env_preset_version_id": env.id,
                    "project_id": env.project_id, "cache_key": cache_key,
                    "requirements_sha256": requirements_sha,
                    "created_by_id": actor_user_id,
                }, "published": False,
            }), idempotency_key=f"wheelhouse-request:{build.id}:{build.version}")
            return WheelhouseRequestResult(build, str(event.key.id), True)

    def latest_request_event_id(self, build_id: str) -> str:
        """读取构建最新一次请求事件 id；无事件（历史数据）返回 legacy。"""
        result = self.__data.repository("JobOutboxEvent").list(DataQuery(
            filters=(
                DataFilter("aggregate_id", "eq", build_id),
                DataFilter("event_type", "eq", "training.env.wheelhouse.requested"),
            ), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page_size=1, select=("event_type",),
        ))
        return str(result.records[0].key.id) if result.records else "legacy"

    def set_task_id(self, build: WheelhouseBuildRecord, task_id: str) -> WheelhouseBuildRecord:
        """以 CAS 把构建任务 id 写入构建记录。"""
        value = self.__data.repository("EnvWheelhouseBuild").update(
            RecordKey(build.id), UpdateRecord({"build_task_id": task_id}),
            expected_version=build.version, select=_BUILD_FIELDS,
        )
        return WheelhouseBuildRecord.from_dto(value)

    def claim(self, build_id: str, *, stale_before: datetime) -> WheelhouseClaim:
        """认领待构建记录：ready 或新鲜 building 不认领，pending/超时 building 认领。"""
        with self.__data.transaction() as transaction:
            builds = transaction.repository("EnvWheelhouseBuild")
            build = self._get(builds, build_id)
            if build is None:
                return WheelhouseClaim(None, False)
            if build.status == "ready" and build.wheelhouse_object_key:
                return WheelhouseClaim(build, False)
            if build.status == "building" and build.updated_at > stale_before:
                return WheelhouseClaim(build, False)
            if build.status not in {"pending", "building"}:
                return WheelhouseClaim(build, False)
            value = builds.update(
                RecordKey(build.id), UpdateRecord({"status": "building", "error_message": ""}),
                expected_version=build.version, select=_BUILD_FIELDS,
            )
            return WheelhouseClaim(WheelhouseBuildRecord.from_dto(value), True)

    def bind_preheat(self, build: WheelhouseBuildRecord, key: str) -> WheelhouseBuildRecord:
        value = self.__data.repository("EnvWheelhouseBuild").update(
            RecordKey(build.id), UpdateRecord({"wheelhouse_object_key": key}),
            expected_version=build.version, select=_BUILD_FIELDS,
        )
        return WheelhouseBuildRecord.from_dto(value)

    def complete(
        self, build: WheelhouseBuildRecord, *, object_key: str, digest: str,
        wheel_count: int, size_bytes: int,
    ) -> WheelhouseBuildRecord:
        """以 CAS 标记构建完成为 ready，并写入产物信息与就绪事件。"""
        with self.__data.transaction() as transaction:
            builds = transaction.repository("EnvWheelhouseBuild")
            current = self._get(builds, build.id)
            if current is None:
                raise NotFound("wheelhouse 构建不存在")
            if current.version != build.version or current.status != "building":
                raise OptimisticLockConflict(expected=build.version, actual=current.version)
            value = builds.update(
                RecordKey(build.id), UpdateRecord({
                    "status": "ready", "wheelhouse_object_key": object_key,
                    "wheelhouse_sha256": digest, "wheel_count": wheel_count,
                    "size_bytes": size_bytes, "error_message": "",
                }), expected_version=current.version, select=_BUILD_FIELDS,
            )
            updated = WheelhouseBuildRecord.from_dto(value)
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": updated.id, "project_id": updated.project_id,
                "event_type": "training.env.wheelhouse.ready",
                "payload_json": {
                    "build_id": updated.id,
                    "env_preset_version_id": updated.env_preset_version_id,
                    "project_id": updated.project_id, "cache_key": updated.cache_key,
                    "wheelhouse_object_key": object_key, "wheelhouse_sha256": digest,
                    "wheel_count": wheel_count, "size_bytes": size_bytes,
                }, "published": False,
                }), idempotency_key=f"wheelhouse-ready:{updated.id}:{updated.version}")
            return updated

    def fail(self, build_id: str, *, message: str, expected_version: int | None = None) -> WheelhouseBuildRecord | None:
        """标记构建失败为 failed 并写失败事件；ready 或不存在时不修改。"""
        with self.__data.transaction() as transaction:
            builds = transaction.repository("EnvWheelhouseBuild")
            current = self._get(builds, build_id)
            if current is None:
                return None
            if current.status == "ready" or (expected_version is not None and current.version != expected_version):
                return current
            value = builds.update(
                RecordKey(current.id), UpdateRecord({
                    "status": "failed", "error_message": str(message or "")[:4000],
                }), expected_version=current.version, select=_BUILD_FIELDS,
            )
            updated = WheelhouseBuildRecord.from_dto(value)
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": updated.id, "project_id": updated.project_id,
                "event_type": "training.env.wheelhouse.failed",
                "payload_json": {
                    "build_id": updated.id,
                    "env_preset_version_id": updated.env_preset_version_id,
                    "project_id": updated.project_id, "cache_key": updated.cache_key,
                    "error_message": updated.error_message[:1000],
                }, "published": False,
            }), idempotency_key=f"wheelhouse-failed:{updated.id}:{updated.version}")
            return updated


__all__ = (
    "WheelhouseBuildRecord", "WheelhouseClaim", "WheelhouseEnvRecord", "WheelhouseRepository",
    "WheelhouseRequestResult",
)
