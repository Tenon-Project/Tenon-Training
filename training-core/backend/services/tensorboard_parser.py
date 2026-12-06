"""纯 Python TensorBoard event 文件解析器。

目标：在服务端解析 Runner/Node 上传到对象存储的 ``events.out.tfevents.*`` 文件，
提取 scalars、HParams、Profiler summary，**不依赖 TensorFlow / tensorboard 库**。

参考（Apache-2.0）：
- TensorBoard ``event_accumulator`` 的 event 读取与 ``crc_check``。
- TFRecord 帧格式：``[uint64 length][uint32 masked_crc_length][payload][uint32 masked_crc_payload]``。
- CRC32C 与 TensorBoard 的 ``mask`` 一致。

本模块只实现训练平台需要的最小子集：
- ``Event.wall_time`` (double, field 1)
- ``Event.step`` (int64, field 2)
- ``Event.summary`` (Summary, field 5)
- ``Summary.value`` (repeated Value, field 1)
- ``Value.tag`` (string, field 1)
- ``Value.simple_value`` (float, field 2，legacy scalar)
- ``Value.tensor`` (TensorProto, field 8，v2 scalar tensor)

HParams（``_hparams_/`` 前缀标签）与 Profiler 仅做结构识别并产出摘要事件，
不做完整 Struct proto 解析（已知的有限能力，详见模块 ``__doc__``）。
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import BinaryIO, Iterable


def _crc32c(data: bytes) -> int:
    """计算 CRC32C（与 TensorFlow TFRecord 一致）。

    使用 Python 标准库 ``zlib.crc32``（多项式与 CRC32C 一致：反射的 IEEE 802.3）。
    TFRecord 的 CRC32 即 zlib 的 CRC32，因此直接复用标准库。
    """
    return zlib.crc32(data) & 0xFFFFFFFF


def _mask(crc: int) -> int:
    """TensorFlow 的 CRC 掩码变换。"""
    return ((crc >> 15) | (crc << 17)) & 0xFFFFFFFF


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    """精确读取 n 字节；不足则抛 EOFError。"""
    chunks = bytearray()
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError('TensorBoard event stream 意外结束')
        chunks.extend(chunk)
        remaining -= len(chunk)
    return bytes(chunks)


def iter_tf_records(stream: BinaryIO, *, validate_crc: bool = False) -> Iterable[bytes]:
    """逐条产出 TFRecord payload（Event 序列化字节）。

    Args:
        stream: 二进制只读流。
        validate_crc: 是否校验 CRC（解析时可关闭以容忍截断的半写文件）。
    """
    while True:
        header = stream.read(8)
        if not header:
            return
        if len(header) < 8:
            # 半写：长度头不完整，按截断容忍跳过
            return
        length = struct.unpack('<Q', header)[0]
        length_crc_bytes = stream.read(4)
        if len(length_crc_bytes) < 4:
            return
        if validate_crc:
            length_crc = struct.unpack('<I', length_crc_bytes)[0]
            if _mask(_crc32c(header)) != length_crc:
                raise ValueError('TensorBoard TFRecord length CRC 校验失败')
        if length > 256 * 1024 * 1024:
            # 防御性上限，避免损坏的 length 头耗尽内存
            raise ValueError(f'TensorBoard record 过大: {length}')
        payload = _read_exact(stream, length)
        data_crc_bytes = stream.read(4)
        if len(data_crc_bytes) < 4:
            # 半写：payload 已完整但尾随 CRC 不完整。
            # 关闭 CRC 校验时仍可安全产出已读 payload；开启校验时丢弃。
            if not validate_crc:
                yield payload
            return
        if validate_crc:
            data_crc = struct.unpack('<I', data_crc_bytes)[0]
            if _mask(_crc32c(payload)) != data_crc:
                raise ValueError('TensorBoard TFRecord payload CRC 校验失败')
        yield payload


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """读取 base128 varint，返回 (value, new_pos)。"""
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError('varint 越界')
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError('varint 过长')


def _iter_fields(buf: bytes) -> Iterable[tuple[int, int, bytes]]:
    """遍历 protobuf 字段，产出 (field_number, wire_type, payload_bytes)。

    wire_type: 0=varint, 1=fixed64, 2=length-delimited, 5=fixed32。
    对 varint，payload_bytes 为空，调用方应使用返回的 new_pos 之外的值；
    为统一接口，此处对 varint 也返回编码后的 varint 字节，调用方自行解码。
    """
    pos = 0
    while pos < len(buf):
        tag, pos = _read_varint(buf, pos)
        field_number = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            # varint；半写/截断时越界视为字段结束
            try:
                value, pos = _read_varint(buf, pos)
            except ValueError:
                return
            yield field_number, 0, _encode_varint(value)
        elif wire_type == 1:
            chunk = buf[pos:pos + 8]
            if len(chunk) < 8:
                return
            pos += 8
            yield field_number, 1, chunk
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            chunk = buf[pos:pos + length]
            if len(chunk) < length:
                return
            pos += length
            yield field_number, 2, chunk
        elif wire_type == 5:
            chunk = buf[pos:pos + 4]
            if len(chunk) < 4:
                return
            pos += 4
            yield field_number, 5, chunk
        else:
            # 不支持的 wire type（group 等已废弃），跳过
            return


def _encode_varint(value: int) -> bytes:
    """将非负整数编码为 base128 varint 字节（仅用于回传 varint 字段值）。"""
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


def _decode_varint_bytes(buf: bytes) -> int:
    """解码 varint 字节为整数。"""
    value, _ = _read_varint(buf, 0)
    return value


def _decode_fixed64_double(buf: bytes) -> float:
    """将 8 字节 fixed64 解释为 IEEE754 double。"""
    return struct.unpack('<d', buf)[0]


def _decode_fixed32_float(buf: bytes) -> float:
    """将 4 字节 fixed32 解释为 IEEE754 float。"""
    return struct.unpack('<f', buf)[0]


@dataclass(frozen=True)
class ScalarSample:
    """解析后的单个 scalar 样本。"""

    tag: str
    value: float
    step: int
    wall_time: float


@dataclass
class ParsedHParamEvent:
    """HParams 事件识别结果（best-effort）。"""

    kind: str  # 'session_start_info' | 'experiment' | 'session_end_info'
    tag: str


@dataclass
class ParsedProfilerEvent:
    """Profiler 事件识别结果（best-effort）。"""

    tag: str
    step: int
    wall_time: float
    file_path: str


@dataclass
class ParsedTensorBoardEvent:
    """单个 TensorBoard event 文件的解析聚合结果。"""

    scalars: list[ScalarSample] = field(default_factory=list)
    hparam_events: list[ParsedHParamEvent] = field(default_factory=list)
    profiler_events: list[ParsedProfilerEvent] = field(default_factory=list)
    first_wall_time: float | None = None
    last_wall_time: float | None = None
    last_step: int = 0
    records_read: int = 0


def _decode_tensor_scalar(tensor_buf: bytes) -> float | None:
    """尽力解析 TensorProto 中的标量值（float/double）。"""
    dtype = None
    tensor_content = b''
    float_vals: list[float] = []
    double_vals: list[float] = []
    has_shape = False
    for field_number, wire_type, payload in _iter_fields(tensor_buf):
        if field_number == 1 and wire_type == 0:
            dtype = _decode_varint_bytes(payload)
        elif field_number == 2 and wire_type == 2:
            # TensorShapeProto，标量时为空消息；只要存在即可
            has_shape = True
        elif field_number == 6 and wire_type == 2:
            tensor_content = payload
        elif field_number == 4 and wire_type == 5:
            float_vals.append(_decode_fixed32_float(payload))
        elif field_number == 5 and wire_type == 1:
            double_vals.append(_decode_fixed64_double(payload))
    if not has_shape and tensor_content == b'' and not float_vals and not double_vals:
        return None
    # DT_FLOAT = 1, DT_DOUBLE = 2
    if dtype == 1:
        if len(tensor_content) >= 4:
            return _decode_fixed32_float(tensor_content[:4])
        if float_vals:
            return float_vals[0]
    if dtype == 2:
        if len(tensor_content) >= 8:
            return _decode_fixed64_double(tensor_content[:8])
        if double_vals:
            return double_vals[0]
    # 其他类型不做标量解析
    if float_vals:
        return float_vals[0]
    if double_vals:
        return double_vals[0]
    return None


def _decode_summary_value(value_buf: bytes) -> tuple[str, float | None, str]:
    """解析单个 Summary.Value，返回 (tag, scalar_value_or_None, tensor_bytes_or_empty)。"""
    tag = ''
    simple_value: float | None = None
    tensor_bytes = b''
    for field_number, wire_type, payload in _iter_fields(value_buf):
        if field_number == 1 and wire_type == 2:
            tag = payload.decode('utf-8', errors='replace')
        elif field_number == 2 and wire_type == 5:
            simple_value = _decode_fixed32_float(payload)
        elif field_number == 8 and wire_type == 2:
            tensor_bytes = payload
    scalar = simple_value
    if scalar is None and tensor_bytes:
        scalar = _decode_tensor_scalar(tensor_bytes)
    return tag, scalar, tensor_bytes


def _is_hparam_tag(tag: str) -> tuple[bool, str]:
    """识别 HParams 标签，返回 (is_hparam, sub_kind)。"""
    if tag.startswith('_hparams_/'):
        return True, tag[len('_hparams_/'):]
    return False, ''


def _is_profiler_tag(tag: str) -> bool:
    """识别 Profiler 相关标签（best-effort）。"""
    lowered = tag.lower()
    return 'profiler' in lowered or '_profile' in lowered or lowered.endswith('.trace')


def parse_event_stream(stream: BinaryIO, *, validate_crc: bool = False) -> ParsedTensorBoardEvent:
    """解析 TensorBoard event 文件流，返回 scalars/hparams/profiler 聚合。"""
    result = ParsedTensorBoardEvent()
    for payload in iter_tf_records(stream, validate_crc=validate_crc):
        result.records_read += 1
        wall_time = 0.0
        step = 0
        summary_buf: bytes | None = None
        for field_number, wire_type, field_payload in _iter_fields(payload):
            if field_number == 1 and wire_type == 1:
                wall_time = _decode_fixed64_double(field_payload)
            elif field_number == 2 and wire_type == 0:
                step = _decode_varint_bytes(field_payload)
            elif field_number == 5 and wire_type == 2:
                summary_buf = field_payload
        if wall_time and (result.first_wall_time is None or wall_time < result.first_wall_time):
            result.first_wall_time = wall_time
        if wall_time and (result.last_wall_time is None or wall_time > result.last_wall_time):
            result.last_wall_time = wall_time
        if step > result.last_step:
            result.last_step = step
        if summary_buf is None:
            continue
        for value_buf in _iter_summary_values(summary_buf):
            tag, scalar, tensor_bytes = _decode_summary_value(value_buf)
            if not tag:
                continue
            is_hparam, sub_kind = _is_hparam_tag(tag)
            if is_hparam:
                _record_hparam(result, tag, sub_kind, tensor_bytes)
                continue
            if _is_profiler_tag(tag):
                file_path = _extract_profiler_file_path(tensor_bytes)
                result.profiler_events.append(ParsedProfilerEvent(
                    tag=tag, step=step, wall_time=wall_time, file_path=file_path,
                ))
                continue
            if scalar is not None:
                result.scalars.append(ScalarSample(
                    tag=tag, value=float(scalar), step=int(step), wall_time=float(wall_time),
                ))
    return result


def _iter_summary_values(summary_buf: bytes) -> Iterable[bytes]:
    """遍历 Summary.value 字段。"""
    for field_number, wire_type, payload in _iter_fields(summary_buf):
        if field_number == 1 and wire_type == 2:
            yield payload


def _record_hparam(result: ParsedTensorBoardEvent, tag: str, sub_kind: str, tensor_bytes: bytes) -> None:
    """记录 HParams 事件（best-effort：仅识别事件，不解析完整 Struct）。"""
    result.hparam_events.append(ParsedHParamEvent(kind=sub_kind or 'unknown', tag=tag))


def _extract_profiler_file_path(tensor_bytes: bytes) -> str:
    """尽力从 Profiler tensor/value 中提取 trace 文件路径。"""
    # Profiler trace 路径通常以 string 形式存在 tensor_content 或 repeated bytes
    if not tensor_bytes:
        return ''
    # 直接尝试将 tensor_content 视为 UTF-8 字符串（常见 trace_file_path 场景）
    try:
        text = tensor_bytes.decode('utf-8', errors='ignore').strip('\x00')
    except Exception:
        return ''
    # 只保留可打印子串
    cleaned = ''.join(ch for ch in text if ch.isprintable() or ch in '/.-_')
    return cleaned[:500]


def parse_event_bytes(data: bytes, *, validate_crc: bool = False) -> ParsedTensorBoardEvent:
    """解析内存中的 TensorBoard event 字节。"""
    import io
    return parse_event_stream(io.BytesIO(data), validate_crc=validate_crc)


def wall_time_to_datetime(wall_time: float) -> datetime:
    """将 TF wall_time（自 epoch 的秒数）转为 aware datetime。"""
    return datetime.fromtimestamp(float(wall_time), tz=timezone.utc)


def rank_from_filename(filename: str) -> int:
    """从 TensorBoard event 文件名尽力解析 rank。

    TF 多 rank 文件名形如 ``events.out.tfevents.<ts>.<host>.<rank>``，
    或 Ultralytics 风格 ``events.out.tfevents.<ts>.<host>.<rank>.v2``。
    """
    base = filename.rsplit('/', 1)[-1]
    if not base.startswith('events.out.tfevents.'):
        return 0
    # 去掉可选的 ``.v2`` 版本后缀，再取最后一段判断 rank
    segments = base.split('.')
    if len(segments) >= 2 and segments[-1].startswith('v') and segments[-1][1:].isdigit():
        segments = segments[:-1]
    last_segment = segments[-1]
    if last_segment.isdigit():
        candidate = int(last_segment)
        if 0 <= candidate < 10_000:
            return candidate
    return 0


__all__ = (
    'iter_tf_records',
    'parse_event_stream',
    'parse_event_bytes',
    'wall_time_to_datetime',
    'rank_from_filename',
    'ScalarSample',
    'ParsedHParamEvent',
    'ParsedProfilerEvent',
    'ParsedTensorBoardEvent',
)