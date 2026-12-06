"""从本地 SQLite 只读快照启动一次性 HTTP 验收服务。"""
from __future__ import annotations

if __package__:
    from .acceptance_network import default_network
else:
    from acceptance_network import default_network

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from time import monotonic, sleep
from uuid import uuid4


@contextmanager
def disposable_redis() -> Iterator[str]:
    """用本机已缓存镜像启动独占 Redis，结束后回收容器。"""
    name = 'training-http-acceptance-' + uuid4().hex
    image = 'docker.1ms.run/library/redis@sha256:57e4255cc971b1c8d6f8a6ca283ac01bc3ecdd914273ef6bfaede87aaecd6541'
    subprocess.run(['docker', 'run', '--rm', '--detach', '--pull=never', '--name', name,
        '--read-only', '--user=999:999', '--cap-drop=ALL', '--security-opt=no-new-privileges',
        '--memory=128m', '--pids-limit=64', '--tmpfs', '/data:rw,nosuid,nodev,noexec,uid=999,gid=999,mode=700',
        '--publish', f'{default_network().bind_host}::6379', image, 'redis-server', '--save', '', '--appendonly', 'no'],
        check=True, capture_output=True, text=True, timeout=30)
    try:
        result = subprocess.run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Ports}}', name],
            check=True, capture_output=True, text=True, timeout=10)
        binding = json.loads(result.stdout)['6379/tcp'][0]
        if binding['HostIp'] != default_network().bind_host or not str(binding['HostPort']).isdigit():
            raise RuntimeError('验收 Redis 未绑定本地端口')
        url = f'redis://{default_network().bind_host}:{binding["HostPort"]}/0'
        from redis import Redis, RedisError
        client = Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=0.5)
        try:
            deadline = monotonic() + 10
            while True:
                try:
                    if client.ping():
                        break
                except RedisError:
                    if monotonic() >= deadline:
                        raise RuntimeError('验收 Redis 未就绪') from None
                    sleep(0.1)
            yield url
        finally:
            client.close()
    finally:
        subprocess.run(['docker', 'rm', '--force', name], check=True, capture_output=True, timeout=30)


def main() -> None:
    """隔离数据库和缓存，退出时删除数据库快照。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--port', type=int, default=default_network().panel_port)
    arguments = parser.parse_args()
    source = arguments.source.resolve(strict=True)
    if source.suffix != '.sqlite3' or not 1024 <= arguments.port <= 65535:
        parser.error('需要本地 SQLite 数据库及有效非特权端口')
    os.environ['DJANGO_SETTINGS_MODULE'] = 'Tenon.settings'
    os.environ['DEBUG'] = 'True'
    os.environ['SKIP_READY_DB_ACCESS'] = '1'
    os.environ['TENON_FORCE_SQLITE'] = '1'
    os.environ['TENON_WORKER_MODE'] = 'disabled'
    with disposable_redis() as redis_url:
        os.environ['REDIS_URL'] = redis_url
        serve(source, arguments.port)


def serve(source: Path, port: int) -> None:
    """只在临时数据库中加载应用，禁用后台任务及源文件热重载。"""
    from django.conf import settings
    from django.core.management import call_command
    import django

    with tempfile.TemporaryDirectory(prefix='training-acceptance-') as directory:
        target = Path(directory) / 'acceptance.sqlite3'
        with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as original:
            with sqlite3.connect(target) as snapshot:
                original.backup(snapshot)
        settings.DATABASES['default']['NAME'] = str(target)
        settings.ALLOWED_HOSTS = [default_network().bind_host, 'localhost', 'testserver']
        django.setup()
        from src.apps.plugin.models import Plugin
        Plugin.objects.all().update(status='disabled')
        from src.apps.setting.models import Settings
        Settings.objects.update_or_create(key='plugin.hot_reload_enabled', defaults={'value': 'False'})
        print('独立验收服务：临时 SQLite 快照，独占 Redis 容器', flush=True)
        call_command('runserver', f'{default_network().bind_host}:{port}', use_reloader=False)


if __name__ == '__main__':
    main()
