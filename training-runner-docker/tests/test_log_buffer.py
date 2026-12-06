"""Tests for backend.services.log_buffer."""
from __future__ import annotations

import pytest


def _make_flush_recorder():
    calls = []
    def flush_fn(stream, offset, data):
        calls.append({"stream": stream, "offset": offset, "data": bytes(data)})
        return f"s3/{stream}/{offset}.bin"
    return calls, flush_fn


def test_append_and_pending_bytes(fake_clock):
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    buf.append(b"hello")
    assert buf.pending_bytes == 5
    assert buf.offset == 0  # not flushed yet


def test_flush_by_size_threshold(fake_clock):
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=10, flush_interval_seconds=60, clock=fake_clock,
    )
    buf.append(b"123456789X")  # exactly threshold
    r = buf.maybe_flush()
    assert r is not None
    assert r["size"] == 10
    assert calls[0]["data"] == b"123456789X"
    assert buf.offset == 10
    assert buf.pending_bytes == 0


def test_flush_by_time_interval(fake_clock):
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer(
        "job-1", "stdout", flush_fn,
        flush_bytes_threshold=10_000, flush_interval_seconds=10, clock=fake_clock,
    )
    buf.append(b"tiny")
    assert buf.maybe_flush() is None  # too soon
    fake_clock.tick(11)
    r = buf.maybe_flush()
    assert r is not None
    assert calls[0]["data"] == b"tiny"


def test_no_flush_when_buffer_empty(fake_clock):
    from backend.services.log_buffer import LogBuffer

    calls, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    assert buf.maybe_flush() is None
    fake_clock.tick(100)
    assert buf.maybe_flush() is None
    assert calls == []


def test_offset_increments_monotonically(fake_clock):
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
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    buf = LogBuffer("job-1", "stdout", flush_fn, clock=fake_clock)
    assert buf.close() is None
    assert buf.closed is True


def test_initial_offset_respected(fake_clock):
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
    from backend.services.log_buffer import LogBuffer

    _, flush_fn = _make_flush_recorder()
    with pytest.raises(ValueError):
        LogBuffer("job-1", "weird", flush_fn, clock=fake_clock)


def test_flush_failure_preserves_buffer(fake_clock):
    from backend.services.log_buffer import LogBuffer

    def bad_flush(stream, offset, data):
        raise RuntimeError("s3 down")

    buf = LogBuffer(
        "job-1", "stdout", bad_flush,
        flush_bytes_threshold=2, flush_interval_seconds=60, clock=fake_clock,
    )
    buf.append(b"hi")
    with pytest.raises(RuntimeError):
        buf.maybe_flush()
    # buffer still holds the bytes (next attempt can retry)
    assert buf.pending_bytes == 2
    assert buf.offset == 0
