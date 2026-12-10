"""在一次性 PostgreSQL 容器中验证调度分配的真实并发事务。"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4


def main() -> int:
    """仅使用本地缓存镜像和临时数据，退出后回收数据库容器。"""
    image = 'docker.1ms.run/library/postgres:16-alpine'
    name = 'training-core-scheduler-pg-' + uuid4().hex
    password = secrets.token_urlsafe(32)
    subprocess.run(['docker', 'run', '--rm', '--detach', '--pull=never', '--name', name,
        '--env', 'POSTGRES_USER=acceptance', '--env', 'POSTGRES_DB=acceptance',
        '--env', f'POSTGRES_PASSWORD={password}', '--publish', '127.0.0.1::5432',
        '--tmpfs', '/var/lib/postgresql/data:rw,nosuid,nodev,mode=700', image],
        check=True, capture_output=True, text=True, timeout=30)
    try:
        deadline = monotonic() + 30
        while subprocess.run(['docker', 'exec', name, 'pg_isready', '-q', '-U', 'acceptance'],
                capture_output=True, timeout=5).returncode:
            if monotonic() >= deadline:
                raise RuntimeError('验收 PostgreSQL 未就绪')
            sleep(0.2)
        result = subprocess.run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Ports}}', name],
            capture_output=True, text=True, check=True, timeout=10)
        binding = json.loads(result.stdout)['5432/tcp'][0]
        if binding['HostIp'] != '127.0.0.1' or not str(binding['HostPort']).isdigit():
            raise RuntimeError('验收 PostgreSQL 未绑定本地端口')
        environment = os.environ.copy()
        environment.update({'DJANGO_SETTINGS_MODULE': 'Tenon.settings', 'DEBUG': 'True',
            'SKIP_READY_DB_ACCESS': '1', 'TENON_WORKER_MODE': 'disabled',
            'TENON_FORCE_SQLITE': 'False', 'REDIS_URL': 'redis://127.0.0.1:6387/13',
            'DATABASE_URL': f'postgres://acceptance:{password}@127.0.0.1:{binding["HostPort"]}/acceptance'})
        return subprocess.run([sys.executable, '-m', 'pytest',
            'src/plugins/training/training-core/tests/scheduler/test_v3_job_allocation_guard_postgres.py', '-q', '--tb=short',
            '--junitxml=.codex-artifacts/training-audit-20261028-postgres.xml'], env=environment, check=False).returncode
    finally:
        subprocess.run(['docker', 'rm', '--force', name], capture_output=True, check=True, timeout=30)


if __name__ == '__main__':
    raise SystemExit(main())
