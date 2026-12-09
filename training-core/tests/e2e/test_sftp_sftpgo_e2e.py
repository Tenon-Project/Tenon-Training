"""真实 SFTPGo + 外部鉴权 Hook + S3 的端到端验证。

需要显式开启（默认跳过）：
- ``SFTPGO_E2E=1``
- ``S3_E2E_ENDPOINT`` / ``S3_E2E_ACCESS_KEY`` / ``S3_E2E_SECRET_KEY`` / ``S3_E2E_BUCKET``
- PATH 或 ``SFTPGO_BINARY`` 中有 SFTPGo 2.7+
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from wsgiref.simple_server import make_server

import pytest
from django.core.cache import cache
from django.core.wsgi import get_wsgi_application

pytestmark = pytest.mark.django_db(transaction=True)


def _free_port() -> int:
    """获取一个空闲本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, process: subprocess.Popen[bytes], timeout: float = 20.0) -> None:
    """等待 SFTPGo 端口可连接；进程提前退出时带日志失败。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f'SFTPGo 进程提前退出 code={process.returncode}')
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise AssertionError('SFTPGo 端口未在超时内就绪')


def _require_env(name: str) -> str:
    """读取必填环境变量或跳过测试。"""
    value = str(os.getenv(name) or '').strip()
    if not value:
        pytest.skip(f'缺少 {name}，跳过真实 SFTP E2E')
    return value


def test_sftpgo_hook_and_s3_roundtrip(settings, tmp_path):
    """临时账号经 Hook 鉴权后直接写入版本前缀，刷新/吊销后旧密码失效。"""
    if os.getenv('SFTPGO_E2E') != '1':
        pytest.skip('未设置 SFTPGO_E2E=1')
    binary = str(os.getenv('SFTPGO_BINARY') or '').strip()
    if not binary:
        binary = subprocess.run(['which', 'sftpgo'], capture_output=True, text=True, check=False).stdout.strip()
    if not binary:
        pytest.skip('未安装 sftpgo')

    from src.apps.plugin.core.sftp_gateway import credentials
    from src.apps.plugin.core.sftp_gateway.supervisor import build_config

    endpoint = _require_env('S3_E2E_ENDPOINT')
    access_key = _require_env('S3_E2E_ACCESS_KEY')
    secret_key = _require_env('S3_E2E_SECRET_KEY')
    bucket = _require_env('S3_E2E_BUCKET')
    port = _free_port()
    panel_port = _free_port()
    secret = 'e2e-hook-secret-' + 'x' * 32
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                   'LOCATION': f'sftp-e2e-{port}'}}
    settings.SFTPGO = {
        'ENABLED': True, 'MODE': 'embedded', 'BINARY': binary,
        'SFTP_PORT': port, 'BIND_ADDRESS': '127.0.0.1',
        'PUBLIC_HOST': '127.0.0.1', 'PUBLIC_PORT': port,
        'PANEL_INTERNAL_URL': f'http://127.0.0.1:{panel_port}',
        'HOOK_SECRET': secret, 'HOOK_SECRET_FILE': '',
        'DATA_DIR': str(tmp_path / 'sftpgo'),
        'HOME_DIR': '/tmp',
        'S3_ENDPOINT': endpoint, 'S3_REGION': 'us-east-1',
        'S3_FORCE_PATH_STYLE': True, 'S3_SKIP_TLS_VERIFY': False,
        'CREDENTIAL_TTL_SECONDS': 1800, 'MAX_FILES': 50000,
        'AUTO_DOWNLOAD': False, 'TRUSTED_CIDRS': '127.0.0.0/8,::1/128',
        'RUN_AS_USER': '', 'VERSION': '2.7.6',
    }
    settings.S3 = {
        'ENDPOINT': endpoint, 'PUBLIC_ENDPOINT': endpoint,
        'ACCESS_KEY': access_key, 'SECRET_KEY': secret_key,
        'BUCKET': bucket, 'SECURE': False,
        'LOCAL_ROOT': str(tmp_path / 'objects'), 'PUBLIC_BASE': '', 'PUBLIC_SECURE': False,
    }
    cache.clear()
    panel_server = make_server('127.0.0.1', panel_port, get_wsgi_application())
    panel_thread = threading.Thread(target=panel_server.serve_forever, daemon=True)
    panel_thread.start()
    relative_prefix = 'datasets/e2e-project/e2e-dataset/v1/'
    full_prefix = f'plugin/training-core/{relative_prefix}'
    issued = credentials.issue_credential(
        plugin_id='training-core',
        actor_user_id=1,
        prefix=relative_prefix,
        scope={'project_id': 'e2e-project', 'dataset_id': 'e2e-dataset', 'version': 'v1'},
        ttl_seconds=600,
        max_total_bytes=10 * 1024 * 1024,
        max_files=100,
        bucket_remaining_bytes=10 * 1024 * 1024,
    )

    config_path = Path(settings.SFTPGO['DATA_DIR']) / 'sftpgo.json'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(build_config(), ensure_ascii=False, indent=2), encoding='utf-8')
    log_path = Path(settings.SFTPGO['DATA_DIR']) / 'sftpgo.log'
    process = subprocess.Popen(
        [binary, 'serve', '--config-file', str(config_path)],
        cwd=str(Path(settings.SFTPGO['DATA_DIR'])),
        env={'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
             'HOME': str(Path(settings.SFTPGO['DATA_DIR'])),
             'TMPDIR': str(Path(settings.SFTPGO['DATA_DIR'])),
             'LANG': 'C.UTF-8'},
        stdout=log_path.open('wb'),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        _wait_port(port, process)
        import paramiko

        transport = paramiko.Transport(('127.0.0.1', port))
        transport.connect(username=issued.record.username, password=issued.password)
        sftp = paramiko.SFTPClient.from_transport(transport)
        assert sftp is not None
        with sftp.open('a.txt', 'wb') as handle:
            handle.write(b'alpha')
        sftp.mkdir('dir')
        with sftp.open('dir/b.bin', 'wb') as handle:
            handle.write(b'beta-data')
        with sftp.open('c.txt.tmp', 'wb') as handle:
            handle.write(b'gamma')
        sftp.rename('c.txt.tmp', 'c.txt')
        sftp.close()
        transport.close()

        from minio import Minio

        client = Minio(endpoint.replace('http://', '').replace('https://', ''),
                       access_key=access_key, secret_key=secret_key, secure=False)
        names = {item.object_name for item in client.list_objects(bucket, prefix=full_prefix, recursive=True)}
        assert f'{full_prefix}a.txt' in names
        assert f'{full_prefix}dir/b.bin' in names
        assert f'{full_prefix}c.txt' in names
        response = client.get_object(bucket, f'{full_prefix}a.txt')
        try:
            assert response.read() == b'alpha'
        finally:
            response.close()
            response.release_conn()

        credentials.revoke_by_prefix(full_prefix)
        second = paramiko.Transport(('127.0.0.1', port))
        with pytest.raises(paramiko.AuthenticationException):
            second.connect(username=issued.record.username, password=issued.password)
        second.close()
    finally:
        try:
            process.terminate()
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        panel_server.shutdown()
        panel_thread.join(timeout=5)
        # 清理本轮对象，避免影响下一次 E2E。
        try:
            from minio import Minio

            client = Minio(endpoint.replace('http://', '').replace('https://', ''),
                           access_key=access_key, secret_key=secret_key, secure=False)
            for item in client.list_objects(bucket, prefix=full_prefix, recursive=True):
                client.remove_object(bucket, item.object_name)
        except Exception:
            pass
        cache.clear()
