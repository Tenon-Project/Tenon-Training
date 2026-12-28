"""Wheelhouse 构建日志汇聚、实时推送与历史读取。

构建在 worker 进程内执行，pip 的 stdout/stderr 经宿主
``packages.build_wheelhouse`` 的 ``on_output`` 回调逐块送到这里：

- 累积到有界缓冲区（超出上限后停止追加并标记 truncated）；
- 按时间/大小节流推送到 ``plugin/training-core/wheelhouse/<build_id>`` SSE 流；
- 定期把完整快照写入对象存储，供页面刷新后或构建结束后回看历史。

日志正文与实时事件都不含凭证：pip 输出本身就是公开的依赖解析结果，
但对象键仍按 ``project_id`` 隔离，读取前必须复核项目成员身份。
"""
from __future__ import annotations

import json
import time
from typing import Optional

from src.plugin_sdk import Log

from ..exceptions import NotFound
from ..repositories.wheelhouses import WheelhouseBuildRecord


WHEELHOUSE_LOG_STREAM_PREFIX = 'wheelhouse'
WHEELHOUSE_LOG_EVENT = 'training.wheelhouse.log'
WHEELHOUSE_STATUS_EVENT = 'training.wheelhouse.status'

# 单次构建日志上限：pip 解析上百个依赖通常不超过数百 KB。
MAX_LOG_CHARS = 512 * 1024
# 推送节流：每 200ms 或累计 4KiB 才发一次，避免逐行刷 Channel Layer。
_PUSH_INTERVAL_SECONDS = 0.2
_PUSH_MIN_CHARS = 4096
# 快照落盘节流：大幅降低对象存储写入次数。
_SNAPSHOT_INTERVAL_SECONDS = 3.0
_LOG_CONTENT_TYPE = 'application/json'
_TERMINAL_STATUSES = frozenset({'ready', 'failed'})


def log_object_key(build: WheelhouseBuildRecord) -> str:
    """构建日志快照的对象键；按项目隔离，避免跨项目枚举。"""
    return f'env-wheelhouse-logs/{build.project_id}/{build.id}.json'


def stream_id_for_build(build: WheelhouseBuildRecord) -> str:
    """实时流本地 ID（不含 ``plugin/<id>/`` 前缀）。"""
    return f'{WHEELHOUSE_LOG_STREAM_PREFIX}/{build.id}'


class WheelhouseBuildLogSink:
    """把 pip 增量输出汇聚为可回看日志，并节流推送到实时流。

    实例只在一次构建内使用；``feed`` 由宿主 ``on_output`` 在构建线程内
    同步调用，因此内部状态不需要额外加锁。
    """

    __slots__ = (
        '__plugin', '__build', '__chunks', '__length', '__truncated',
        '__seq', '__pending', '__last_push', '__last_snapshot', '__stream_opened',
    )

    def __init__(self, plugin: object | None, build: WheelhouseBuildRecord) -> None:
        """``plugin`` 为承载实时流与对象存储的插件实例；不可用时可为 None。"""
        self.__plugin = plugin
        self.__build = build
        self.__chunks: list[str] = []
        self.__length = 0
        self.__truncated = False
        self.__seq = 0
        self.__pending: list[str] = []
        self.__last_push = 0.0
        self.__last_snapshot = 0.0
        self.__stream_opened = False

    @property
    def text(self) -> str:
        """当前累积的日志正文。"""
        return ''.join(self.__chunks)

    @property
    def truncated(self) -> bool:
        """是否因超过上限丢弃过输出。"""
        return self.__truncated

    def feed(self, _stream: str, text: str) -> None:
        """接收一段 pip 输出（宿主回调，同步执行）。

        缓冲是尾部窗口：超过上限时丢弃最旧的内容而不是截断最新的。
        pip 的失败原因（``ERROR: ...``、Traceback）总在输出末尾，丢头部
        才能让用户看到真正原因。
        """
        if not text:
            return
        self.__chunks.append(text)
        self.__length += len(text)
        if self.__length > MAX_LOG_CHARS:
            self.__truncated = True
            self._trim_to_limit()
        self.__pending.append(text)
        self._maybe_flush()

    def _trim_to_limit(self) -> None:
        """丢弃最旧的片段，直到总长度回到上限以内。"""
        excess = self.__length - MAX_LOG_CHARS
        while excess > 0 and self.__chunks:
            head = self.__chunks[0]
            if len(head) <= excess:
                self.__chunks.pop(0)
                self.__length -= len(head)
                excess -= len(head)
            else:
                self.__chunks[0] = head[excess:]
                self.__length -= excess
                excess = 0

    def _maybe_flush(self) -> None:
        """按时间与累计量节流：到期则推送待推送文本，快照到期则落盘。"""
        now = time.monotonic()
        pending_chars = sum(len(item) for item in self.__pending)
        due = (
            now - self.__last_push >= _PUSH_INTERVAL_SECONDS
            or pending_chars >= _PUSH_MIN_CHARS
        )
        if due:
            self.flush_push(now=now)
        if now - self.__last_snapshot >= _SNAPSHOT_INTERVAL_SECONDS:
            self.persist_snapshot()

    def flush_push(self, *, now: Optional[float] = None) -> None:
        """把待推送文本作为一条事件发出；失败只降级为日志。"""
        if not self.__pending:
            return
        text = ''.join(self.__pending)
        self.__pending.clear()
        self.__last_push = time.monotonic() if now is None else now
        try:
            stream_id = self._ensure_stream()
            self.__seq += 1
            self.__plugin.host_push_realtime_event(
                stream_id,
                WHEELHOUSE_LOG_EVENT,
                {
                    'build_id': self.__build.id,
                    'env_preset_version_id': self.__build.env_preset_version_id,
                    'text': text,
                    'truncated': self.__truncated,
                },
                seq=self.__seq,
            )
        except Exception as exc:
            Log.debug(
                f'[training-core/wheelhouse] 日志推送失败 build={self.__build.id}: '
                f'{type(exc).__name__}: {exc}'
            )

    def persist_snapshot(self, *, status: str = '') -> None:
        """把当前完整日志快照写入对象存储（覆盖写，幂等）。

        ``status`` 缺省取 sink 持有记录的构建状态；``finish()`` 会显式传入
        终态，避免快照里留下 claim 时的过期状态。
        """
        self.__last_snapshot = time.monotonic()
        payload = {
            'build_id': self.__build.id,
            'status': status or self.__build.status,
            'seq': self.__seq,
            'truncated': self.__truncated,
            'text': self.text,
        }
        try:
            self.__plugin.host_storage_write(
                log_object_key(self.__build),
                json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                content_type=_LOG_CONTENT_TYPE,
            )
        except Exception as exc:
            Log.warning(
                f'[training-core/wheelhouse] 日志快照写入失败 build={self.__build.id}: '
                f'{type(exc).__name__}: {exc}'
            )

    def finish(self, *, status: str, error_message: str = '') -> None:
        """构建结束：冲刷剩余输出、落最终快照、推送终态并关闭流。

        ``plugin`` 为 None（插件实例不可用）时无法推送，直接返回：
        此时数据库状态已写入，前端重读版本列表即可看到失败。
        """
        if self.__plugin is None:
            return
        self.flush_push()
        self.persist_snapshot(status=status)
        try:
            stream_id = self._ensure_stream()
            self.__seq += 1
            self.__plugin.host_push_realtime_event(
                stream_id,
                WHEELHOUSE_STATUS_EVENT,
                {
                    'build_id': self.__build.id,
                    'env_preset_version_id': self.__build.env_preset_version_id,
                    'status': status,
                    'error_message': str(error_message or '')[:1000],
                },
                seq=self.__seq,
            )
        except Exception as exc:
            Log.debug(
                f'[training-core/wheelhouse] 终态事件推送失败 build={self.__build.id}: '
                f'{type(exc).__name__}: {exc}'
            )
        self.close_stream()

    def close_stream(self) -> None:
        """注销实时流；幂等，失败只记 debug 日志。"""
        if not self.__stream_opened:
            return
        try:
            self.__plugin.host_close_realtime_stream(stream_id_for_build(self.__build))
        except Exception as exc:
            Log.debug(
                f'[training-core/wheelhouse] 关闭实时流失败 build={self.__build.id}: '
                f'{type(exc).__name__}: {exc}'
            )
        self.__stream_opened = False

    def _ensure_stream(self) -> str:
        """惰性注册实时流；已存在时复用（多进程重复打开视为成功）。"""
        stream_id = stream_id_for_build(self.__build)
        if self.__stream_opened:
            return stream_id
        try:
            self.__plugin.host_open_realtime_stream(
                stream_id,
                owner_actor_context={
                    'user_id': int(self.__build.created_by_id or 0),
                    'username': '',
                    'is_superuser': False,
                },
                transport='sse',
                metadata={
                    'build_id': self.__build.id,
                    'env_preset_version_id': self.__build.env_preset_version_id,
                    'project_id': self.__build.project_id,
                },
                # 构建日志对该项目所有成员可见；订阅前由票据端点复核项目归属。
                shared=True,
            )
        except ValueError as exc:
            message = str(exc).lower()
            if 'already exists' not in message and '流已存在' not in str(exc):
                raise
        self.__stream_opened = True
        return stream_id


def read_build_log(plugin, build: WheelhouseBuildRecord) -> dict[str, object]:
    """读取构建日志快照；不存在时返回空日志而非报错。"""
    empty = {
        'build_id': build.id,
        'status': build.status,
        'seq': 0,
        'truncated': False,
        'text': '',
        'error_message': build.error_message,
    }
    try:
        # 上限按 UTF-8 最坏情况（每字符 4 字节）加 JSON 转义与字段开销。
        raw = plugin.host_storage_read(
            log_object_key(build), max_bytes=MAX_LOG_CHARS * 6 + 64 * 1024,
        )
    except Exception as exc:
        Log.debug(
            f'[training-core/wheelhouse] 读取日志快照失败 build={build.id}: '
            f'{type(exc).__name__}'
        )
        return empty
    if not raw:
        return empty
    try:
        payload = json.loads(bytes(raw).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return empty
    if not isinstance(payload, dict):
        return empty
    text = payload.get('text')
    seq = payload.get('seq')
    return {
        'build_id': build.id,
        'status': build.status,
        'seq': int(seq) if isinstance(seq, int) and seq >= 0 else 0,
        'truncated': bool(payload.get('truncated')),
        'text': text if isinstance(text, str) else '',
        'error_message': build.error_message,
    }


def issue_log_stream_ticket(plugin, actor, build: WheelhouseBuildRecord) -> dict[str, object]:
    """为指定构建签发一次性 SSE 订阅票据。

    构建已进入终态时拒绝：此时没有进程会再推送事件，订阅只会空转。
    """
    if build.status in _TERMINAL_STATUSES:
        raise NotFound('构建已结束，请直接读取历史日志')
    sink_stream = stream_id_for_build(build)
    try:
        plugin.host_open_realtime_stream(
            sink_stream,
            owner_actor_context={
                'user_id': int(actor.user_id),
                'username': '',
                'is_superuser': bool(actor.is_superuser),
            },
            transport='sse',
            metadata={
                'build_id': build.id,
                'env_preset_version_id': build.env_preset_version_id,
                'project_id': build.project_id,
            },
            shared=True,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if 'already exists' not in message and '流已存在' not in str(exc):
            raise
    ticket = plugin.host_issue_stream_subscription_ticket(
        sink_stream,
        {'user_id': int(actor.user_id), 'is_superuser': bool(actor.is_superuser)},
    )
    return {
        'url': str(ticket.url),
        'expires_at': int(ticket.expires_at),
        'stream_id': sink_stream,
    }


__all__ = (
    'MAX_LOG_CHARS',
    'WHEELHOUSE_LOG_EVENT',
    'WHEELHOUSE_STATUS_EVENT',
    'WheelhouseBuildLogSink',
    'issue_log_stream_ticket',
    'log_object_key',
    'read_build_log',
    'stream_id_for_build',
)
