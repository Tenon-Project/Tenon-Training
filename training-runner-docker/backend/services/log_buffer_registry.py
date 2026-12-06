"""log_buffer_registry — 跨 tick 持久化 LogBuffer（B6 修复）。

问题背景：``monitor_tick_handler`` 原本每个 tick 都新建 LogBuffer 实例，
导致 ``_last_flush_ts`` 每 5s 重置为当前 tick 起始时刻。由于 tick 间隔(5s)
小于 ``FLUSH_INTERVAL_SECONDS``(10s)，低速日志（<100KB/tick）的时间阈值
永不满足，运行期间永不刷盘，只在终态被 ``force_flush`` 一次性刷出。

修复方案：按 ``handle_id`` 缓存 LogBuffer 实例，让其生命周期 == exec handle
生命周期（launch 时首次 get_or_create，终态时 close + drop）。这样 LogBuffer
内置的 10s 时间阈值自然生效：第 1 个 tick append、第 2 个 tick(5s 后)
``maybe_flush`` 时间仍不足、第 3 个 tick(10s 后) 命中时间阈值 → 运行时刷盘。

线程安全：本插件运行在宿主 worker 单线程上下文中（沙箱禁止 threading），
registry 不带锁。``monitor_tick_handler`` 是唯一访问入口。
"""
from __future__ import annotations

from typing import Callable, Optional

from src.plugin_sdk import Log

from .log_buffer import LogBuffer


# 模块级 registry：handle_id -> {stream: LogBuffer}
# 只在进程内存中，worker 单线程访问，无锁安全。
_buffers: dict[str, dict[str, LogBuffer]] = {}


def get_or_create(
    handle_id: str,
    job_id: str,
    stream: str,
    flush_fn: Callable[[str, int, bytes], str],
    *,
    initial_offset: int = 0,
    flush_bytes_threshold: int = None,
    flush_interval_seconds: int = None,
    clock: Callable[[], float] = None,
) -> LogBuffer:
    """获取或创建跨 tick 持久化的 LogBuffer。

    若 buffer 已存在且未关闭，直接复用（保留累积的 buffer 内容与
    ``_last_flush_ts``，使时间阈值能跨 tick 生效）。

    若 buffer 已被关闭（终态后残留），则重建一个全新的实例。

    若 buffer 不存在，按 ``initial_offset`` 创建新实例。

    其它可选的 LogBuffer 构造参数（``flush_bytes_threshold`` /
    ``flush_interval_seconds`` / ``clock``）仅在新创建时生效，
    复用现有 buffer 时被忽略，避免每 tick 重置阈值配置。
    """
    extra_kwargs = {}
    if flush_bytes_threshold is not None:
        extra_kwargs['flush_bytes_threshold'] = flush_bytes_threshold
    if flush_interval_seconds is not None:
        extra_kwargs['flush_interval_seconds'] = flush_interval_seconds
    if clock is not None:
        extra_kwargs['clock'] = clock

    streams = _buffers.get(handle_id)
    if streams is not None:
        buf = streams.get(stream)
        if buf is not None and not buf.closed:
            return buf
        buf = LogBuffer(
            job_id=job_id,
            stream=stream,
            flush_fn=flush_fn,
            initial_offset=initial_offset,
            **extra_kwargs,
        )
        streams[stream] = buf
        return buf

    buf = LogBuffer(
        job_id=job_id,
        stream=stream,
        flush_fn=flush_fn,
        initial_offset=initial_offset,
        **extra_kwargs,
    )
    _buffers[handle_id] = {stream: buf}
    return buf


def get(handle_id: str, stream: str) -> Optional[LogBuffer]:
    """获取已存在的 LogBuffer，不存在返回 None。"""
    streams = _buffers.get(handle_id)
    if streams is None:
        return None
    return streams.get(stream)


def drop(handle_id: str) -> None:
    """移除某 handle 的所有 buffer（终态清理时调用）。"""
    _buffers.pop(handle_id, None)


def close_and_drop(handle_id: str) -> None:
    """关闭并移除某 handle 的所有 buffer（终态 force_flush 后调用）。

    对每个 buffer 调用 ``force_flush``（内部已 no-op 空缓冲），
    再从 registry 移除，避免 handle 移出 active set 后 buffer 残留。
    """
    streams = _buffers.pop(handle_id, None)
    if streams is None:
        return
    for stream_name, buf in streams.items():
        if not buf.closed:
            try:
                buf.force_flush()
            except Exception as exc:
                Log.warning(
                    f"[training-runner-docker] log buffer force_flush failed "
                    f"handle={handle_id} stream={stream_name}: {exc}"
                )


def clear() -> None:
    """清空所有 buffer（测试 seam）。"""
    _buffers.clear()


__all__ = [
    "get_or_create",
    "get",
    "drop",
    "close_and_drop",
    "clear",
]
