"""实际 Node Docker 传输与 Runner 脱敏的跨仓字节契约。"""
import importlib
from pathlib import Path

from backend.event_handlers import _unwrap_docker_logs
from backend.services.log_redactor import LogRedactor


def test_utf8_overlap_keeps_original_byte_offsets(monkeypatch):
    panel_root = Path(__file__).resolve().parents[6]
    repository = panel_root / 'node'
    monkeypatch.syspath_prepend(str(repository))
    module = importlib.import_module('node_agent.services.docker')
    secret = b'opaque-runtime-token-123456'
    prefix = ('中文日志' * 3).encode()
    raw = prefix + secret[:10]

    class Container:
        def logs(self, **kwargs):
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
