"""代码交付声明式仓储：托管仓库、代码镜像与上传包的持久化访问层。"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, PageDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from .project_access import ProjectAccessRepository


_BOOTSTRAP_RETRY_DELAYS = (timedelta(minutes=10), timedelta(hours=1), timedelta(hours=6))


_REPOSITORY_FIELDS = (
    "external_id", "project_id", "url", "web_url", "credential_ref", "default_branch",
    "webhook_secret_ref", "status", "created_by_id", "created_at", "updated_at",
    "version", "idempotency_key",
)
_SNAPSHOT_FIELDS = (
    "project_id", "repository_id", "upload_package_id", "source_kind", "credential_ref",
    "ref", "status", "error_message", "commit_sha", "content_hash", "object_key",
    "commit_subject", "commit_author", "committed_at",
    "size_bytes", "branch", "archive_format", "created_by_id", "created_at", "updated_at",
    "commit_id", "branch_name",
    "version", "idempotency_key",
)
_UPLOAD_FIELDS = (
    "project_id", "upload_id", "object_key", "content_hash", "size_bytes",
    "source_filename", "archive_format", "status", "created_by_id", "created_at",
    "updated_at", "version", "idempotency_key",
)
_SECRET_FIELDS = (
    "project_id", "name", "host_secret_ref", "revoked_at", "version",
)
_GATE_FIELDS = ("scope_key", "touched_at", "version", "idempotency_key")


class CodeUploadLimitError(PluginConflictError):
    """稳定上传配额（而非 CAS 竞争）拒绝准入时抛出。"""


def _key(prefix: str, *values: object) -> str:
    """由前缀与取值序列派生稳定的幂等键（SHA-256 摘要拼接）。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value):
    """把 ISO 时间字符串或 datetime 统一转换为 datetime；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields, *, ordering=()):
    """按过滤条件读取单条记录；无命中时返回 None。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1, select=fields,
    ))
    return page.records[0] if page.records else None


def _all(repository, *, filters=(), ordering=(), fields=(), max_rows=10_000):
    """分页读取全部记录直至取满或达到 max_rows；超限时抛出 ValueError。"""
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
            raise ValueError(f"声明式代码交付读取超过上限 {max_rows}")
        page_no += 1


@dataclass(frozen=True, slots=True)
class CodeRepositoryRecord:
    """托管仓库记录（代码仓库表行的不可变视图）。"""

    id: str
    external_id: str | None
    project_id: str
    url: str
    credential_ref: str
    default_branch: str
    webhook_secret_ref: str
    status: str
    created_by_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int
    web_url: str = ''

    @property
    def public_id(self) -> str:
        """对外公开标识：优先外部托管 ID，否则回退内部主键。"""
        return self.external_id or self.id

    @classmethod
    def from_dto(cls, value):
        """由声明式 DTO 构造托管仓库记录。"""
        f = value.fields
        return cls(
            str(value.key.id), None if f["external_id"] in (None, "") else str(f["external_id"]),
            str(f["project_id"]), str(f["url"]), str(f["credential_ref"] or ""),
            str(f["default_branch"] or "main"), str(f["webhook_secret_ref"] or ""),
            str(f["status"]), int(f["created_by_id"]), _time(f["created_at"]),
            _time(f["updated_at"]), value.version, str(f["web_url"] or ''),
        )


@dataclass(frozen=True, slots=True)
class CodeSnapshotRecord:
    """代码镜像记录（快照表行的不可变视图）。"""

    id: str
    project_id: str
    repository_id: str | None
    upload_package_id: str | None
    source_kind: str
    credential_ref: str
    ref: str
    status: str
    error_message: str
    commit_sha: str
    content_hash: str
    object_key: str
    size_bytes: int
    branch: str
    archive_format: str
    created_by_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int
    commit_subject: str
    commit_author: str
    committed_at: datetime | None

    @classmethod
    def from_dto(cls, value):
        """由声明式 DTO 构造代码镜像记录。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["project_id"]),
            None if f["repository_id"] in (None, "") else str(f["repository_id"]),
            None if f["upload_package_id"] in (None, "") else str(f["upload_package_id"]),
            str(f["source_kind"]), str(f["credential_ref"] or ""), str(f["ref"] or ""),
            str(f["status"]), str(f["error_message"] or ""), str(f["commit_sha"] or ""),
            str(f["content_hash"] or ""), str(f["object_key"] or ""), int(f["size_bytes"] or 0),
            str(f["branch"] or ""), str(f["archive_format"] or "tar.gz"),
            int(f["created_by_id"]), _time(f["created_at"]), _time(f["updated_at"]), value.version,
            str(f["commit_subject"] or ''), str(f["commit_author"] or ''), _time(f["committed_at"]),
        )


@dataclass(frozen=True, slots=True)
class CodeUploadRecord:
    """代码上传包记录（上传包表行的不可变视图）。"""

    id: str
    project_id: str
    upload_id: str
    object_key: str
    content_hash: str
    size_bytes: int
    source_filename: str
    archive_format: str
    status: str
    created_by_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """由声明式 DTO 构造代码上传包记录。"""
        f = value.fields
        return cls(
            str(value.key.id), str(f["project_id"]), str(f["upload_id"]), str(f["object_key"]),
            str(f["content_hash"]), int(f["size_bytes"]), str(f["source_filename"]),
            str(f["archive_format"]), str(f["status"]), int(f["created_by_id"]),
            _time(f["created_at"]), _time(f["updated_at"]), value.version,
        )


class CodeDeliveryRepository:
    """代码交付声明式仓储：托管仓库、代码镜像、上传包与准入配额的持久化入口。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """绑定宿主声明式数据网关。"""
        self.__data = data

    def project_exists(self, project_id: str) -> bool:
        """判断项目是否存在。"""
        page = self.__data.repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", project_id),), page_size=1, select=("id",),
        ))
        return bool(page.records)

    def repository_by_internal(self, repository_id: str) -> CodeRepositoryRecord | None:
        """按内部主键读取托管仓库记录。"""
        value = self.__data.repository("CodeRepository").get(
            key=RecordKey(repository_id), select=_REPOSITORY_FIELDS,
        )
        return None if value is None else CodeRepositoryRecord.from_dto(value)

    def repository(self, public_id: str) -> CodeRepositoryRecord | None:
        """按公开标识读取托管仓库；未命中时回退内部主键查询。"""
        value = _one(
            self.__data.repository("CodeRepository"),
            (DataFilter("external_id", "eq", public_id),), _REPOSITORY_FIELDS,
        )
        if value is not None:
            return CodeRepositoryRecord.from_dto(value)
        return self.repository_by_internal(public_id)

    def editor_candidates(self, project_id: str, public_id: str | None) -> tuple[tuple[CodeRepositoryRecord, ...], int]:
        """读取编辑器可用的活跃仓库候选并校验候选作用域。

        Args:
            project_id: 项目 ID。
            public_id: 限定的公开标识；None 时返回该项目全部候选。

        Returns:
            候选记录元组与命中总数。

        Raises:
            ValueError: 分页结构异常或候选越出项目/状态/标识约束。
        """
        filters = [DataFilter('project_id', 'eq', project_id), DataFilter('status', 'eq', 'active'),
            DataFilter('external_id', 'is_null', False)]
        if public_id is not None:
            filters.append(DataFilter('external_id', 'eq', public_id))
        page = self.__data.repository('CodeRepository').list(DataQuery(filters=tuple(filters),
            ordering=(DataSort('id'),), select=_REPOSITORY_FIELDS, page_size=2))
        if type(page) is not PageDTO or type(page.total) is not int or page.total < 0 or len(page.records) != min(page.total, 2):
            raise ValueError('editor repository candidates are invalid')
        records = tuple(CodeRepositoryRecord.from_dto(row) for row in page.records)
        if any(row.project_id != project_id or row.status != 'active' or row.external_id is None or public_id is not None and row.external_id != public_id for row in records):
            raise ValueError('editor repository candidate scope is invalid')
        return records, page.total

    def repair_editor_web_url(self, expected: CodeRepositoryRecord, web_url: str) -> CodeRepositoryRecord:
        """在项目删除围栏下补全指定活跃绑定的缺失地址；绑定已变化时抛出 Conflict。"""
        from ..exceptions import Conflict
        from ..services.job_deletion import touch_project_scope
        from ..services.project_deletion_saga import fence_repository_attachment

        with self.__data.transaction() as tx:
            touch_project_scope(tx, project_id=expected.project_id)
            fence_repository_attachment(tx, expected.project_id, expected.url, web_url)
            repositories = tx.repository("CodeRepository")
            row = repositories.get(key=RecordKey(expected.id), select=_REPOSITORY_FIELDS)
            current = CodeRepositoryRecord.from_dto(row) if row is not None else None
            if (current is None or current.external_id != expected.external_id
                    or current.project_id != expected.project_id or current.status != "active"
                    or current.url != expected.url or current.default_branch != expected.default_branch):
                raise Conflict(code="training.repository.operation_changed")
            if current.web_url == web_url:
                return current
            if current.web_url or current.version != expected.version:
                raise Conflict(code="training.repository.operation_changed")
            try:
                updated = repositories.update(
                    RecordKey(current.id), UpdateRecord({"web_url": web_url}),
                    expected_version=current.version, select=_REPOSITORY_FIELDS,
                )
            except PluginConflictError as error:
                raise Conflict(code="training.repository.operation_changed") from error
            return CodeRepositoryRecord.from_dto(updated)

    def repositories(self, project_id: str):
        """读取项目全部托管仓库（按创建时间与主键倒序）。"""
        values = _all(
            self.__data.repository("CodeRepository"),
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_REPOSITORY_FIELDS,
        )
        return tuple(CodeRepositoryRecord.from_dto(value) for value in values)

    def repository_public_ids(self, repository_ids: tuple[str, ...]) -> dict[str, str]:
        """批量把内部主键映射为公开标识（每批最多 200 个）。"""
        unique_ids = tuple(dict.fromkeys(repository_ids))
        result = {}
        for offset in range(0, len(unique_ids), 200):
            values = _all(
                self.__data.repository("CodeRepository"),
                filters=(DataFilter("id", "in", unique_ids[offset:offset + 200]),),
                fields=_REPOSITORY_FIELDS,
            )
            repositories = (CodeRepositoryRecord.from_dto(value) for value in values)
            result.update({repository.id: repository.public_id for repository in repositories})
        return result

    def upload_public_ids(self, project_id: str, upload_ids: tuple[str, ...]) -> dict[str, str]:
        """批量把上传包内部主键映射为公开 upload_id（限定项目，每批 200 个）。"""
        unique_ids = tuple(dict.fromkeys(upload_ids))
        result = {}
        for offset in range(0, len(unique_ids), 200):
            values = _all(
                self.__data.repository("CodeUploadPackage"),
                filters=(DataFilter("project_id", "eq", project_id), DataFilter("id", "in", unique_ids[offset:offset + 200])),
                fields=("upload_id",),
            )
            result.update({str(value.key.id): str(value.fields["upload_id"]) for value in values})
        return result

    def create_repository(self, values: dict, *, external_id: str | None = None):
        """创建托管仓库：触碰项目范围并施加仓库挂载围栏后落库。"""
        from ..services.job_deletion import touch_project_scope
        from ..services.project_deletion_saga import fence_repository_attachment
        with self.__data.transaction() as tx:
            project_id = str(values["project_id"])
            touch_project_scope(tx, project_id=project_id)
            fence_repository_attachment(tx, project_id, values["url"], values.get("web_url", ""))
            return CodeDeliveryRepository(tx)._create_repository(values, external_id=external_id)

    def _create_repository(self, values: dict, *, external_id: str | None = None):
        """幂等创建托管仓库：命中既有绑定时校验一致性并复用或更新，否则按幂等键新建。"""
        repositories = self.__data.repository("CodeRepository")
        if external_id:
            current = self.repository(external_id)
            if current is not None:
                expected = (current.project_id, current.default_branch)
                actual = (values["project_id"], values["default_branch"])
                if expected != actual:
                    raise PluginConflictError("托管仓库幂等键冲突")
                if current.url != values["url"] or current.web_url != values.get('web_url', ''):
                    duplicate = _one(repositories, (
                        DataFilter("project_id", "eq", values["project_id"]),
                        DataFilter("url", "eq", values["url"]),
                    ), _REPOSITORY_FIELDS)
                    if duplicate is not None and str(duplicate.key.id) != current.id:
                        raise PluginConflictError("项目已绑定该 Git 仓库")
                    updated = repositories.update(
                        RecordKey(current.id),
                        UpdateRecord({"url": values["url"], "web_url": values.get('web_url', ''), "status": "active"}),
                        expected_version=current.version,
                        select=_REPOSITORY_FIELDS,
                    )
                    return CodeRepositoryRecord.from_dto(updated)
                return current
        duplicate = _one(repositories, (
            DataFilter("project_id", "eq", values["project_id"]),
            DataFilter("url", "eq", values["url"]),
        ), _REPOSITORY_FIELDS)
        if duplicate is not None:
            raise PluginConflictError("项目已绑定该 Git 仓库")
        idem = (
            _key("managed-code-repository", external_id)
            if external_id else _key("code-repository", values["project_id"], values["url"])
        )
        created = repositories.create(
            CreateRecord({**values, "external_id": external_id}),
            idempotency_key=idem, select=_REPOSITORY_FIELDS,
        )
        return CodeRepositoryRecord.from_dto(created)

    def snapshot(self, snapshot_id: str) -> CodeSnapshotRecord | None:
        """按内部主键读取代码镜像记录。"""
        value = self.__data.repository("CodeSnapshot").get(
            key=RecordKey(snapshot_id), select=_SNAPSHOT_FIELDS,
        )
        return None if value is None else CodeSnapshotRecord.from_dto(value)

    def stale_snapshot_candidates(self, *, cutoff: datetime, limit: int) -> tuple[CodeSnapshotRecord, ...]:
        """按更新时间读取有界的超时快照。"""
        page = self.__data.repository("CodeSnapshot").list(DataQuery(
            filters=(DataFilter("status", "in", ("pending", "running")),
                DataFilter("updated_at", "lte", cutoff)),
            ordering=(DataSort("updated_at"), DataSort("id")),
            page_size=limit, select=_SNAPSHOT_FIELDS,
        ))
        return tuple(CodeSnapshotRecord.from_dto(value) for value in page.records)

    def failed_bootstrap_candidates(self, *, now: datetime, limit: int) -> tuple[CodeSnapshotRecord, ...]:
        """读取首次自动准备失败且到达重试窗口的 Git 快照候选（多页时按分钟轮换选取）。"""
        snapshots = self.__data.repository("CodeSnapshot")
        filters = (
            DataFilter("source_kind", "eq", "git"),
            DataFilter("status", "eq", "failed"),
            DataFilter("commit_sha", "eq", ""),
            DataFilter("updated_at", "lte", now - _BOOTSTRAP_RETRY_DELAYS[0]),
        )
        ordering = (DataSort("created_at"), DataSort("id"))
        page = snapshots.list(DataQuery(
            filters=filters, ordering=ordering, page_size=limit, select=_SNAPSHOT_FIELDS,
        ))
        if page.total > limit:
            pages = (page.total + limit - 1) // limit
            number = 1 + int(now.timestamp() // 60) % pages
            if number != 1:
                page = snapshots.list(DataQuery(
                    filters=filters, ordering=ordering, page=number, page_size=limit, select=_SNAPSHOT_FIELDS,
                ))
        return tuple(
            CodeSnapshotRecord.from_dto(row) for row in page.records
            if row.fields["repository_id"] and row.fields["idempotency_key"] == _key(
                "git-snapshot", row.fields["repository_id"], row.fields["ref"],
            )
        )

    def retry_first_snapshot(self, candidate: CodeSnapshotRecord, *, now: datetime) -> CodeSnapshotRecord | None:
        """校验仓库/项目/权限与退避窗口后重建首个失败快照；条件不满足返回 None。"""
        if not candidate.repository_id or candidate.credential_ref or candidate.created_by_id < 1:
            return None
        with self.__data.transaction() as transaction:
            repo = CodeDeliveryRepository(transaction)
            remote = repo.repository_by_internal(candidate.repository_id)
            if (remote is None or not remote.external_id or remote.status != "active"
                    or remote.project_id != candidate.project_id or remote.default_branch != candidate.ref
                    or remote.credential_ref or repo.has_prepared_or_pending_snapshot(remote)):
                return None
            project = transaction.repository("Project").get(
                key=RecordKey(remote.project_id), select=("archived",),
            )
            if project is None or project.fields["archived"] is not False:
                return None
            if not ProjectAccessRepository(transaction).can_edit_code(remote.project_id, user_id=candidate.created_by_id):
                return None
            failures = transaction.repository("CodeSnapshot").list(DataQuery(
                filters=(
                    DataFilter("repository_id", "eq", remote.id),
                    DataFilter("source_kind", "eq", "git"),
                    DataFilter("status", "eq", "failed"),
                    DataFilter("ref", "eq", remote.default_branch),
                ),
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                page_size=1, select=_SNAPSHOT_FIELDS,
            ))
            if not failures.records:
                return None
            latest = CodeSnapshotRecord.from_dto(failures.records[0])
            if (latest.project_id != remote.project_id or latest.commit_sha or latest.credential_ref
                    or latest.created_by_id != candidate.created_by_id or latest.updated_at is None):
                return None
            if failures.total <= len(_BOOTSTRAP_RETRY_DELAYS):
                if now - latest.updated_at < _BOOTSTRAP_RETRY_DELAYS[failures.total - 1]:
                    return None
            else:
                branch = _one(transaction.repository("CodeBranch"), (
                    DataFilter("project_id", "eq", remote.project_id),
                    DataFilter("repository_id", "eq", remote.public_id),
                    DataFilter("name", "eq", remote.default_branch),
                ), ("head_commit_sha", "synced_at"))
                synced = _time(branch.fields["synced_at"]) if branch else None
                if not synced or synced <= latest.updated_at or not branch.fields["head_commit_sha"]:
                    return None
            # Recovery already owns the transaction: reuse the project deletion fence
            # and snapshot creation primitive without opening a nested SDK transaction.
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=remote.project_id)
            snapshot, created = repo._create_git_snapshot(
                remote, ref=remote.default_branch, created_by_id=candidate.created_by_id, deduplicate=True,
            )
            return snapshot if created else None

    def claim_snapshot_recovery(self, candidate: CodeSnapshotRecord, *, cutoff: datetime) -> CodeSnapshotRecord | None:
        """校验快照版本并释放过期领取。"""
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            value = snapshots.get(key=RecordKey(candidate.id), select=_SNAPSHOT_FIELDS)
            if value is None:
                return None
            current = CodeSnapshotRecord.from_dto(value)
            if (current.version != candidate.version or current.project_id != candidate.project_id
                    or current.status not in {"pending", "running"} or current.updated_at > cutoff):
                return None
            updated = snapshots.update(RecordKey(current.id), UpdateRecord({"status": "pending"}),
                expected_version=current.version, select=_SNAPSHOT_FIELDS)
            return CodeSnapshotRecord.from_dto(updated)

    def snapshots(self, project_id: str):
        """读取项目全部代码镜像（按创建时间与主键倒序）。"""
        values = _all(
            self.__data.repository("CodeSnapshot"),
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            fields=_SNAPSHOT_FIELDS,
        )
        return tuple(CodeSnapshotRecord.from_dto(value) for value in values)

    def has_prepared_or_pending_snapshot(self, repository: CodeRepositoryRecord) -> bool:
        """检查仓库是否已有可用或正在准备的代码镜像。"""
        return bool(self.__data.repository("CodeSnapshot").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", repository.project_id),
                DataFilter("repository_id", "eq", repository.id),
                DataFilter("status", "in", ("ready", "pending", "running")),
            ),
            page_size=1, select=("id",),
        )).records)

    def snapshot_for_commit(
        self, *, repository_id: str, commit_sha: str,
    ) -> CodeSnapshotRecord | None:
        """按提交 SHA 查找已存在的可用或进行中镜像。

        Args:
            repository_id: 仓库内部 ID。
            commit_sha: 完整提交 SHA。

        Returns:
            命中的镜像记录；不存在时返回 None。
        """
        if not commit_sha:
            return None
        value = _one(
            self.__data.repository("CodeSnapshot"),
            (
                DataFilter("repository_id", "eq", repository_id),
                DataFilter("source_kind", "eq", "git"),
                DataFilter("commit_sha", "eq", commit_sha),
                DataFilter("status", "in", ("pending", "running", "ready")),
            ),
            _SNAPSHOT_FIELDS,
            ordering=(DataSort("created_at"), DataSort("id")),
        )
        return None if value is None else CodeSnapshotRecord.from_dto(value)

    def create_git_snapshot(
        self, repository: CodeRepositoryRecord, *, ref: str, created_by_id: int,
        deduplicate: bool, commit_sha: str = '', branch_name: str = '',
        commit_id: str | None = None,
    ) -> tuple[CodeSnapshotRecord, bool]:
        """创建 Git 镜像记录。

        去重以提交 SHA 为准：分支名是可变引用，force-push 或分支移动后再按
        分支名去重会命中旧镜像，使「选分支最新提交」拿到过期内容。未提供
        ``commit_sha`` 时回退按 ref 去重，保留「先建记录、worker 再解析 SHA」
        的异步物化路径。

        Args:
            repository: 仓库记录。
            ref: 用于取源的引用（分支名、标签或完整 SHA）。
            created_by_id: 创建人用户 ID。
            deduplicate: 是否复用已有镜像。
            commit_sha: 已知的完整提交 SHA。
            branch_name: 创建时选择的分支名。
            commit_id: 关联的提交投影 ID。

        Returns:
            镜像记录与是否新建的二元组。
        """
        from ..exceptions import Conflict
        from ..services.job_deletion import touch_project_scope

        # 冷快照的并发提交可能读到相同的项目版本。Host 会回滚冲突事务；
        # 重新进入完整事务，重新校验删除意图并按 commit 复用获胜请求的快照。
        # 不重试业务 Conflict（例如项目正在删除），也不在旧事务中重试 CAS。
        for attempt in range(5):
            try:
                with self.__data.transaction() as tx:
                    touch_project_scope(tx, project_id=repository.project_id)
                    return CodeDeliveryRepository(tx)._create_git_snapshot(
                        repository, ref=ref, created_by_id=created_by_id, deduplicate=deduplicate,
                        commit_sha=commit_sha, branch_name=branch_name, commit_id=commit_id,
                    )
            except PluginConflictError as exc:
                if attempt == 4:
                    raise Conflict("代码快照准备遇到并发更新，请重试") from exc
        raise AssertionError("unreachable snapshot retry")

    def _create_git_snapshot(
        self, repository: CodeRepositoryRecord, *, ref: str, created_by_id: int,
        deduplicate: bool, commit_sha: str = '', branch_name: str = '', commit_id: str | None = None,
    ) -> tuple[CodeSnapshotRecord, bool]:
        """在既有事务内创建 Git 快照：优先按 commit SHA 去重，否则按 ref 去重，未命中时幂等新建。"""
        snapshots = self.__data.repository("CodeSnapshot")
        if deduplicate:
            current = None
            if commit_sha:
                current = _one(snapshots, (
                    DataFilter("repository_id", "eq", repository.id),
                    DataFilter("source_kind", "eq", "git"),
                    DataFilter("commit_sha", "eq", commit_sha),
                    DataFilter("status", "in", ("pending", "running", "ready")),
                ), _SNAPSHOT_FIELDS, ordering=(DataSort("created_at"), DataSort("id")))
            if current is None:
                current = _one(snapshots, (
                    DataFilter("repository_id", "eq", repository.id),
                    DataFilter("source_kind", "eq", "git"), DataFilter("ref", "eq", ref),
                    DataFilter("status", "in", ("pending", "running", "ready")),
                ), _SNAPSHOT_FIELDS, ordering=(DataSort("created_at"), DataSort("id")))
            if current is not None:
                return CodeSnapshotRecord.from_dto(current), False
        identity = commit_sha or ref
        if deduplicate:
            # 失败镜像的同身份幂等键会永久占用创建位：首次自动准备在仓库
            # 尚空（或上游瞬时不可用）时失败后，同一 ref 的重试会撞死行
            # 幂等键恒抛冲突，项目再也无法重建首个镜像并提交任务。按失败
            # 代次给键加后缀——活镜像（pending/running/ready）仍按身份去重，
            # 仅在存在失败代次时让重试使用新键。
            failed_page = snapshots.list(DataQuery(
                filters=(
                    DataFilter("repository_id", "eq", repository.id),
                    DataFilter("source_kind", "eq", "git"),
                    DataFilter("status", "eq", "failed"),
                    DataFilter("ref", "eq", ref),
                ),
                page_size=50,
            ))
            nonce = (
                _key("git-snapshot", repository.id, identity)
                if failed_page.total == 0
                else _key("git-snapshot", repository.id, identity, "retry", failed_page.total)
            )
        else:
            nonce = _key("git-snapshot", repository.id, identity, uuid.uuid4().hex, created_by_id)
        value = snapshots.create(CreateRecord({
            "project_id": repository.project_id, "repository_id": repository.id,
            "upload_package_id": None, "source_kind": "git", "credential_ref": "",
            "ref": ref, "status": "pending", "error_message": "", "commit_sha": commit_sha,
            "content_hash": "", "object_key": "", "size_bytes": 0,
            "branch": branch_name or ref, "branch_name": branch_name,
            "commit_id": commit_id,
            "archive_format": "tar.gz", "created_by_id": created_by_id,
        }), idempotency_key=nonce, select=_SNAPSHOT_FIELDS)
        return CodeSnapshotRecord.from_dto(value), value.created

    def mark_snapshot_enqueue_failed(self, snapshot_id: str, *, error: str) -> None:
        """把快照及其关联上传包标记为失败；已就绪的快照跳过。"""
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            value = snapshots.get(key=RecordKey(snapshot_id), select=_SNAPSHOT_FIELDS)
            if value is None:
                return
            snapshot = CodeSnapshotRecord.from_dto(value)
            if snapshot.status == "ready":
                return
            snapshots.update(
                RecordKey(snapshot.id), UpdateRecord({"status": "failed", "error_message": error}),
                expected_version=snapshot.version, select=_SNAPSHOT_FIELDS,
            )
            if snapshot.upload_package_id:
                uploads = transaction.repository("CodeUploadPackage")
                upload_value = uploads.get(
                    key=RecordKey(snapshot.upload_package_id), select=_UPLOAD_FIELDS,
                )
                if upload_value is not None:
                    upload = CodeUploadRecord.from_dto(upload_value)
                    if upload.status != "ready":
                        uploads.update(
                            RecordKey(upload.id), UpdateRecord({"status": "failed"}),
                            expected_version=upload.version, select=_UPLOAD_FIELDS,
                        )

    def attach_delegated_credential(
        self, *, snapshot_id: str, project_id: str, key: str, secret_ref: str,
        masked_value: str, expires_at: datetime, actor_user_id: int,
        claim_token: str, claim_id: str, claim_generation: int,
    ) -> bool:
        """为待处理 Git 快照登记委托凭据引用（含 Secret 幂等登记与冲突校验）。

        Returns:
            是否完成了凭据挂载；凭据已一致时返回 False，状态不符时抛出冲突。
        """
        with self.__data.transaction() as transaction:
            snapshots = transaction.repository("CodeSnapshot")
            value = snapshots.get(key=RecordKey(snapshot_id), select=_SNAPSHOT_FIELDS)
            if value is None:
                raise PluginConflictError("代码镜像已不再接受凭据")
            snapshot = CodeSnapshotRecord.from_dto(value)
            if (
                snapshot.project_id != project_id or snapshot.source_kind != "git"
                or snapshot.status != "pending"
            ):
                raise PluginConflictError("代码镜像已不再接受凭据")
            if snapshot.credential_ref:
                if snapshot.credential_ref != secret_ref:
                    raise PluginConflictError("代码镜像凭据已发生变化")
                return False
            secrets = transaction.repository("TrainingProjectSecret")
            current = _one(secrets, (
                DataFilter("project_id", "eq", project_id), DataFilter("name", "eq", key),
            ), _SECRET_FIELDS)
            if current is None:
                secrets.create(CreateRecord({
                    "project_id": project_id, "name": key,
                    "description": "ephemeral Git source archive credential",
                    "host_secret_ref": secret_ref, "host_claim_token": claim_token, "host_claim_id": claim_id,
                    "host_claim_generation": claim_generation, "masked_value": masked_value,
                    "metadata_json": {
                        "purpose": "git-source-archive", "snapshot_id": snapshot_id,
                        "delegated": True,
                    }, "expires_at": expires_at, "revoked_at": None, "last_used_at": None,
                    "created_by_id": actor_user_id, "updated_by_id": actor_user_id,
                }), idempotency_key=_key("delegated-code-secret", project_id, key),
                    select=_SECRET_FIELDS)
            else:
                if (
                    str(current.fields["host_secret_ref"]) != secret_ref
                    or current.fields["revoked_at"] is not None
                    or (current.fields['host_claim_token'], str(current.fields['host_claim_id'] or ''), current.fields['host_claim_generation'], _time(current.fields['expires_at'])) != (claim_token, claim_id, claim_generation, expires_at)
                ):
                    raise PluginConflictError("代码镜像凭据名称冲突")
            snapshots.update(
                RecordKey(snapshot.id), UpdateRecord({"credential_ref": secret_ref}),
                expected_version=snapshot.version, select=_SNAPSHOT_FIELDS,
            )
            return True

    def _ensure_admission_gate(self, scope_key: str, *, now: datetime) -> None:
        """确保准入作用域门禁存在（幂等创建，冲突后复查）。"""
        gates = self.__data.repository("CodeUploadAdmissionGate")
        current = _one(gates, (DataFilter("scope_key", "eq", scope_key),), _GATE_FIELDS)
        if current is not None:
            return
        try:
            gates.create(
                CreateRecord({"scope_key": scope_key, "touched_at": now}),
                idempotency_key=_key("code-upload-gate", scope_key), select=_GATE_FIELDS,
            )
        except PluginConflictError:
            if _one(gates, (DataFilter("scope_key", "eq", scope_key),), _GATE_FIELDS) is None:
                raise

    def prepare_upload(
        self, values: dict, *, inflight_statuses: tuple[str, ...], user_limit: int,
        project_limit: int, now: datetime, pending_upload_cutoff: datetime,
    ):
        """为上传准入做有界重试：先确保各作用域门禁，再执行配额校验与落库。"""
        scopes = tuple(sorted((
            f"project:{values['project_id']}", f"user:{values['created_by_id']}",
        )))
        for scope in scopes:
            for attempt in range(4):
                try:
                    self._ensure_admission_gate(scope, now=now)
                    break
                except PluginConflictError:
                    if attempt == 3:
                        raise
        for attempt in range(4):
            try:
                return self._prepare_upload_once(
                    values, scopes=scopes, inflight_statuses=inflight_statuses,
                    user_limit=user_limit, project_limit=project_limit, now=now,
                    pending_upload_cutoff=pending_upload_cutoff,
                )
            except CodeUploadLimitError:
                raise
            except PluginConflictError:
                if attempt == 3:
                    raise
        raise PluginConflictError("代码上传并发准入失败")

    def _prepare_upload_once(
        self, values: dict, *, scopes: tuple[str, ...], inflight_statuses: tuple[str, ...],
        user_limit: int, project_limit: int, now: datetime, pending_upload_cutoff: datetime,
    ):
        """单事务内校验门禁、统计并释放过期预留、核查配额后幂等创建上传包。"""
        with self.__data.transaction() as transaction:
            gates = transaction.repository("CodeUploadAdmissionGate")
            for scope in scopes:
                value = _one(gates, (DataFilter("scope_key", "eq", scope),), _GATE_FIELDS)
                if value is None:
                    raise PluginConflictError("代码上传准入门禁不存在")
                gates.update(
                    RecordKey(value.key.id), UpdateRecord({"touched_at": now}),
                    expected_version=value.version, select=_GATE_FIELDS,
                )
            uploads = transaction.repository("CodeUploadPackage")
            user_filters = (
                DataFilter("created_by_id", "eq", values["created_by_id"]),
                DataFilter("status", "in", inflight_statuses),
            )
            project_filters = (
                DataFilter("project_id", "eq", values["project_id"]),
                DataFilter("status", "in", inflight_statuses),
            )
            user_count = uploads.count(DataQuery(filters=user_filters))
            project_count = uploads.count(DataQuery(filters=project_filters))
            self._release_expired_pending_uploads(
                uploads,
                values=values,
                user_count=user_count,
                project_count=project_count,
                user_limit=user_limit,
                project_limit=project_limit,
                pending_upload_cutoff=pending_upload_cutoff,
            )
            user_count = uploads.count(DataQuery(filters=user_filters))
            project_count = uploads.count(DataQuery(filters=project_filters))
            if user_count >= user_limit:
                raise CodeUploadLimitError("当前用户在途代码上传数量已达上限")
            if project_count >= project_limit:
                raise CodeUploadLimitError("当前项目在途代码上传数量已达上限")
            created = uploads.create(
                CreateRecord(values), idempotency_key=_key("code-upload", values["upload_id"]),
                select=_UPLOAD_FIELDS,
            )
            return CodeUploadRecord.from_dto(created)

    @staticmethod
    def _release_expired_pending_uploads(
        uploads,
        *,
        values: dict,
        user_count: int,
        project_count: int,
        user_limit: int,
        project_limit: int,
        pending_upload_cutoff: datetime,
    ) -> None:
        """将已失效的直传预留交由后台清理，避免其永久占用准入配额。"""
        queries = (
            (
                user_count - user_limit + 1,
                (
                    DataFilter("created_by_id", "eq", values["created_by_id"]),
                    DataFilter("status", "eq", "pending_upload"),
                ),
            ),
            (
                project_count - project_limit + 1,
                (
                    DataFilter("project_id", "eq", values["project_id"]),
                    DataFilter("status", "eq", "pending_upload"),
                ),
            ),
        )
        claimed_ids: set[str] = set()
        for required, filters in queries:
            if required <= 0:
                continue
            page = uploads.list(DataQuery(
                filters=filters,
                ordering=(DataSort("created_at"), DataSort("id")),
                page_size=required,
                select=_UPLOAD_FIELDS,
            ))
            for value in page.records:
                upload = CodeUploadRecord.from_dto(value)
                if upload.id in claimed_ids:
                    continue
                if upload.created_at is None or upload.created_at > pending_upload_cutoff:
                    continue
                uploads.update(
                    RecordKey(upload.id), UpdateRecord({"status": "cleanup_pending"}),
                    expected_version=upload.version,
                    select=_UPLOAD_FIELDS,
                )
                claimed_ids.add(upload.id)

    def upload(self, upload_id: str) -> CodeUploadRecord | None:
        """按公开 upload_id 读取上传包；未命中时回退内部主键查询。"""
        value = _one(
            self.__data.repository("CodeUploadPackage"),
            (DataFilter("upload_id", "eq", upload_id),), _UPLOAD_FIELDS,
        )
        if value is None:
            value = self.__data.repository("CodeUploadPackage").get(
                key=RecordKey(upload_id), select=_UPLOAD_FIELDS,
            )
        return None if value is None else CodeUploadRecord.from_dto(value)

    def update_upload(self, upload: CodeUploadRecord, *, status: str) -> CodeUploadRecord:
        """按期望版本号更新上传包状态并返回新记录。"""
        value = self.__data.repository("CodeUploadPackage").update(
            RecordKey(upload.id), UpdateRecord({"status": status}),
            expected_version=upload.version, select=_UPLOAD_FIELDS,
        )
        return CodeUploadRecord.from_dto(value)

    def cleanup_candidates(self, *, upload_cutoff: datetime, abandoned_cutoff: datetime, limit: int):
        """读取待清理的上传包候选（超时直传、失败与待清理超时），总量受 limit 约束。"""
        uploads = self.__data.repository("CodeUploadPackage")
        rows = []
        queries = (
            (DataFilter("status", "eq", "pending_upload"), DataFilter("created_at", "lte", upload_cutoff)),
            (DataFilter("status", "in", ("failed", "cleanup_failed")),),
            (DataFilter("status", "eq", "cleanup_pending"), DataFilter("updated_at", "lte", abandoned_cutoff)),
        )
        for filters in queries:
            remaining = limit - len(rows)
            if remaining <= 0:
                break
            page = uploads.list(DataQuery(
                filters=filters, ordering=(DataSort("updated_at"), DataSort("id")),
                page_size=remaining, select=_UPLOAD_FIELDS,
            ))
            rows.extend(CodeUploadRecord.from_dto(value) for value in page.records)
        return tuple(rows)

    def claim_cleanup(self, upload_id: str, *, upload_cutoff: datetime, abandoned_cutoff: datetime):
        """校验状态与时间窗后原子领取上传包进入待清理状态；不可领取时返回 None。"""
        with self.__data.transaction() as transaction:
            uploads = transaction.repository("CodeUploadPackage")
            value = uploads.get(key=RecordKey(upload_id), select=_UPLOAD_FIELDS)
            if value is None:
                return None
            upload = CodeUploadRecord.from_dto(value)
            if upload.status in {"verifying", "ready", "expired"}:
                return None
            if upload.status == "pending_upload" and upload.created_at > upload_cutoff:
                return None
            if upload.status == "cleanup_pending" and upload.updated_at > abandoned_cutoff:
                return None
            value = uploads.update(
                RecordKey(upload.id), UpdateRecord({"status": "cleanup_pending"}),
                expected_version=upload.version, select=_UPLOAD_FIELDS,
            )
            return CodeUploadRecord.from_dto(value)

    def finish_cleanup(self, upload: CodeUploadRecord, *, status: str) -> None:
        """把仍处于待清理状态的上传包置为终态；状态已变化时跳过。"""
        current = self.upload(upload.upload_id)
        if current is None or current.status != "cleanup_pending":
            return
        self.update_upload(current, status=status)

    def upload_completion_state(self, upload_id: str, snapshot_id: str) -> tuple[CodeUploadRecord | None, CodeSnapshotRecord | None]:
        """读取上传包与其快照的一致状态（最多 3 次 CAS 重试）。"""
        for _attempt in range(3):
            with self.__data.transaction() as transaction:
                uploads = transaction.repository("CodeUploadPackage")
                value = _one(uploads, (DataFilter("upload_id", "eq", upload_id),), _UPLOAD_FIELDS)
                if value is None:
                    value = uploads.get(key=RecordKey(upload_id), select=_UPLOAD_FIELDS)
                if value is None:
                    return None, None
                snapshot = transaction.repository("CodeSnapshot").get(
                    key=RecordKey(snapshot_id), select=_SNAPSHOT_FIELDS,
                )
                checked = uploads.get(key=RecordKey(value.key.id), select=_UPLOAD_FIELDS)
                if checked is None:
                    return None, None
                if checked.version == value.version:
                    return (
                        CodeUploadRecord.from_dto(value),
                        None if snapshot is None else CodeSnapshotRecord.from_dto(snapshot),
                    )
        raise PluginConflictError("代码上传状态正在更新，请重试")

    def complete_upload(self, upload_id: str, *, created_by_id: int):
        """完成直传：幂等创建上传快照并把上传包置为校验中；已就绪时直接返回现状。"""
        with self.__data.transaction() as transaction:
            uploads = transaction.repository("CodeUploadPackage")
            value = _one(
                uploads, (DataFilter("upload_id", "eq", upload_id),), _UPLOAD_FIELDS,
            )
            if value is None:
                value = uploads.get(key=RecordKey(upload_id), select=_UPLOAD_FIELDS)
            if value is None:
                return None, None, False
            upload = CodeUploadRecord.from_dto(value)
            snapshots = transaction.repository("CodeSnapshot")
            current_snapshot = _one(
                snapshots, (DataFilter("upload_package_id", "eq", upload.id),),
                _SNAPSHOT_FIELDS,
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            )
            if upload.status in {"ready", "verifying"}:
                return upload, (
                    None if current_snapshot is None else CodeSnapshotRecord.from_dto(current_snapshot)
                ), False
            if upload.status != "pending_upload":
                return upload, None, False
            upload_value = uploads.update(
                RecordKey(upload.id), UpdateRecord({"status": "verifying"}),
                expected_version=upload.version, select=_UPLOAD_FIELDS,
            )
            upload = CodeUploadRecord.from_dto(upload_value)
            snapshot_value = snapshots.create(CreateRecord({
                "project_id": upload.project_id, "repository_id": None,
                "upload_package_id": upload.id, "source_kind": "upload", "credential_ref": "",
                "ref": upload.source_filename, "status": "pending", "error_message": "",
                "commit_sha": "", "content_hash": upload.content_hash,
                "object_key": upload.object_key, "size_bytes": upload.size_bytes, "branch": "",
                "archive_format": upload.archive_format, "created_by_id": created_by_id,
            }), idempotency_key=_key("upload-snapshot", upload.id), select=_SNAPSHOT_FIELDS)
            return upload, CodeSnapshotRecord.from_dto(snapshot_value), True

    def branch_store(self):
        """返回分支投影的声明式仓储。

        Returns:
            支持 get / list / create / update 的模型仓储。
        """
        return self.__data.repository("CodeBranch")

    def commit_store(self):
        """返回提交投影的声明式仓储。

        Returns:
            支持 get / list / create / update 的模型仓储。
        """
        return self.__data.repository("CodeCommit")

    def snapshot_store(self):
        """返回代码镜像的声明式仓储。

        Returns:
            支持 get / list / create / update 的模型仓储。
        """
        return self.__data.repository("CodeSnapshot")

    def git_token_store(self):
        """返回 Git 访问令牌的声明式仓储。

        Returns:
            支持 get / list / create / update 的模型仓储。
        """
        return self.__data.repository("GitAccessToken")

    def git_ssh_key_store(self):
        """返回 Git SSH 公钥的声明式仓储。

        Returns:
            支持 get / list / create / delete 的模型仓储。
        """
        return self.__data.repository("GitSshKey")


__all__ = (
    "CodeDeliveryRepository", "CodeRepositoryRecord", "CodeSnapshotRecord", "CodeUploadRecord",
)
