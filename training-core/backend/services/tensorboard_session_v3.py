"""仅依赖声明式数据的 TensorBoard 会话元数据生命周期服务。"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import quote

from src.plugin_sdk.data import DataClient
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import ActorContext
from ..exceptions import Conflict, Forbidden, IDORError, NotFound, ValidationError
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.tensorboard_sessions import (
    TensorBoardSessionDraft, TensorBoardSessionRecord, TensorBoardSessionRepository,
)
from .tensorboard_prepare_v3 import PREPARE_CLAIM_TIMEOUT


SESSION_STATUSES = frozenset({"preparing", "active", "failed", "stopped", "expired", "archived"})
DEFAULT_SESSION_EXPIRES_SECONDS = 4 * 3600
MAX_SESSION_EXPIRES_SECONDS = 24 * 3600
PROXY_GRANT_TTL_SECONDS = 30 * 60
SESSION_IDLE_TIMEOUT_SECONDS = 30 * 60
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._\-/]+$")


@dataclass(frozen=True, slots=True)
class TensorBoardSessionDependencies:
    """TensorBoard 会话服务的宿主依赖集合（时间、任务队列、运行时控制与审计）。"""

    now: Callable[[], datetime]
    enqueue_prepare: Callable[[str, int], object]
    stop_runtime: Callable[[str], object]
    runtime_running: Callable[[str], bool]
    audit: Callable[[str, ActorContext, str], None]
    user_account_status: Callable[[int], dict[str, object]] = lambda _user_id: {}


def _canonical_uuid(value: object, *, field: str, nullable: bool = False) -> str | None:
    """校验并规范化 uuid 文本；nullable 时空值返回 None，非法值抛 ValidationError。"""
    text = str(value or "").strip()
    if not text and nullable:
        return None
    try:
        normalized = str(uuid.UUID(text))
    except ValueError as exc:
        raise ValidationError(f"{field} 非法") from exc
    if normalized != text:
        raise ValidationError(f"{field} 非法")
    return normalized


def _prefix(value: object, *, job_id: str | None) -> str:
    """校验 logdir 前缀，并强制绑定到本次会话语义上的训练执行。

    事件文件由扫描器写入 ``tb-events/{job_id}/``，读取时按前缀整目录拉取。
    只给 ``run_id`` 时若放任任意子目录，成员即可读取他人任务的 event 文件，
    因此前缀必须精确等于本会话所属
    job 目录。``job_id`` 缺失（既无 job 也无 run 绑定的 job）时直接拒绝。
    """
    text = str(value or "").strip()
    if not text or len(text) > 500 or "\0" in text or "\\" in text or text.startswith("/"):
        raise ValidationError("logdir_object_prefix 非法")
    if "//" in text or not _PREFIX_RE.fullmatch(text):
        raise ValidationError("logdir_object_prefix 非法")
    if any(part == ".." for part in text.strip("/").split("/")):
        raise ValidationError("logdir_object_prefix 不允许路径穿越")
    if not text.startswith("tb-events/"):
        raise ValidationError("logdir_object_prefix 必须以 tb-events/ 开头")
    normalized = text if text.endswith("/") else f"{text}/"
    if not job_id:
        raise ValidationError("logdir_object_prefix 必须绑定训练执行")
    if normalized != f"tb-events/{job_id}/":
        raise ValidationError("logdir_object_prefix 必须绑定当前 job_id")
    return normalized


def _expiry(now: datetime, seconds: object) -> datetime:
    """校验过期秒数范围（60 秒至 24 小时）并计算到期时间。

    Raises:
        ValueError: now 无时区信息时抛出。
        ValidationError: expires_seconds 非正整数或越界时抛出。
    """
    if type(now) is not datetime or now.tzinfo is None:
        raise ValueError("now 必须是时区时间")
    if type(seconds) is not int:
        raise ValidationError("expires_seconds 必须是正整数")
    if not 60 <= seconds <= MAX_SESSION_EXPIRES_SECONDS:
        raise ValidationError("expires_seconds 超出允许范围")
    return now + timedelta(seconds=seconds)


def _response(row: TensorBoardSessionRecord) -> dict[str, object]:
    """把会话记录序列化为前端响应字典（含代理路径）。"""
    proxy_path = f"/api/plugins/training-core/tensorboard-sessions/{row.id}/proxy"
    return {
        "id": row.id, "project_id": row.project_id, "run_id": row.run_id,
        "job_id": row.job_id, "proxy_path": proxy_path, "status": row.status,
        "owner_user_id": row.owner_user_id,
        "logdir_object_prefix": row.logdir_object_prefix,
        "expires_at": row.expires_at.isoformat(),
        "last_accessed_at": row.last_accessed_at.isoformat() if row.last_accessed_at else None,
        "error_message": row.error_message, "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(), "version": row.version,
    }


class TensorBoardSessionV3Service:
    """TensorBoard 会话服务：创建、查询、代理票据签发与生命周期巡检。"""

    __slots__ = ("__dependencies", "__repository", "__access")

    def __init__(self, data: DataClient, dependencies: TensorBoardSessionDependencies) -> None:
        """初始化会话服务。

        Args:
            data: 插件 SDK 数据客户端。
            dependencies: 宿主依赖集合。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        if type(dependencies) is not TensorBoardSessionDependencies:
            raise TypeError("dependencies 必须是精确 TensorBoardSessionDependencies")
        self.__dependencies = dependencies
        self.__repository = TensorBoardSessionRepository(data)
        self.__access = ProjectAccessRepository(data)

    def _member(self, actor: ActorContext, project_id: str) -> None:
        """校验操作者为项目成员（超管与服务身份放行）。

        Raises:
            IDORError: 匿名或非项目成员时抛出。
        """
        if type(actor) is not ActorContext or actor.is_anonymous:
            raise IDORError("未授权")
        if actor.is_superuser or actor._is_service:
            return
        try:
            self.__access.require_member(project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc

    @staticmethod
    def _owner(actor: ActorContext, row: TensorBoardSessionRecord) -> None:
        """校验操作者为会话所有者或管理员。

        Raises:
            Forbidden: 非所有者且非管理员时抛出。
        """
        if not (actor.is_superuser or actor._is_service or actor.user_id == row.owner_user_id):
            raise Forbidden("只有会话所有者或管理员可执行此操作")

    def _get(self, actor: ActorContext, session_id: str) -> TensorBoardSessionRecord:
        """按 id 读取会话并校验成员权限。

        Raises:
            NotFound: 会话不存在时抛出。
            IDORError: 非项目成员时抛出。
        """
        normalized = _canonical_uuid(session_id, field="session_id")
        row = self.__repository.get(normalized)
        if row is None:
            raise NotFound("TensorBoardSession 不存在")
        self._member(actor, row.project_id)
        return row

    def create(
        self, actor: ActorContext, *, project_id: str, logdir_object_prefix: str,
        idempotency_key: str, run_id: str | None = None, job_id: str | None = None,
        expires_seconds: int = DEFAULT_SESSION_EXPIRES_SECONDS,
    ) -> dict[str, object]:
        """建立会话，并把事件目录绑定到本会话的训练执行。

        新建会话一律解析出 ``job_id`` 后落库，保证事件目录可追溯到唯一执行。
        模型列仍允许为空，以兼容本约束之前创建、``job_id`` 为空的存量会话；
        这些存量会话不会因此获得新的目录访问能力。
        """
        project = _canonical_uuid(project_id, field="project_id")
        run = _canonical_uuid(run_id, field="run_id", nullable=True)
        job = _canonical_uuid(job_id, field="job_id", nullable=True)
        if not run and not job:
            raise ValidationError("run_id 与 job_id 至少提供一个")
        key = str(idempotency_key or "").strip()
        if not 8 <= len(key) <= 128:
            raise ValidationError("idempotency_key 长度必须在 8 到 128 之间")
        self._member(actor, project)
        bound_job_id = self.__repository.require_binding(project, run_id=run, job_id=job)
        now = self.__dependencies.now()
        try:
            row = self.__repository.create(TensorBoardSessionDraft(
                project_id=project, run_id=run, job_id=bound_job_id, owner_user_id=actor.user_id,
                logdir_object_prefix=_prefix(logdir_object_prefix, job_id=bound_job_id),
                expires_at=_expiry(now, expires_seconds), now=now,
            ), idempotency_key=key)
        except PluginConflictError as exc:
            raise Conflict("TensorBoardSession 幂等键冲突") from exc
        if row.created:
            try:
                self.__dependencies.enqueue_prepare(row.id, 0)
            except Exception as exc:
                row = self.__repository.update(row, {
                    "status": "failed", "error_message": str(exc)[:2000],
                })
            self.__dependencies.audit("training.tensorboard.session.created", actor, row.id)
        return _response(row)

    def get(self, actor: ActorContext, session_id: str) -> dict[str, object]:
        """读取单个会话详情（须为项目成员）。"""
        return _response(self._get(actor, session_id))

    def proxy_info(self, actor: ActorContext, session_id: str) -> dict[str, object]:
        """返回会话代理信息：数据摘要、可打开性、原因与访问模式。"""
        row = self._get(actor, session_id)
        now = self.__dependencies.now()
        summary = self.__repository.data_summary(row)
        expired = row.expires_at <= now
        openable = False
        reason = row.status
        if row.status == "active" and not expired:
            openable = self.__dependencies.runtime_running(row.id)
            reason = "ready" if openable else "service_not_running"
        elif expired or row.status == "expired":
            reason = "expired"
        result = _response(row)
        result.update(summary)
        result.update({
            "proxy_url": "",
            "openable": openable,
            "reason": reason,
            "metrics_available": summary["metrics_ingested"] > 0,
            "access_mode": "tensorboard_proxy" if openable else "ingested_metrics",
        })
        return result

    def list(
        self, actor: ActorContext, *, project_id: str, run_id: str | None = None,
        job_id: str | None = None, status: str | None = None, limit: int = 100,
    ) -> dict[str, object]:
        """列出项目内会话（可按 run/job/状态过滤，附所有者名称）。

        Args:
            actor: 操作者上下文。
            project_id: 项目 id。
            run_id: 可选的 run 过滤。
            job_id: 可选的 job 过滤。
            status: 可选的状态过滤。
            limit: 条数上限（1-500）。

        Returns:
            含 items 列表的字典。

        Raises:
            ValidationError: limit 或状态非法时抛出。
            IDORError: 非项目成员时抛出。
        """
        project = _canonical_uuid(project_id, field="project_id")
        self._member(actor, project)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValidationError("limit 必须在 1 到 500 之间")
        if status is not None and status not in SESSION_STATUSES:
            raise ValidationError("TensorBoardSession 状态非法")
        run = _canonical_uuid(run_id, field="run_id", nullable=True)
        job = _canonical_uuid(job_id, field="job_id", nullable=True)
        rows = list(self.__repository.list_for_project(
            project, run_id=run, job_id=job, status=status, limit=limit,
        ))
        from .identity import user_summary_map

        try:
            owners = user_summary_map(row.owner_user_id for row in rows)
        except Exception:
            owners = {}
        return {"items": [
            {**_response(row), "owner_name": owners.get(row.owner_user_id, {}).get("display_name", "")}
            for row in rows
        ]}

    def touch(self, actor: ActorContext, session_id: str) -> dict[str, object]:
        """刷新会话最近访问时间；已停止或过期会话抛 Conflict。"""
        row = self._get(actor, session_id)
        if row.status in {"stopped", "archived"}:
            raise Conflict("TensorBoard 会话已停止")
        now = self.__dependencies.now()
        if row.status == "expired" or row.expires_at <= now:
            if row.status != "expired":
                self.__repository.update(row, {"status": "expired"})
            raise Conflict("TensorBoard 会话已过期")
        return _response(self.__repository.update(row, {"last_accessed_at": now}))

    def stop(self, actor: ActorContext, session_id: str) -> dict[str, object]:
        """停止会话：撤销代理票据并停止本地服务（仅所有者或管理员）。"""
        row = self._get(actor, session_id)
        self._owner(actor, row)
        stopped = self.__repository.stop_and_revoke(row, now=self.__dependencies.now())
        if stopped.status == "stopped" and row.status != "stopped":
            self.__dependencies.stop_runtime(stopped.id)
            self.__dependencies.audit("training.tensorboard.session.stopped", actor, stopped.id)
        return _response(stopped)

    def extend(
        self, actor: ActorContext, session_id: str, *, expires_seconds: int,
    ) -> dict[str, object]:
        """延长会话有效期；expired/failed 会话重新入队 prepare。"""
        row = self._get(actor, session_id)
        self._owner(actor, row)
        if row.status in {"stopped", "archived"}:
            raise Conflict("TensorBoard 会话已停止，不可延长")
        now = self.__dependencies.now()
        changes: dict[str, object] = {
            "expires_at": _expiry(now, expires_seconds), "last_accessed_at": now,
        }
        requeue = row.status in {"expired", "failed"}
        if requeue:
            changes.update({
                "status": "preparing", "error_message": "",
                "prepare_attempt": row.prepare_attempt + 1,
            })
        updated = self.__repository.update(row, changes)
        if requeue:
            self.__dependencies.enqueue_prepare(updated.id, updated.prepare_attempt)
        return _response(updated)

    def issue_proxy_ticket(self, actor: ActorContext, session_id: str) -> dict[str, object]:
        """签发短期代理票据：仅 active 且本地服务在运行时可用。

        Returns:
            含 session_id、proxy_url、cookie_name、expires_at、max_age_seconds 的字典。

        Raises:
            Conflict: 会话未就绪、已过期或本地服务未运行时抛出。
        """
        row = self._get(actor, session_id)
        now = self.__dependencies.now()
        if row.status != "active" or row.expires_at <= now:
            raise Conflict("TensorBoard 会话尚未就绪或已过期")
        if not self.__dependencies.runtime_running(row.id):
            raise Conflict("TensorBoard 本地服务未运行")
        raw_token = f"tbp_{secrets.token_urlsafe(32)}"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        expires_at = min(row.expires_at, now + timedelta(seconds=PROXY_GRANT_TTL_SECONDS))
        self.__repository.create_grant(
            row, user_id=actor.user_id, token_hash=token_hash, expires_at=expires_at,
            now=now, idempotency_key=f"tb-grant:{token_hash}",
        )
        self.__dependencies.audit("training.tensorboard.session.accessed", actor, row.id)
        return {
            "session_id": row.id,
            "proxy_url": (
                f"/api/plugins/training-core/tensorboard-sessions/{row.id}/proxy/"
                f"?proxy_token={quote(raw_token, safe='')}"
            ),
            "cookie_name": f"sm_tb_{row.id.replace('-', '')}",
            "expires_at": expires_at.isoformat(),
            "max_age_seconds": max(1, int((expires_at - now).total_seconds())),
        }

    def authorize_proxy_ticket(
        self, session_id: str, raw_token: str,
    ) -> tuple[dict[str, object], ActorContext]:
        """校验代理票据并返回会话信息与票据对应的最终用户上下文。

        Args:
            session_id: 会话 id。
            raw_token: 原始代理票据。

        Returns:
            (会话响应字典, ActorContext) 二元组。

        Raises:
            Forbidden: 票据无效、过期或用户账户不可用时抛出。
        """
        token = str(raw_token or "").strip()
        if not token.startswith("tbp_") or len(token) > 200:
            raise Forbidden("TensorBoard 代理票据无效")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        authorized = self.__repository.authorize_grant(
            _canonical_uuid(session_id, field="session_id"),
            token_hash=token_hash,
            now=self.__dependencies.now(),
        )
        if authorized is None:
            raise Forbidden("TensorBoard 代理票据无效或已过期")
        row, grant = authorized
        # 代理路由匿名（iframe 无法携带 JWT），最终用户由票据 grant 决定；
        # 账户校验走宿主无 actor 守卫的 account_status 服务，用户摘要服务
        # 受最终用户身份守卫，匿名上下文中必然报错。
        status = self.__dependencies.user_account_status(grant.user_id)
        if type(status) is not dict or not bool(status.get("is_active", True)):
            raise Forbidden("TensorBoard 代理用户不可用")
        actor = ActorContext(user_id=grant.user_id)
        return _response(row), actor

    def sweep(self, payload: object) -> dict[str, int]:
        """周期巡检会话运行时一致性，并恢复失联的 prepare 流程。

        ``active`` 会话的本地服务进程消失（worker 重启、进程崩溃）时回退
        ``preparing`` 并重新入队 prepare；``preparing`` 会话的 claim 为空或
        超过 claim 超时（prepare 任务在 claim 后崩溃）时同样恢复。重放统一
        递增 ``prepare_attempt``，使每次重启用新的幂等键，不被首次 prepare
        的幂等锁（成功保留 24 小时）永久屏蔽。
        """
        if type(payload) is not dict or payload:
            raise ValidationError("TensorBoard session sweep payload 必须是空对象")
        now = self.__dependencies.now()
        idle_before = now - timedelta(seconds=SESSION_IDLE_TIMEOUT_SECONDS)
        expired = idle_expired = requeued = archived = 0
        newly_expired_ids: set[str] = set()
        for row in self.__repository.sweep_candidates(("preparing", "active", "failed")):
            expired_by_time = row.expires_at <= now
            expired_by_idle = row.last_accessed_at is not None and row.last_accessed_at < idle_before
            if expired_by_time or expired_by_idle:
                try:
                    self.__repository.transition_and_revoke(row, target="expired", now=now)
                except PluginConflictError:
                    continue
                self.__dependencies.stop_runtime(row.id)
                newly_expired_ids.add(row.id)
                expired += 1
                idle_expired += int(expired_by_idle)
                continue
            claim_stale = (
                not row.prepare_claim_token
                or row.prepare_claimed_at is None
                or row.prepare_claimed_at <= now - PREPARE_CLAIM_TIMEOUT
            )
            needs_reprepare = (
                (row.status == "active" and not self.__dependencies.runtime_running(row.id))
                or (row.status == "preparing" and claim_stale)
            )
            if needs_reprepare:
                try:
                    updated = self.__repository.update(row, {
                        "status": "preparing", "error_message": "",
                        "prepare_claim_token": "", "prepare_claimed_at": None,
                        "prepare_attempt": row.prepare_attempt + 1,
                    })
                except PluginConflictError:
                    continue
                self.__dependencies.enqueue_prepare(updated.id, updated.prepare_attempt)
                requeued += 1
        archive_before = now - timedelta(seconds=MAX_SESSION_EXPIRES_SECONDS)
        for row in self.__repository.archive_candidates(before=archive_before):
            if row.id in newly_expired_ids:
                continue
            try:
                self.__repository.transition_and_revoke(row, target="archived", now=now)
            except PluginConflictError:
                continue
            archived += 1
        deleted_grants = self.__repository.delete_expired_grants(now=now)
        return {
            "expired": expired,
            "idle_expired": idle_expired,
            "requeued": requeued,
            "archived": archived,
            "deleted_grants": deleted_grants,
        }


__all__ = (
    "TensorBoardSessionDependencies", "TensorBoardSessionV3Service",
)
