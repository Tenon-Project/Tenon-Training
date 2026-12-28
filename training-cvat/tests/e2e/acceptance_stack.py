"""管理独立 CVAT 验收服务及其临时凭据。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
from uuid import uuid4


_EXPECTED_SOURCE = 'f6ae1dca443b94dd01288dfc9ac6ffe988218f0c'
_ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
_BASE = _ROOT / 'src/plugins/training/training-cvat/tests/e2e/docker-compose.yml'
_OVERRIDE = _BASE.with_name('docker-compose.audit.yml')
_SERVICES = ('cvat_server', 'cvat_worker_import', 'cvat_worker_export',
    'cvat_worker_annotation', 'cvat_worker_chunks', 'cvat_worker_utils', 'cvat_opa')


@dataclass(frozen=True)
class CvatStack:
    """只允许本轮标识和本地端口的隔离服务状态。"""
    project: str
    source: Path
    port: int
    database_password: str = field(repr=False)
    clickhouse_password: str = field(repr=False)

    def validate(self) -> None:
        """核对资源归属和固定版本，不接受任意 Compose 目标。"""
        if re.fullmatch(r'training-cvat-audit-[0-9a-f]{12}', self.project) is None or not 1024 <= self.port <= 65535:
            raise ValueError('验收资源标识或端口非法')
        result = subprocess.run(['git', '-C', str(self.source), 'rev-parse', 'HEAD'],
            capture_output=True, text=True, check=True, timeout=10)
        if result.stdout.strip() != _EXPECTED_SOURCE:
            raise ValueError('CVAT 源码不是固定验收版本')
        changed = subprocess.run(['git', '-C', str(self.source), 'status', '--porcelain', '--untracked-files=normal'],
            capture_output=True, text=True, check=True, timeout=10)
        if changed.stdout.strip():
            raise ValueError('CVAT 验收源码存在未提交或未跟踪文件')

    def resources(self, kind: str) -> list[str]:
        """列出归属本轮 project 标识的 Docker 资源标识。

        Args:
            kind: 资源类型，`container` 走 docker ps，其余走对应的 docker 子命令。

        Returns:
            资源标识列表。

        Raises:
            ValueError: 资源标识不符合本轮验收命名格式。
        """
        if re.fullmatch(r'training-cvat-audit-[0-9a-f]{12}', self.project) is None:
            raise ValueError('验收资源标识非法')
        command = ['docker', 'ps', '-aq'] if kind == 'container' else ['docker', kind, 'ls', '-q']
        result = subprocess.run([*command, '--filter', f'label=com.docker.compose.project={self.project}'],
            capture_output=True, text=True, check=True, timeout=15)
        return result.stdout.split()

    def cleanup(self) -> None:
        """按容器、网络、卷顺序清理本轮标识下的全部资源。"""
        for kind in ('container', 'network', 'volume'):
            identities = self.resources(kind)
            if identities:
                arguments = ['docker', 'rm', '--force'] if kind == 'container' else ['docker', kind, 'rm']
                subprocess.run([*arguments, *identities], check=True, capture_output=True, text=True, timeout=60)

    def compose(self, arguments: list[str]) -> int:
        """使用独立 project、卷及回环地址操作 CVAT。"""
        self.validate()
        environment = os.environ.copy()
        environment.update({'CVAT_E2E_SOURCE_DIR': str(self.source), 'TRAINING_E2E_PREFIX': self.project,
            'TRAINING_CVAT_PORT': str(self.port), 'TRAINING_CVAT_DB_PASSWORD': self.database_password,
            'TRAINING_CVAT_CLICKHOUSE_PASSWORD': self.clickhouse_password, 'CVAT_VERSION': 'v2.69.0',
            'COMPOSE_DISABLE_ENV_FILE': '1'})
        return subprocess.run(['docker', 'compose', '--parallel', '1', '--env-file', '/dev/null', '--project-name', self.project,
            '-f', str(_BASE), '-f', str(_OVERRIDE), *arguments], env=environment, check=False).returncode

    def save(self, path: Path) -> None:
        """以私有权限记录恢复与回收所需的状态。"""
        with path.open('x', encoding='utf-8') as output:
            path.chmod(0o600)
            json.dump({'project': self.project, 'source': str(self.source), 'port': self.port,
                'database_password': self.database_password, 'clickhouse_password': self.clickhouse_password}, output)

    def create_account(self, path: Path) -> None:
        """在容器内创建或校验验收账号，并以私有回执文件保证重试幂等。

        Args:
            path: 本轮私有状态文件路径，账号回执写在其同级目录。

        Raises:
            RuntimeError: 账号已建立、目录或回执非私有、容器不属于本轮，
                或创建结果未确认。
        """
        self.validate()
        account_path = path.parent / 'account.json'
        pending = path.parent / 'account.new'
        if account_path.exists():
            raise RuntimeError('本轮 CVAT 账号已经建立，禁止覆盖')
        if path.parent.stat().st_mode & 0o077 or account_path.is_symlink():
            raise RuntimeError('CVAT 账号目录必须为私有目录')
        container = self.project + '-cvat-server'
        result = subprocess.run(['docker', 'inspect', '--format',
            '{{index .Config.Labels "com.docker.compose.project"}}', container],
            check=True, capture_output=True, text=True, timeout=10)
        if result.stdout.strip() != self.project:
            raise RuntimeError('CVAT 容器不属于本轮验收')
        if pending.exists() or pending.is_symlink():
            if pending.is_symlink() or not pending.is_file() or pending.stat().st_mode & 0o077:
                raise RuntimeError('CVAT 待确认账号必须为私有文件')
            account = json.loads(pending.read_text())
            if (type(account) is not dict or set(account) != {'project', 'username', 'password'}
                    or account['project'] != self.project or account['username'] != 'training_acceptance'
                    or type(account['password']) is not str or re.fullmatch(r'[A-Za-z0-9_-]{43}', account['password']) is None):
                raise RuntimeError('CVAT 待确认账号不属于本轮验收')
        else:
            account = {'project': self.project, 'username': 'training_acceptance', 'password': secrets.token_urlsafe(32)}
            with pending.open('x', encoding='utf-8') as output:
                pending.chmod(0o600)
                json.dump(account, output)
        environment = {**os.environ, 'DJANGO_SUPERUSER_PASSWORD': account['password']}
        command = ('import os\nfrom django.contrib.auth import get_user_model\n'
            'users = get_user_model().objects\nuser = users.filter(username="training_acceptance").first()\n'
            'if user is None:\n'
            '    users.create_superuser("training_acceptance", "training-acceptance@example.test", os.environ["DJANGO_SUPERUSER_PASSWORD"])\n'
            'elif not (user.is_superuser and user.is_active and user.check_password(os.environ["DJANGO_SUPERUSER_PASSWORD"])):\n'
            '    raise RuntimeError("Existing account does not match acceptance intent")\n')
        try:
            result = subprocess.run(['docker', 'exec', '--env', 'DJANGO_SUPERUSER_PASSWORD', container,
                'python', 'manage.py', 'shell', '-c', command], env=environment,
                capture_output=True, text=True, timeout=60)
        except (subprocess.SubprocessError, OSError):
            raise RuntimeError('CVAT 账号创建结果未确认，请使用同一回执重试') from None
        if result.returncode:
            raise RuntimeError('CVAT 验收账号创建失败')
        pending.replace(account_path)
        print('独立 CVAT 验收账号已创建')

    @classmethod
    def read(cls, path: Path) -> CvatStack:
        """仅从私有文件读取本轮服务状态。"""
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.parent.stat().st_mode & 0o077:
            raise ValueError('验收状态文件必须是私有文件')
        data = json.loads(path.read_text(encoding='utf-8'))
        if type(data) is not dict or set(data) != {'project', 'source', 'port', 'database_password', 'clickhouse_password'}:
            raise ValueError('验收状态格式非法')
        if type(data['port']) is not int or any(type(data[key]) is not str or not data[key] for key in ('project', 'source', 'database_password', 'clickhouse_password')):
            raise ValueError('验收状态字段非法')
        return cls(data['project'], Path(data['source']), data['port'], data['database_password'], data['clickhouse_password'])


def main() -> int:
    """启动、重试、查看或清理明确归属的临时 CVAT 服务。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'resume', 'status', 'stop', 'account'))
    parser.add_argument('--source', type=Path, default=os.getenv('CVAT_E2E_SOURCE_DIR'))
    parser.add_argument('--port', type=int, default=os.getenv('TRAINING_CVAT_PORT'))
    parser.add_argument('--state', type=Path)
    arguments = parser.parse_args()
    if arguments.action == 'start':
        if arguments.source is None or arguments.port is None:
            parser.error('start 需要 --source/--port 或 CVAT_E2E_SOURCE_DIR/TRAINING_CVAT_PORT')
        stack = CvatStack('training-cvat-audit-' + uuid4().hex[:12], arguments.source.resolve(strict=True),
            arguments.port, secrets.token_urlsafe(32), secrets.token_urlsafe(32))
        stack.validate()
        directory = Path(tempfile.mkdtemp(prefix='training-cvat-acceptance-'))
        state = directory / 'state.json'
        stack.save(state)
        print(f'验收状态文件：{state}', flush=True)
    else:
        if arguments.state is None:
            parser.error('需要 --state 指向本轮私有状态文件')
        stack = CvatStack.read(arguments.state)
    if arguments.action in ('start', 'resume'):
        return stack.compose(['up', '-d', *_SERVICES])
    if arguments.action == 'status':
        print(f'容器 {len(stack.resources("container"))}，网络 {len(stack.resources("network"))}，卷 {len(stack.resources("volume"))}')
        return 0
    if arguments.action == 'account':
        stack.create_account(arguments.state)
        return 0
    stack.cleanup()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
