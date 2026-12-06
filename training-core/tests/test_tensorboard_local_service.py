"""TensorBoard 本地服务进程的真实端口集成测试。"""
from __future__ import annotations

from pathlib import Path

from src.apps.plugin.core.port_adapters import LocalServicePortAdapter
from src.apps.plugin.ports.local_service import LocalServiceStartSpec


def test_real_tensorboard_process_starts_proxies_and_stops(tmp_path: Path) -> None:
    """真实 TensorBoard 入口必须可由通用端口启动、访问并完整清理。"""
    plugin_dir = Path(__file__).resolve().parents[1]
    data_dir = tmp_path / 'tensorboard-runtime'
    logdir = data_dir / 'logs'
    logdir.mkdir(parents=True)
    adapter = LocalServicePortAdapter()
    handle = adapter.start(
        'training-core',
        str(plugin_dir),
        str(data_dir),
        LocalServiceStartSpec(
            service_id='tensorboard-real-process',
            entry_point='tensorboard',
            args=(
                '--logdir', str(logdir),
                '--host', '127.0.0.1',
                '--port', '{port}',
                '--path_prefix', '/tb-test',
            ),
            cwd=str(data_dir),
            health_path='/tb-test/',
            startup_timeout_seconds=30.0,
        ),
    )
    try:
        assert handle.running is True
        response = adapter.request(
            'training-core',
            'tensorboard-real-process',
            method='GET',
            path='/tb-test/',
        )
        assert response.status_code == 200
        assert b'tensorboard' in response.content.lower()
    finally:
        adapter.stop_all('training-core')
    assert adapter.status('training-core', 'tensorboard-real-process').running is False
