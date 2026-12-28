"""实际 Node Docker 传输与 Runner 脱敏的跨仓字节契约。"""
from src.tests.plugin_modules import REPOSITORY_ROOT
import base64
import importlib
from pathlib import Path

import pytest

from backend.event_handlers import _unwrap_docker_logs
from backend.services.log_redactor import LogRedactor


def test_dual_stream_base64_envelope_decodes():
    """DockerResultResponse 信封内的双流 base64 必须完整解码。"""
    payload = {
        'stdout_base64': base64.b64encode(b'out\n').decode(),
        'stderr_base64': base64.b64encode(b'err\n').decode(),
        'stdout_has_more': True,
        'stderr_has_more': False,
    }

    assert _unwrap_docker_logs({'request_id': 'r1', 'ok': True, 'data': payload}) == {
        'stdout': b'out\n',
        'stderr': b'err\n',
        'has_more': True,
    }


def test_dual_stream_text_payload_decodes():
    """Node 的 utf-8 双流形态没有分页字段，必须按无更多数据处理。"""
    assert _unwrap_docker_logs({'stdout': '标准输出', 'stderr': '错误'}) == {
        'stdout': '标准输出'.encode(),
        'stderr': '错误'.encode(),
        'has_more': False,
    }


def test_single_stream_base64_scalar_decodes_to_stdout():
    """单流回退载荷是裸 base64 字符串，必须显式解码而不是当作文本。"""
    encoded = base64.b64encode(b'single stream\n').decode()

    assert _unwrap_docker_logs(encoded) == {
        'stdout': b'single stream\n',
        'stderr': b'',
        'has_more': False,
    }


@pytest.mark.parametrize(
    'result',
    [
        [{'stream': 'stdout', 'data': 'out'}],
        {'chunks': [{'data': 'out'}]},
        {'logs': 'out'},
        {'stdout_base64': '***', 'stderr_base64': '', 'stdout_has_more': False, 'stderr_has_more': False},
        {'stdout_base64': '', 'stderr_base64': '', 'stdout_has_more': 0, 'stderr_has_more': False},
        {'stdout': 1},
        {'stdout': 'ok', 'unknown': True},
        'not base64 !',
    ],
)
def test_rejects_shapes_outside_node_contract(result):
    """契约外的日志形态必须显式失败，不能静默丢日志或猜测流归属。"""
    with pytest.raises(ValueError):
        _unwrap_docker_logs(result)


def test_utf8_overlap_keeps_original_byte_offsets(monkeypatch):
    """跨仓验证 UTF-8 多字节切分点后仍保持原始字节偏移且脱敏不泄漏。"""
    panel_root = REPOSITORY_ROOT
    repository = panel_root / 'node'
    monkeypatch.syspath_prepend(str(repository))
    module = importlib.import_module('node_agent.services.docker')
    secret = b'opaque-runtime-token-123456'
    prefix = ('中文日志' * 3).encode()
    raw = prefix + secret[:10]

    class Container:
        """只在标准输出流返回原始字节的假容器。"""

        def logs(self, **kwargs):
            """按流类型返回预置字节，标准错误流返回空。"""
            return raw if kwargs['stdout'] else b''

    service = module.DockerService(None)
    redactor = LogRedactor((secret,))
    first = _unwrap_docker_logs(service._container_log_delta(Container(), {
        'stdout_offset': 0, 'stderr_offset': 0, 'encoding': 'base64'}))['stdout']
    stored_first = redactor.redact(first)
    source_offset = len(stored_first)
    raw = prefix + secret + b' tail\n'
    start = max(0, source_offset - redactor.overlap)
    assert start % 3 != 0
    second = _unwrap_docker_logs(service._container_log_delta(Container(), {
        'stdout_offset': start, 'stderr_offset': 0, 'encoding': 'base64'}))['stdout']
    stored_second = LogRedactor((secret,)).redact(second, skip=source_offset - start)
    assert len(stored_first + stored_second) == len(raw)
    assert secret not in stored_first + stored_second
    assert (stored_first + stored_second).startswith(prefix)
