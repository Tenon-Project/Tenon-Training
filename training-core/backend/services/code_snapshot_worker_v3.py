"""SDK V3 代码快照 worker 编排，副作用全部在数据库事务之外执行。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import DataClient

from ..exceptions import ValidationError
from .code_source_policy import source_archive_egress
from ..repositories.code_snapshot_materialization import (
    CodeSnapshotClaim, CodeSnapshotMaterializationRepository,
)


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE = "training_core.code_snapshot.materialize"
CODE_SNAPSHOT_CLAIM_TIMEOUT = timedelta(minutes=10)


def _safe_error(value: object) -> str:
    """清洗异常文本：抹掉 URL 凭据并截断到 500 字符，避免敏感信息外泄。"""
    return re.sub(r"https?://[^\s]+", "[REDACTED_URL]", str(value or ""))[:500]


@dataclass(frozen=True, slots=True)
class SourceArchive:
    """源码归档产物：对象存储键、内容哈希、大小与提交元数据。"""

    object_key: str
    content_hash: str
    size_bytes: int
    commit_sha: str
    commit_subject: str = ''
    commit_author: str = ''
    committed_at: str = ''


@dataclass(frozen=True, slots=True)
class CredentialBinding:
    """凭据绑定：命名空间、密钥、认领令牌及其生命周期上下文。"""

    namespace: str
    key: str
    claim_token: str
    claim_id: str = ""
    claim_generation: int = 0
    secret_id: str = ""
    project_id: str = ""


@dataclass(frozen=True, slots=True)
class CodeSnapshotWorkerDependencies:
    """代码快照 worker 的可注入依赖集合，构造时校验可调用性。"""

    create_git_archive: object
    storage_head_size: object
    storage_sha256: object
    storage_delete: object
    resolve_credential: object
    revoke_credential: object
    resolve_managed_credential: object = None
    finish_managed_source: object = None

    def __post_init__(self) -> None:
        """校验所有依赖项必须可调用，否则抛出 TypeError。"""
        for value in (
            self.create_git_archive, self.storage_head_size, self.storage_sha256,
            self.storage_delete, self.resolve_credential, self.revoke_credential,
        ):
            if not callable(value):
                raise TypeError("CodeSnapshot worker 依赖必须可调用")
        for value in (self.resolve_managed_credential, self.finish_managed_source):
            if value is not None and not callable(value):
                raise TypeError('Managed snapshot dependencies must be callable')


class CodeSnapshotWorkerV3Service:
    """代码快照物化服务：认领任务、产出归档并落库，处理超时回收与凭据清理。"""

    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: CodeSnapshotWorkerDependencies) -> None:
        """构造服务实例并校验依赖类型。

        Args:
            data: 插件 SDK 数据客户端。
            dependencies: 物化所需的外部依赖集合。

        Raises:
            TypeError: data 或 dependencies 类型不符时抛出。
        """
        if type(data) is not DataClient or type(dependencies) is not CodeSnapshotWorkerDependencies:
            raise TypeError("CodeSnapshotWorkerV3Service 依赖无效")
        self.__repository = CodeSnapshotMaterializationRepository(data)
        self.__dependencies = dependencies

    def materialize(
        self, payload: Mapping[str, object], *, now: datetime,
        claim_timeout: timedelta = CODE_SNAPSHOT_CLAIM_TIMEOUT,
    ) -> dict[str, object]:
        """物化一份代码快照。

        流程：认领快照（超时窗口内防并发）→ 按来源（git 归档 / 上传包校验）
        产出对象 → 落库完成 → 绑定提交投影。失败时标记快照失败并清理中间产物；
        已被取代（superseded）的镜像删除新产对象。

        Args:
            payload: 任务负载，必须且仅包含 ``snapshot_id``。
            now: 当前时间，用于认领窗口计算。
            claim_timeout: 认领超时窗口，默认 10 分钟。

        Returns:
            包含 ``status``、``snapshot_id`` 及哈希、对象键、大小等字段的
            处理结果字典。
        """
        if type(payload) is not dict or set(payload) != {"snapshot_id"}:
            return {"status": "failed", "error_message": "payload 必须仅包含 snapshot_id"}
        snapshot_id = str(payload["snapshot_id"] or "").strip()
        if not snapshot_id:
            return {"status": "failed", "error_message": "缺少 snapshot_id"}
        try:
            claim = self.__repository.claim(
                snapshot_id, now=now, claim_timeout=claim_timeout,
            )
        except ValidationError as exc:
            safe = _safe_error(exc)
            try:
                result = self.__repository.mark_invalid(snapshot_id, error_message=safe)
            except Exception:
                return {"snapshot_id": snapshot_id, "status": "failed", "error_message": safe}
            return {"snapshot_id": snapshot_id, "status": result.status, "error_message": safe}
        if claim.status in {"ready", "busy"}:
            return {"snapshot_id": snapshot_id, "status": claim.status, "reused": True}

        credential: CredentialBinding | None = None
        produced_object_key = ""
        superseded = False
        cleanup_authorized = False
        try:
            if claim.source_kind == "git":
                if claim.credential_ref:
                    credential = self.__dependencies.resolve_credential(
                        claim.project_id, claim.credential_ref,
                    )
                    if type(credential) is not CredentialBinding:
                        raise ValueError("Git 凭据绑定无效")
                elif claim.repository_managed:
                    if self.__dependencies.resolve_managed_credential is None:
                        raise ValueError('Managed snapshot source is unavailable')
                    credential = self.__dependencies.resolve_managed_credential(claim)
                    if type(credential) is not CredentialBinding:
                        raise ValueError('Managed snapshot credential is invalid')
                archive = self.__dependencies.create_git_archive(
                    egress=source_archive_egress(claim.repository_url, managed=claim.repository_managed),
                    object_prefix=f"code-snapshots/{claim.project_id}/{claim.snapshot_id}/{claim.version}",
                    repository_url=claim.repository_url,
                    ref=claim.ref,
                    credential_namespace=credential.namespace if credential else "",
                    credential_key=credential.key if credential else "",
                )
                if type(archive) is not SourceArchive:
                    raise ValueError("源码归档响应无效")
                produced_object_key = archive.object_key
                commit_sha, content_hash = archive.commit_sha, archive.content_hash.lower()
                object_key, size_bytes, branch = archive.object_key, archive.size_bytes, claim.ref
            else:
                if not claim.upload_object_key or claim.upload_size_bytes <= 0:
                    raise ValueError("代码上传包元数据不完整")
                actual_size = self.__dependencies.storage_head_size(claim.upload_object_key)
                if type(actual_size) is not int or actual_size != claim.upload_size_bytes:
                    raise ValueError("上传对象不存在或大小与声明不一致")
                actual_hash = str(self.__dependencies.storage_sha256(claim.upload_object_key) or "").lower()
                if not _SHA256.fullmatch(actual_hash):
                    raise ValueError("对象存储未返回有效 SHA-256")
                expected_hash = claim.upload_content_hash.strip().lower()
                if expected_hash and (
                    not _SHA256.fullmatch(expected_hash) or actual_hash != expected_hash
                ):
                    raise ValueError("上传对象 SHA-256 与声明不一致")
                commit_sha, content_hash = "", actual_hash
                object_key, size_bytes, branch = claim.upload_object_key, claim.upload_size_bytes, ""
            if not object_key or size_bytes <= 0 or not _SHA256.fullmatch(content_hash):
                raise ValueError("物化结果元数据无效")
            result = self.__repository.complete(
                claim, commit_sha=commit_sha, content_hash=content_hash,
                object_key=object_key, size_bytes=size_bytes, branch=branch,
                commit_subject=archive.commit_subject if claim.source_kind == 'git' else '',
                commit_author=archive.commit_author if claim.source_kind == 'git' else '',
                committed_at=archive.committed_at if claim.source_kind == 'git' else '',
            )
            superseded = result.superseded
            cleanup_authorized = not superseded and result.status == 'ready'
            if result.superseded and produced_object_key:
                self.__dependencies.storage_delete(produced_object_key)
            if result.superseded:
                return {'snapshot_id': snapshot_id, 'status': result.status,
                    'reused': result.reused, 'superseded': True}
            if result.status == 'ready' and claim.source_kind == 'git':
                self.__bind_commit_projection(
                    claim=claim, commit_sha=commit_sha, branch=branch,
                    commit_subject=archive.commit_subject,
                    commit_author=archive.commit_author,
                    committed_at=archive.committed_at,
                )
            return {
                "snapshot_id": snapshot_id, "status": result.status,
                "commit_sha": commit_sha, "content_hash": content_hash,
                "object_key": object_key, "size_bytes": size_bytes,
                "reused": result.reused, "superseded": result.superseded,
            }
        except Exception as exc:
            safe = _safe_error(exc)
            result = self.__repository.fail(claim, error_message=safe, produced_object_key=produced_object_key)
            superseded = superseded or result.superseded
            cleanup_authorized = not superseded and result.status in {'ready', 'failed'}
            if claim.source_kind == "upload" and result.status == "failed":
                try:
                    self.__dependencies.storage_delete(claim.upload_object_key)
                    self.__repository.expire_failed_upload(claim)
                except Exception:
                    pass
            elif produced_object_key and produced_object_key != result.object_key:
                try:
                    self.__dependencies.storage_delete(produced_object_key)
                except Exception:
                    pass
            if result.status == 'ready':
                return {'snapshot_id': snapshot_id, 'status': result.status,
                    'reused': result.reused, 'superseded': result.superseded}
            return {"snapshot_id": snapshot_id, "status": result.status, "error_message": safe}
        finally:
            if cleanup_authorized and claim.repository_managed and not claim.credential_ref and self.__dependencies.finish_managed_source is not None:
                try:
                    self.__dependencies.finish_managed_source(claim)
                except Exception:
                    pass
            if cleanup_authorized and credential is not None and claim.credential_ephemeral:
                try:
                    self.__dependencies.revoke_credential(credential)
                except Exception:
                    pass

    def __bind_commit_projection(
        self, *, claim, commit_sha: str, branch: str,
        commit_subject: str, commit_author: str, committed_at: str,
    ) -> None:
        """把镜像绑定到提交投影，并回写分支头。

        绑定失败不得影响镜像本身的可用性：镜像的复现锚点是 ``content_hash``，
        提交投影只是浏览层的便利索引。因此这里吞掉异常并降级为「下次同步时
        重建」，而不是让已成功物化的镜像被判失败。

        Args:
            claim: 镜像物化任务。
            commit_sha: 物化得到的完整提交 SHA。
            branch: 取源时使用的分支名，可为空。
            commit_subject: 提交说明。
            commit_author: 提交作者。
            committed_at: 提交时间（ISO 8601）。
        """
        from .code_commits import bind_snapshot_commit

        try:
            bind_snapshot_commit(
                snapshot_id=str(claim.snapshot_id),
                project_id=str(claim.project_id),
                repository_id=str(claim.repository_id or ''),
                commit_sha=str(commit_sha or ''),
                branch=str(branch or ''),
                commit_subject=str(commit_subject or ''),
                commit_author=str(commit_author or ''),
                committed_at=str(committed_at or ''),
            )
        except Exception:
            return


__all__ = (
    "CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE",
    "CodeSnapshotWorkerDependencies", "CodeSnapshotWorkerV3Service",
    "CredentialBinding", "SourceArchive",
)
