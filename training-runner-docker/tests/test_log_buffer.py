"""backend.services.log_buffer 日志缓冲区的刷盘行为测试。"""
from __future__ import annotations

import pytest


def _make_flush_recorder():
    """构造记录刷盘调用的替身函数。

    Returns:
        tuple: (调用记录列表, 刷盘函数)，刷盘函数返回伪对象键。
    """
    calls = []
    def flush_fn(stream, offset, data):
        """记录一次刷盘调用并返回伪对象键。"""
        calls.append({"stream": stream, "offset": offset, "data": bytes(data)})
        return f"s3/{stream}/{offset}.bin"
    return calls, flush_fn


def test_append_and_pending_bytes(fake_clock):
    """追加数据后待刷字节数累计，未刷盘前偏移保持为 0。"""
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    buf.append(b"hello")
    assert buf.pending_bytes == 5
    assert buf.offset == 0  # 尚未刷盘


def test_flush_by_size_threshold(fake_clock):
    """达到字节阈值时触发刷盘并推进偏移。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=10, flush_interval_seconds=60, clock=fake_clock,
    )
    buf.append(b"123456789X")  # 恰好等于阈值
    r = buf.maybe_flush()
    assert r is not None
    assert r["size"] == 10
    assert calls[0]["data"] == b"123456789X"
    assert buf.offset == 10
    assert buf.pending_bytes == 0


def test_flush_by_time_interval(fake_clock):
    """未到时间间隔不刷盘，超过间隔后按时间触发刷盘。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=10_000, flush_interval_seconds=10, clock=fake_clock,
    )
    buf.append(b"tiny")
    assert buf.maybe_flush() is None  # 时间未到
    fake_clock.tick(11)
    r = buf.maybe_flush()
    assert r is not None
    assert calls[0]["data"] == b"tiny"


def test_no_flush_when_buffer_empty(fake_clock):
    """缓冲区为空时无论过多久都不产生刷盘调用。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    assert buf.maybe_flush() is None
    fake_clock.tick(100)
    assert buf.maybe_flush() is None
    assert calls == []


def test_offset_increments_monotonically(fake_clock):
    """多次刷盘的偏移量单调递增且不重叠。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=5, flush_interval_seconds=60, clock=fake_clock,
    )
    buf.append(b"AAAAA")
    buf.maybe_flush()
    buf.append(b"BBBBB")
    buf.maybe_flush()
    assert [c["offset"] for c in calls] == [0, 5]
    assert buf.offset == 10


def test_force_flush_ignores_thresholds(fake_clock):
    """强制刷盘忽略字节与时间阈值，立即落盘。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=1_000_000, flush_interval_seconds=1_000_000,
        clock=fake_clock,
    )
    buf.append(b"x")
    r = buf.force_flush()
    assert r is not None
    assert calls[0]["data"] == b"x"


def test_close_flushes_remaining_and_blocks_writes(fake_clock):
    """关闭时刷盘剩余数据，此后追加写入被拒绝。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    buf.append(b"abc")
    r = buf.close()
    assert r is not None
    assert calls[0]["data"] == b"abc"
    assert buf.closed is True
    with pytest.raises(RuntimeError):
        buf.append(b"more")


def test_close_no_data_returns_none(fake_clock):
    """无数据时关闭不产生刷盘结果，仅标记已关闭。"""
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    assert buf.close() is None
    assert buf.closed is True


def test_initial_offset_respected(fake_clock):
    """初始偏移生效，刷盘结果报告正确的旧偏移与新偏移。"""
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=1, flush_interval_seconds=60,
        initial_offset=42, clock=fake_clock,
    )
    buf.append(b"X")
    r = buf.maybe_flush()
    assert r["offset"] == 42
    assert r["new_offset"] == 43


def test_invalid_stream_rejected(fake_clock):
    """非法日志流名称在构造时被拒绝。"""
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    with pytest.raises(ValueError):
        LogBuffer("job-1", "weird", flush_fn, clock=fake_clock)


def test_flush_failure_preserves_buffer(fake_clock):
    """刷盘失败时缓冲区保留数据，下一次可重试。"""
    from backend.services.log_buffer import LogBuffer

    def bad_flush(stream, offset, data):
        """模拟对象存储不可用，刷盘直接抛错。"""
        raise RuntimeError("s3 down")

    buf = LogBuffer(
        "job-1", "stdout", bad_flush,
        flush_bytes_threshold=2, flush_interval_seconds=60, clock=fake_clock,
    )
    buf.append(b"hi")
    with pytest.raises(RuntimeError):
        buf.maybe_flush()
    # 缓冲区仍持有这些字节，下次尝试可以重试
    assert buf.pending_bytes == 2
    assert buf.offset == 0
