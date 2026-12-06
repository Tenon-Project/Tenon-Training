"""容器重启后就绪检测不得消费旧进程的成功日志。"""

from __future__ import annotations

import json
import subprocess

import pytest

from . import test_workspace_runtime_data_plane as runtime_e2e


def test_readiness_ignores_old_boot_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一容器重启后，必须等待本次启动产生新的就绪标记。"""

    started_at = '2026-10-26T03:53:00.123456789Z'
    marker = 'scheduler ready'
    logs = {None: marker, started_at: 'loading plugins'}
    monkeypatch.setattr(runtime_e2e, '_docker', lambda *args, **kwargs: json.dumps({
        'Running': True, 'StartedAt': started_at,
    }))

    def current_logs(container: str, *, since: str) -> str:
        """按调用方指定的启动时间返回对应日志。"""
        assert container == 'runtime-scheduler'
        return logs[since]

    monkeypatch.setattr(runtime_e2e, '_docker_logs', current_logs)
    assert runtime_e2e._container_boot_is_ready('runtime-scheduler', marker) is False
    logs[started_at] += '\n' + marker
    assert runtime_e2e._container_boot_is_ready('runtime-scheduler', marker) is True


@pytest.mark.parametrize('state', ('invalid-json', '{}', '{"Running":false}', '{"Running":true,"StartedAt":""}'))
def test_readiness_rejects_unusable_state(state: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """未运行、畸形及缺少启动时间的状态均不能报告就绪。"""

    monkeypatch.setattr(runtime_e2e, '_docker', lambda *args, **kwargs: state)
    assert runtime_e2e._container_boot_is_ready('runtime-scheduler', 'ready') is False


def test_log_request_includes_current_boot_and_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker日志命令限制到本次启动，保留写在stderr的就绪标记。"""

    started_at = '2026-10-26T03:53:00.123456789Z'
    calls: list[tuple[str, ...]] = []

    def run(arguments: tuple[str, ...], **options: object) -> subprocess.CompletedProcess[str]:
        """记录实际日志参数并模拟Docker的两个输出流。"""
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout='loading\n', stderr='ready\n')

    monkeypatch.setattr(runtime_e2e.subprocess, 'run', run)
    assert 'ready' in runtime_e2e._docker_logs('runtime-scheduler', since=started_at)
    assert calls == [('docker', 'logs', '--tail', '200', '--since', started_at, 'runtime-scheduler')]
