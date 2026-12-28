"""log_buffer — 容器日志缓冲（无线程版本）。

设计原则：本插件运行在宿主 worker 单线程上下文中（沙箱禁止 threading），
因此 LogBuffer 不带锁。每个 worker 周期 tick 持有 buffer 实例（短生命周期），
追加 + 检查阈值 + flush 都同步执行。

flush_fn(stream, offset, data) -> object_key
"""
from __future__ import annotations

import time
from typing import Callable, Optional


from src.plugin_sdk.validation import MAX_KWARGS_SERIALIZED_BYTES

FLUSH_BYTES_THRESHOLD = MAX_KWARGS_SERIALIZED_BYTES // 2
FLUSH_INTERVAL_SECONDS = 10


class LogBuffer:
    """单 stream 日志缓冲（非线程安全；worker 单线程持有）。"""

    def __init__(
        self,
        job_id: str,
        stream: str,
        flush_fn: Callable[[str, int, bytes], str],
        *,
        flush_bytes_threshold: int = FLUSH_BYTES_THRESHOLD,
        flush_interval_seconds: int = FLUSH_INTERVAL_SECONDS,
        initial_offset: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        """初始化日志缓冲。

        Args:
            job_id: 任务 ID。
            stream: 日志流，stdout 或 stderr。
            flush_fn: 刷盘回调 (stream, offset, data) -> object_key。
            flush_bytes_threshold: 字节刷盘阈值（上限为常量阈值）。
            flush_interval_seconds: 时间刷盘间隔秒数。
            initial_offset: 起始偏移。
            clock: 单调时钟函数。

        Raises:
            ValueError: 参数非法时。
        """
        if stream not in ("stdout", "stderr"):
            raise ValueError(f"stream 必须是 stdout/stderr: {stream!r}")
        if flush_bytes_threshold <= 0:
            raise ValueError("flush_bytes_threshold 必须 > 0")
        if flush_interval_seconds <= 0:
            raise ValueError("flush_interval_seconds 必须 > 0")
        if initial_offset < 0:
            raise ValueError("initial_offset 必须 >= 0")
        self.job_id = job_id
        self.stream = stream
        self._flush_fn = flush_fn
        self._flush_bytes_threshold = min(flush_bytes_threshold, FLUSH_BYTES_THRESHOLD)
        self._flush_interval_seconds = flush_interval_seconds
        self._clock = clock
        self._buffer = bytearray()
        self._offset = int(initial_offset)
        self._last_flush_ts = clock()
        self._closed = False
        self._pending_flush: bytes | None = None

    @property
    def offset(self) -> int:
        """当前已刷盘的累计字节偏移。"""
        return self._offset

    @property
    def pending_bytes(self) -> int:
        """缓冲区中待刷盘的字节数。"""
        return len(self._buffer)

    @property
    def closed(self) -> bool:
        """缓冲是否已关闭。"""
        return self._closed

    def append(self, data: bytes) -> None:
        """追加日志字节到缓冲区；空数据忽略，已关闭时拒绝。

        Raises:
            TypeError: data 不是 bytes/bytearray 时。
            RuntimeError: 缓冲已关闭时。
        """
        if not data:
            return
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError(f"append data 必须是 bytes: {type(data).__name__}")
        if self._closed:
            raise RuntimeError("LogBuffer 已关闭")
        self._buffer.extend(data)

    def should_flush(self) -> bool:
        """判断是否达到刷盘条件（字节阈值或时间间隔）。"""
        if self._closed or not self._buffer:
            return False
        if len(self._buffer) >= self._flush_bytes_threshold:
            return True
        if self._clock() - self._last_flush_ts >= self._flush_interval_seconds:
            return True
        return False

    def maybe_flush(self) -> Optional[dict]:
        """按阈值与间隔决定是否刷盘；未触发时返回 None。"""
        if self._closed or not self._buffer:
            return None
        if (
            len(self._buffer) < self._flush_bytes_threshold
            and self._clock() - self._last_flush_ts < self._flush_interval_seconds
        ):
            return None
        return self._do_flush()

    def force_flush(self) -> Optional[dict]:
        """强制刷盘全部缓冲；缓冲为空时返回 None。"""
        if not self._buffer:
            return None
        return self._do_flush(force=True)

    def close(self) -> Optional[dict]:
        """关闭缓冲：循环强制刷盘直至清空，返回最后一次刷盘结果。"""
        if self._closed:
            return None
        result = None
        if self._buffer:
            while self._buffer:
                result = self._do_flush(force=True)
        self._closed = True
        return result

    def _do_flush(self, *, force: bool = False) -> Optional[dict]:
        """刷盘入口：存在待确认数据时先提交，否则准备新的刷盘切片。"""
        if self._pending_flush is not None:
            data_bytes = self._pending_flush
            cutoff = len(data_bytes)
        else:
            return self._prepare_flush(force=force)
        return self._commit_flush(data_bytes, cutoff)

    def _prepare_flush(self, *, force: bool) -> Optional[dict]:
        """按阈值截取刷盘切片；非强制时裁剪到 UTF-8 字符边界。"""
        cutoff = min(len(self._buffer), self._flush_bytes_threshold)
        if cutoff < 4 and self._buffer[0] >= 0xC2:
            width = 2 if self._buffer[0] < 0xE0 else 3 if self._buffer[0] < 0xF0 else 4
            cutoff = min(len(self._buffer), max(width, cutoff))
        data_bytes = bytes(self._buffer[:cutoff])
        if not (force and cutoff == len(self._buffer)):
            try:
                data_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                if exc.reason == "unexpected end of data" and exc.end == len(data_bytes):
                    cutoff = exc.start
                    data_bytes = data_bytes[:cutoff]
        if not data_bytes:
            return None
        self._pending_flush = data_bytes
        return self._commit_flush(data_bytes, cutoff)

    def _commit_flush(self, data_bytes: bytes, cutoff: int) -> dict:
        """提交刷盘：调用 flush_fn 落盘后移除已写字节并推进偏移。"""
        write_offset = self._offset
        try:
            object_key = self._flush_fn(self.stream, write_offset, data_bytes)
        except Exception:
            self._last_flush_ts = self._clock()
            raise
        size = len(data_bytes)
        del self._buffer[:cutoff]
        self._pending_flush = None
        self._offset += size
        self._last_flush_ts = self._clock()
        return {
            "stream": self.stream,
            "offset": write_offset,
            "size": size,
            "new_offset": self._offset,
            "object_key": str(object_key or ""),
        }


__all__ = [
    "LogBuffer",
    "FLUSH_BYTES_THRESHOLD",
    "FLUSH_INTERVAL_SECONDS",
]
