"""TensorBoard 纯 Python 解析器测试。

通过手动构造 TFRecord 帧 + Event protobuf wire 字节验证解析能力，
不依赖 TensorFlow/tensorboard 库。
"""

from __future__ import annotations

import struct

from backend.services import tensorboard_parser as P


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _tag(field: int, wire_type: int) -> bytes:
    return _varint((field << 3) | wire_type)


def _length_delimited(field: int, payload: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(payload)) + payload


def _fixed32(field: int, value: float) -> bytes:
    return _tag(field, 5) + struct.pack('<f', value)


def _fixed64(field: int, value: float) -> bytes:
    return _tag(field, 1) + struct.pack('<d', value)


def _varint_field(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _make_value(tag: str, *, simple: float | None = None, float_tensor: float | None = None, double_tensor: float | None = None, tensor_bytes: bytes | None = None) -> bytes:
    payload = bytearray()
    payload += _length_delimited(1, tag.encode('utf-8'))
    if simple is not None:
        payload += _fixed32(2, simple)
    if float_tensor is not None:
        tensor = bytearray()
        tensor += _varint_field(1, 1)  # dtype = DT_FLOAT
        tensor += _length_delimited(2, b'')  # scalar TensorShape (empty)
        tensor += _length_delimited(6, struct.pack('<f', float_tensor))  # tensor_content
        payload += _length_delimited(8, bytes(tensor))
    elif double_tensor is not None:
        tensor = bytearray()
        tensor += _varint_field(1, 2)  # dtype = DT_DOUBLE
        tensor += _length_delimited(2, b'')
        tensor += _length_delimited(6, struct.pack('<d', double_tensor))
        payload += _length_delimited(8, bytes(tensor))
    elif tensor_bytes is not None:
        payload += _length_delimited(8, tensor_bytes)
    return bytes(payload)


def _make_summary(values: list[bytes]) -> bytes:
    payload = bytearray()
    for value in values:
        payload += _length_delimited(1, value)
    return bytes(payload)


def _make_event(wall_time: float, step: int, summary: bytes | None = None) -> bytes:
    payload = bytearray()
    payload += _fixed64(1, wall_time)
    payload += _varint_field(2, step)
    if summary is not None:
        payload += _length_delimited(5, summary)
    return bytes(payload)


def _frame(payload: bytes) -> bytes:
    length = len(payload)
    length_crc = P._mask(P._crc32c(struct.pack('<Q', length)))
    data_crc = P._mask(P._crc32c(payload))
    return struct.pack('<Q', length) + struct.pack('<I', length_crc) + payload + struct.pack('<I', data_crc)


def _make_event_file(events: list[bytes]) -> bytes:
    out = bytearray()
    for event in events:
        out += _frame(event)
    return bytes(out)


def test_parses_legacy_simple_value_scalars():
    summary = _make_summary([
        _make_value('loss', simple=0.8),
        _make_value('acc', simple=0.7),
    ])
    file_bytes = _make_event_file([
        _make_event(1700000000.0, 1, summary),
        _make_event(1700000001.0, 2, _make_summary([_make_value('loss', simple=0.6)])),
    ])
    parsed = P.parse_event_bytes(file_bytes)
    assert parsed.records_read == 2
    assert len(parsed.scalars) == 3
    loss_samples = [s for s in parsed.scalars if s.tag == 'loss']
    assert abs(loss_samples[0].value - 0.8) < 1e-6 and loss_samples[0].step == 1
    assert abs(loss_samples[1].value - 0.6) < 1e-6 and loss_samples[1].step == 2
    assert parsed.first_wall_time == 1700000000.0
    assert parsed.last_wall_time == 1700000001.0
    assert parsed.last_step == 2


def test_parses_v2_float_and_double_tensor_scalars():
    summary = _make_summary([
        _make_value('train/loss', float_tensor=0.123),
        _make_value('val/loss', double_tensor=0.987),
    ])
    file_bytes = _make_event_file([_make_event(1700000002.0, 5, summary)])
    parsed = P.parse_event_bytes(file_bytes)
    assert len(parsed.scalars) == 2
    train = [s for s in parsed.scalars if s.tag == 'train/loss'][0]
    val = [s for s in parsed.scalars if s.tag == 'val/loss'][0]
    assert abs(train.value - 0.123) < 1e-5
    assert abs(val.value - 0.987) < 1e-9


def test_tolerates_truncated_half_written_file():
    summary = _make_summary([_make_value('loss', simple=0.5)])
    full = _make_event_file([_make_event(1700000000.0, 1, summary)])
    # 截断最后 3 字节，模拟半写
    truncated = full[:-3]
    parsed = P.parse_event_bytes(truncated)
    assert parsed.records_read == 1
    assert len(parsed.scalars) == 1


def test_detects_hparams_and_profiler_tags_without_full_struct_decode():
    summary = _make_summary([
        _make_value('_hparams_/session_start_info', tensor_bytes=b'\x00'),
        _make_value('_hparams_/experiment', tensor_bytes=b'\x00'),
        _make_value('train/.profiler', tensor_bytes='/runs/trace.json'.encode('utf-8')),
        _make_value('loss', simple=0.4),
    ])
    file_bytes = _make_event_file([_make_event(1700000000.0, 3, summary)])
    parsed = P.parse_event_bytes(file_bytes)
    assert len(parsed.scalars) == 1
    hparam_kinds = sorted(h.kind for h in parsed.hparam_events)
    assert hparam_kinds == ['experiment', 'session_start_info']
    assert len(parsed.profiler_events) == 1
    assert parsed.profiler_events[0].file_path.endswith('trace.json')


def test_rank_from_filename():
    assert P.rank_from_filename('events.out.tfevents.1700000000.host.1') == 1
    assert P.rank_from_filename('events.out.tfevents.1700000000.host.7.v2') == 7
    assert P.rank_from_filename('events.out.tfevents.1700000000.host') == 0
    assert P.rank_from_filename('not-an-event-file') == 0


def test_wall_time_to_datetime_is_utc_aware():
    dt = P.wall_time_to_datetime(1700000000.0)
    assert dt.tzinfo is not None
    assert dt.year == 2023