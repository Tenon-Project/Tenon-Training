"""代码镜像（CodeSnapshot）物化 Worker 的声明式状态机。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from src.plugin_sdk.data import (
    DataClient, DataFilter, DataQuery, PageDTO, RecordDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import NotFound, ValidationError


_SNAPSHOT_FIELDS = frozenset({
    "project_id", "repository_id", "upload_package_id", "source_kind", "credential_ref",
    "ref", "status", "error_message", "commit_sha", "content_hash", "object_key",
    "size_bytes", "branch", "updated_at", "version",
})
_REPOSITORY_FIELDS = frozenset({
    "project_id", "url", "credential_ref", "default_branch", "status", "external_id",
})
_UPLOAD_FIELDS = frozenset({
    "project_id", "object_key", "content_hash", "size_bytes", "status", "version",
})


def _record(value: object, fields: frozenset[str], *, label: str, versioned: bool) -> RecordDTO:
    """校验记录字段集与（可选的）并发版本一致性。

    Raises:
        ValueError: 记录类型、字段集不符或并发版本不一致。
    """
    if type(value) is not RecordDTO or value.relations or set(value.fields) != fields:
        raise ValueError(f"{label} Host 返回字段无效")
    if versioned and (
        type(value.version) is not int or value.fields["version"] != value.version
    ):
        raise ValueError(f"{label} Host 并发版本无效")
    return value


def _one(page: object, *, label: str) -> RecordDTO | None:
    """把分页响应收敛为至多一条记录。

    Raises:
        ValueError: 响应类型、总数或记录数不一致。
    """
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _timestamp(value: object, *, field: str) -> datetime:
    """把时间取值解析为带时区的 datetime。

    Raises:
        ValueError: 无法解析或缺少时区信息。
    """
    parsed = value if type(value) is datetime else parse_datetime_value(value)
    if type(parsed) is not datetime or parsed.tzinfo is None:
        raise ValueError(f"{field} 无效")
    return parsed


@dataclass(frozen=True, slots=True)
class CodeSnapshotClaim:
    """一次代码镜像物化声明的结果。

    Attributes:
        snapshot_id: 镜像 ID。
        project_id: 所属项目 ID。
        source_kind: 来源类型，git 或 upload。
        repository_url: Git 仓库地址，非 Git 来源为空。
        ref: 引用名。
        credential_ref: 凭据引用。
        credential_ephemeral: 凭据是否为临时下发。
        upload_package_id: 上传包 ID，Git 来源为空。
        upload_object_key: 上传包对象键。
        upload_content_hash: 上传包内容哈希。
        upload_size_bytes: 上传包字节数。
        version: 镜像乐观锁版本号。
        status: 声明后的镜像状态。
        reused: 是否复用了已就绪或仍在执行的镜像。
        repository_managed: 仓库是否为平台托管仓库。
    """

    snapshot_id: str
    project_id: str
    source_kind: str
    repository_url: str
    ref: str
    credential_ref: str
    credential_ephemeral: bool
    upload_package_id: str
    upload_object_key: str
    upload_content_hash: str
    upload_size_bytes: int
    version: int
    status: str
    reused: bool
    repository_managed: bool = False


@dataclass(frozen=True, slots=True)
class CodeSnapshotResult:
    """镜像状态推进的结论。

    Attributes:
        snapshot_id: 镜像 ID。
        status: 推进后的镜像状态。
        reused: 是否复用了已有结论。
        superseded: 声明是否已被替换而放弃推进。
        object_key: 已就绪镜像的对象键。
    """

    snapshot_id: str
    status: str
    reused: bool
    superseded: bool
    object_key: str = ''


class CodeSnapshotMaterializationRepository:
    """代码镜像物化仓储：声明领取、完成、失败与上传包过期。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _snapshot(repository, snapshot_id: str) -> RecordDTO:
        """按主键读取镜像记录。

        Raises:
            NotFound: 镜像不存在。
            ValueError: 字段集或并发版本不符。
        """
        value = repository.get(key=RecordKey(snapshot_id), select=tuple(sorted(_SNAPSHOT_FIELDS)))
        if value is None:
            raise NotFound("代码镜像不存在")
        return _record(value, _SNAPSHOT_FIELDS, label="CodeSnapshot materialization", versioned=True)

    def claim(self, snapshot_id: str, *, now: datetime, claim_timeout: timedelta) -> CodeSnapshotClaim:
        """领取镜像物化任务：解析来源、复验归属并把镜像置为 running。

        上传来源会同时把上传包推进到 verifying；超时未完成的 running 镜像
        视为被占用，不再重复领取。

        Args:
            snapshot_id: 镜像 ID。
            now: 当前时间，必须带时区。
            claim_timeout: 声明有效期，介于 1 分钟到 1 小时之间。

        Returns:
            镜像物化声明结果。

        Raises:
            NotFound: 镜像不存在。
            ValidationError: 参数非法，或来源、仓库、上传包不可用。
        """
        if type(snapshot_id) is not str or not snapshot_id or len(snapshot_id) > 64:
            raise ValidationError("snapshot_id 无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("now 必须包含时区")
        if type(claim_timeout) is not timedelta or not timedelta(minutes=1) <= claim_timeout <= timedelta(hours=1):
            raise ValidationError("claim_timeout 必须在 1 分钟到 1 小时")
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            snapshot = self._snapshot(snapshots, snapshot_id)
            fields = snapshot.fields
            status = str(fields["status"])
            if status == "ready":
                return self._claim(snapshot, status="ready", reused=True)
            if status == "running":
                updated_at = _timestamp(fields["updated_at"], field="CodeSnapshot.updated_at")
                if updated_at > now - claim_timeout:
                    return self._claim(snapshot, status="busy", reused=True)

            source_kind = str(fields["source_kind"])
            repository_url = ""
            repository_managed = False
            ref = str(fields["ref"] or "")
            credential_ref = str(fields["credential_ref"] or "")
            credential_ephemeral = bool(credential_ref)
            upload_id = str(fields["upload_package_id"] or "")
            upload_object_key = ""
            upload_hash = ""
            upload_size = 0
            if source_kind == "git":
                repository_id = str(fields["repository_id"] or "")
                if not repository_id:
                    raise ValidationError("Git 快照缺少仓库绑定")
                repositories = transaction.repository("CodeRepository")
                repository = _one(repositories.list(DataQuery(
                    filters=(DataFilter("id", "eq", repository_id),), page_size=1,
                    select=tuple(sorted(_REPOSITORY_FIELDS)),
                )), label="CodeRepository materialization")
                if repository is None:
                    raise ValidationError("代码仓库不存在")
                repository = _record(
                    repository, _REPOSITORY_FIELDS, label="CodeRepository materialization", versioned=False,
                )
                if str(repository.fields["project_id"]) != str(fields["project_id"]):
                    raise ValidationError("代码仓库不属于快照项目")
                if repository.fields["status"] != "active":
                    raise ValidationError("代码仓库已停用")
                external_id = repository.fields['external_id']
                if external_id is not None:
                    try:
                        if type(external_id) is not str or str(UUID(external_id)) != external_id:
                            raise ValueError
                    except (ValueError, TypeError, AttributeError) as error:
                        raise ValidationError('托管代码仓库标识无效') from error
                    repository_managed = True
                repository_url = str(repository.fields["url"] or "")
                ref = ref or str(repository.fields["default_branch"] or "")
                credential_ref = credential_ref or str(repository.fields["credential_ref"] or "")
            elif source_kind == "upload":
                if not upload_id:
                    raise ValidationError("上传快照缺少上传包")
                uploads = transaction.repository("CodeUploadPackage")
                upload = uploads.get(key=RecordKey(upload_id), select=tuple(sorted(_UPLOAD_FIELDS)))
                if upload is None:
                    raise ValidationError("代码上传包不存在")
                upload = _record(upload, _UPLOAD_FIELDS, label="CodeUploadPackage materialization", versioned=True)
                if str(upload.fields["project_id"]) != str(fields["project_id"]):
                    raise ValidationError("代码上传包不属于快照项目")
                if upload.fields["status"] not in {"verifying", "ready"}:
                    raise ValidationError("代码上传包状态不可校验")
                updated_upload = uploads.update(
                    RecordKey(upload_id), UpdateRecord({"status": "verifying"}),
                    expected_version=upload.version, select=tuple(sorted(_UPLOAD_FIELDS)),
                )
                _record(updated_upload, _UPLOAD_FIELDS, label="CodeUploadPackage claim", versioned=True)
                upload_object_key = str(upload.fields["object_key"] or "")
                upload_hash = str(upload.fields["content_hash"] or "").lower()
                upload_size = int(upload.fields["size_bytes"] or 0)
            else:
                raise ValidationError("未知代码镜像来源")

            updated = snapshots.update(
                RecordKey(snapshot_id), UpdateRecord({"status": "running", "error_message": ""}),
                expected_version=snapshot.version, select=tuple(sorted(_SNAPSHOT_FIELDS)),
            )
            updated = _record(updated, _SNAPSHOT_FIELDS, label="CodeSnapshot claim", versioned=True)
            return CodeSnapshotClaim(
                snapshot_id=snapshot_id, project_id=str(fields["project_id"]),
                source_kind=source_kind, repository_url=repository_url, ref=ref,
                credential_ref=credential_ref, upload_package_id=upload_id,
                credential_ephemeral=credential_ephemeral,
                upload_object_key=upload_object_key, upload_content_hash=upload_hash,
                upload_size_bytes=upload_size, version=updated.version, status="running", reused=False,
                repository_managed=repository_managed,
            )

    @staticmethod
    def _claim(snapshot: RecordDTO, *, status: str, reused: bool) -> CodeSnapshotClaim:
        """由既有镜像记录构造复用型声明，不解析来源细节。"""
        fields = snapshot.fields
        return CodeSnapshotClaim(
            snapshot_id=str(snapshot.key.id), project_id=str(fields["project_id"]),
            source_kind=str(fields["source_kind"]), repository_url="", ref=str(fields["ref"] or ""),
            credential_ref=str(fields["credential_ref"] or ""),
            credential_ephemeral=bool(fields["credential_ref"]),
            upload_package_id=str(fields["upload_package_id"] or ""), upload_object_key="",
            upload_content_hash=str(fields["content_hash"] or ""),
            upload_size_bytes=int(fields["size_bytes"] or 0), version=snapshot.version,
            status=status, reused=reused,
        )

    def complete(
        self, claim: CodeSnapshotClaim, *, commit_sha: str, content_hash: str,
        object_key: str, size_bytes: int, branch: str,
        commit_subject: str = '', commit_author: str = '', committed_at: str = '',
    ) -> CodeSnapshotResult:
        """提交物化结果：写入提交信息与对象键，并把镜像置为 ready。

        上传来源会同步把上传包置为 ready。

        Args:
            claim: 镜像物化声明。
            commit_sha: 提交 SHA。
            content_hash: 归档内容哈希。
            object_key: 归档对象键。
            size_bytes: 归档字节数。
            branch: 分支名。
            commit_subject: 提交标题。
            commit_author: 提交作者。
            committed_at: 提交时间 ISO 文本。

        Returns:
            镜像状态结论；镜像已 ready 或声明被替换时返回相应标记。

        Raises:
            NotFound: 镜像或上传包不存在。
            ValueError: 字段集或并发版本不符。
        """
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            current = self._snapshot(snapshots, claim.snapshot_id)
            if current.fields["status"] == "ready":
                return CodeSnapshotResult(claim.snapshot_id, "ready", True,
                    current.fields["object_key"] != object_key, str(current.fields["object_key"]))
            if current.version != claim.version or current.fields["status"] != "running":
                return CodeSnapshotResult(claim.snapshot_id, str(current.fields["status"]), False, True)
            snapshots.update(
                RecordKey(claim.snapshot_id), UpdateRecord({
                    "commit_sha": commit_sha, "content_hash": content_hash, "object_key": object_key,
                    "size_bytes": size_bytes, "branch": branch, "status": "ready", "error_message": "",
                    "commit_subject": commit_subject, "commit_author": commit_author,
                    "committed_at": datetime.fromisoformat(committed_at) if committed_at else None,
                }), expected_version=claim.version, select=tuple(sorted(_SNAPSHOT_FIELDS)),
            )
            if claim.upload_package_id:
                uploads = transaction.repository("CodeUploadPackage")
                upload = uploads.get(
                    key=RecordKey(claim.upload_package_id), select=tuple(sorted(_UPLOAD_FIELDS)),
                )
                if upload is None:
                    raise ValidationError("代码上传包不存在")
                upload = _record(upload, _UPLOAD_FIELDS, label="CodeUploadPackage complete", versioned=True)
                uploads.update(
                    RecordKey(upload.key.id), UpdateRecord({
                        "status": "ready", "content_hash": content_hash,
                    }),
                    expected_version=upload.version, select=tuple(sorted(_UPLOAD_FIELDS)),
                )
            return CodeSnapshotResult(claim.snapshot_id, "ready", False, False, object_key)

    def fail(self, claim: CodeSnapshotClaim, *, error_message: str, produced_object_key: str = '') -> CodeSnapshotResult:
        """把声明中的镜像标记为 failed，并连带把未就绪的上传包置为 failed。

        Args:
            claim: 镜像物化声明。
            error_message: 错误信息，截断到 500 字符。
            produced_object_key: 本次已产生的对象键，用于判断结论是否被替换。

        Returns:
            镜像状态结论。

        Raises:
            NotFound: 镜像不存在。
            ValueError: 字段集或并发版本不符。
        """
        safe = str(error_message or "")[:500]
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            current = self._snapshot(snapshots, claim.snapshot_id)
            if current.fields["status"] == "ready":
                return CodeSnapshotResult(claim.snapshot_id, "ready", True,
                    current.fields["object_key"] != produced_object_key, str(current.fields["object_key"]))
            if current.version != claim.version or current.fields["status"] != "running":
                return CodeSnapshotResult(claim.snapshot_id, str(current.fields["status"]), False, True)
            snapshots.update(
                RecordKey(claim.snapshot_id), UpdateRecord({"status": "failed", "error_message": safe}),
                expected_version=claim.version, select=tuple(sorted(_SNAPSHOT_FIELDS)),
            )
            if claim.upload_package_id:
                uploads = transaction.repository("CodeUploadPackage")
                upload = uploads.get(
                    key=RecordKey(claim.upload_package_id), select=tuple(sorted(_UPLOAD_FIELDS)),
                )
                if upload is not None:
                    upload = _record(upload, _UPLOAD_FIELDS, label="CodeUploadPackage fail", versioned=True)
                    if upload.fields["status"] != "ready":
                        uploads.update(
                            RecordKey(upload.key.id), UpdateRecord({"status": "failed"}),
                            expected_version=upload.version, select=tuple(sorted(_UPLOAD_FIELDS)),
                        )
            return CodeSnapshotResult(claim.snapshot_id, "failed", False, False)

    def mark_invalid(self, snapshot_id: str, *, error_message: str) -> CodeSnapshotResult:
        """把镜像直接标记为 failed，用于来源校验不通过的场景。

        Args:
            snapshot_id: 镜像 ID。
            error_message: 错误信息，截断到 500 字符。

        Returns:
            镜像状态结论；镜像已 ready 时复用原结论。

        Raises:
            NotFound: 镜像不存在。
            ValueError: 字段集或并发版本不符。
        """
        safe = str(error_message or "")[:500]
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            current = self._snapshot(snapshots, snapshot_id)
            if current.fields["status"] == "ready":
                return CodeSnapshotResult(snapshot_id, "ready", True, False)
            snapshots.update(
                RecordKey(snapshot_id), UpdateRecord({"status": "failed", "error_message": safe}),
                expected_version=current.version, select=tuple(sorted(_SNAPSHOT_FIELDS)),
            )
            return CodeSnapshotResult(snapshot_id, "failed", False, False)

    def expire_failed_upload(self, claim: CodeSnapshotClaim) -> None:
        """把仍处于 failed 的上传包推进为 expired，释放其重试资格。"""
        if not claim.upload_package_id:
            return
        with self.__data.transaction() as transaction:
            uploads = transaction.repository("CodeUploadPackage")
            upload = uploads.get(
                key=RecordKey(claim.upload_package_id), select=tuple(sorted(_UPLOAD_FIELDS)),
            )
            if upload is None:
                return
            upload = _record(upload, _UPLOAD_FIELDS, label="CodeUploadPackage expire", versioned=True)
            if upload.fields["status"] == "failed":
                uploads.update(
                    RecordKey(upload.key.id), UpdateRecord({"status": "expired"}),
                    expected_version=upload.version, select=tuple(sorted(_UPLOAD_FIELDS)),
                )


__all__ = (
    "CodeSnapshotClaim", "CodeSnapshotMaterializationRepository", "CodeSnapshotResult",
)
