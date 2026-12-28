"""独立验收环境的身份、密钥和存储边界。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import mldsa
from cryptography.x509.oid import ExtendedKeyUsageOID
import pytest

from e2e.disposable_stack import IMAGES, certificates, docker, ensure_client_ca, environment_for, ingress_configuration, nginx_options, private_write, read_state
from e2e.acceptance_network import EXAMPLE_CONFIG


def state_file(directory: Path) -> Path:
    """在临时目录写入验收环境的状态、网络与遥测凭据回执。

    Args:
        directory: 验收状态根目录，会被收敛为 0700 私有权限。

    Returns:
        状态文件 state.json 的路径。
    """
    directory.chmod(0o700)
    state = {'owner': 'training-platform-123456abcdef', 'address': '10.7.7.3',
        'images': {key: 'sha256:' + 'a' * 64 for key in IMAGES},
        'database_password': 'database-test-password', 'secret_key': 'django-test-key',
        'jwt_key': 'jwt-test-key', 'proxy_secret': 'proxy-test-key',
        's3_user': 'storage-test-user', 's3_password': 'storage-test-password'}
    path = directory / 'state.json'
    private_write(path, json.dumps(state))
    private_write(directory / 'network.json', EXAMPLE_CONFIG.read_bytes())
    private_write(directory / 'telemetry.json', json.dumps({'owner': state['owner'], 'password': 'Ta' + 'b' * 20 + '9!'}))
    return path


def test_plugin_approval_refuses_live_instances_before_manifest_sync(tmp_path, monkeypatch):
    """清单同步前启用插件被拒；静止校验要求独立环境标记与容器归属一致。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'e2e'))
    from e2e import disposable_seed

    path = state_file(tmp_path)
    owner = read_state(path)['owner']
    monkeypatch.setenv('TRAINING_E2E_DISPOSABLE', '1')
    monkeypatch.setenv('DJANGO_SETTINGS_MODULE', 'disposable_settings')
    monkeypatch.setenv('TRAINING_E2E_STATE_DIRECTORY', str(path.parent))
    monkeypatch.setattr(disposable_seed, 'docker', lambda *args: owner if args[0] == 'inspect' else owner + '-worker')
    with pytest.raises(RuntimeError, match='先停止'):
        disposable_seed.enable_plugin('training-core')
    monkeypatch.setattr(disposable_seed, 'docker', lambda *args: owner if args[0] == 'inspect' else '')
    disposable_seed.require_quiescent_stack()
    monkeypatch.setattr(disposable_seed, 'docker', lambda *args: 'other-owner')
    with pytest.raises(RuntimeError, match='归属不一致'):
        disposable_seed.require_quiescent_stack()
    monkeypatch.delenv('TRAINING_E2E_DISPOSABLE')
    with pytest.raises(RuntimeError, match='仅允许独立'):
        disposable_seed.require_quiescent_stack()


def test_acceptance_rejects_public_state_and_symbolic_links(tmp_path):
    """状态文件权限过宽、经符号链接读取或所在目录过宽均拒绝。"""
    path = state_file(tmp_path)
    assert read_state(path)['owner'] == 'training-platform-123456abcdef'
    path.chmod(0o644)
    with pytest.raises(ValueError, match='私有'):
        read_state(path)
    path.chmod(0o600)
    link = tmp_path / 'alias.json'
    link.symlink_to(path)
    with pytest.raises(ValueError, match='私有'):
        read_state(link)
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match='私有'):
        read_state(path)


@pytest.mark.parametrize('replacement', ({'owner': 'other-project'}, {'images': {'postgres': 'postgres:latest'}}))
def test_acceptance_rejects_foreign_owner_and_floating_images(tmp_path, replacement):
    """状态被改成异主或浮动镜像标签时拒绝读取。"""
    path = state_file(tmp_path)
    state = json.loads(path.read_text())
    state.update(replacement)
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError):
        read_state(path)


def test_acceptance_uses_distinct_ca_node_and_publisher_keys(tmp_path):
    """验收证书体系互不复用：CA/节点/服务端密钥分离、用途受限、有效期收敛且文件私有。"""
    fingerprint = certificates(tmp_path, '10.7.7.3')
    ca = x509.load_pem_x509_certificate((tmp_path / 'ca.pem').read_bytes())
    node = x509.load_pem_x509_certificate((tmp_path / 'node.pem').read_bytes())
    server = x509.load_pem_x509_certificate((tmp_path / 'server.pem').read_bytes())
    node.verify_directly_issued_by(ca)
    server.verify_directly_issued_by(ca)
    assert fingerprint == node.fingerprint(hashes.SHA256()).hex()
    assert node.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value == x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH])
    assert server.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value == x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])
    assert server.not_valid_before_utc < datetime.now(timezone.utc) < server.not_valid_after_utc
    assert (server.not_valid_after_utc - server.not_valid_before_utc).days <= 3
    publisher = serialization.load_pem_private_key((tmp_path / 'publisher.key').read_bytes(), password=None)
    public = mldsa.MLDSA87PublicKey.from_public_bytes((tmp_path / 'publisher.pub').read_bytes())
    public.verify(publisher.sign(b'acceptance-bundle'), b'acceptance-bundle')
    assert node.public_key().public_numbers() != server.public_key().public_numbers()
    ca_key = serialization.load_pem_private_key((tmp_path / 'ca.key').read_bytes(), password=None)
    assert ca_key.public_key().public_numbers() == ca.public_key().public_numbers()
    assert ca_key.public_key().public_numbers() != node.public_key().public_numbers()
    assert ca_key.public_key().public_numbers() != server.public_key().public_numbers()
    assert all(path.stat().st_mode & 0o077 == 0 for path in tmp_path.iterdir())
    ca_identifier = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    for certificate in (node, server):
        assert certificate.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier == ca_identifier
        assert certificate.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign is False
    assert ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign is True
    for filename, purpose in (('server.pem', 'sslserver'), ('node.pem', 'sslclient')):
        verified = subprocess.run(['openssl', 'verify', '-x509_strict', '-purpose', purpose,
            '-CAfile', str(tmp_path / 'ca.pem'), str(tmp_path / filename)],
            capture_output=True, text=True, timeout=10)
        assert verified.returncode == 0, verified.stderr


def test_acceptance_environment_overrides_inherited_live_targets(tmp_path, monkeypatch):
    """验收环境整体覆盖继承来的生产库、对象存储与时序库目标，并强制 mTLS。"""
    path = state_file(tmp_path)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://production.invalid/main')
    monkeypatch.setenv('TENON_FORCE_SQLITE', 'True')
    monkeypatch.setenv('S3_ACCESS_KEY', 'production-account')
    monkeypatch.setenv('S3_ENDPOINT', 'production.invalid:9000')
    for suffix in ('ENDPOINT', 'PUBLIC_ENDPOINT', 'ACCESS_KEY', 'SECRET_KEY', 'BUCKET', 'SECURE', 'PUBLIC_SECURE'):
        monkeypatch.setenv('RUSTFS_' + suffix, 'production-value')
    monkeypatch.setenv('TDENGINE_URL', 'http://production.invalid:6041')
    monkeypatch.setenv('TDENGINE_DB', 'production')
    monkeypatch.setenv('TRAINING_E2E_CONTAINER', '1')
    environment = environment_for(path, read_state(path))
    assert environment['DATABASE_URL'].endswith('@127.0.0.1:18329/training_acceptance')
    assert environment['S3_ACCESS_KEY'] == 'storage-test-user'
    assert environment['S3_ENDPOINT'] == '127.0.0.1:18331'
    for suffix in ('ENDPOINT', 'PUBLIC_ENDPOINT', 'ACCESS_KEY', 'SECRET_KEY', 'BUCKET'):
        assert environment['RUSTFS_' + suffix] == environment['S3_' + suffix]
    assert environment['RUSTFS_SECURE'] == environment['S3_SECURE'] == 'False'
    assert environment['RUSTFS_PUBLIC_SECURE'] == environment['S3_PUBLIC_SECURE'] == 'True'
    assert environment['NODE_MTLS_MODE'] == 'required'
    assert environment['TENON_FORCE_SQLITE'] == 'False'
    assert environment['TDENGINE_URL'] == 'http://127.0.0.1:18333'
    assert environment['TDENGINE_DB'] == 'training_acceptance'
    assert environment['TRAINING_E2E_DISPOSABLE'] == '1'
    assert environment['TRAINING_E2E_CONTAINER'] == '0'
    assert environment['PLUGIN_BUNDLE_SIGNING_PRIVATE_KEY_FILE'] == str(tmp_path / 'tls/publisher.key')


def test_ingress_mounts_separate_client_ca_without_node_or_publisher_keys(tmp_path):
    """入口容器只挂载独立的客户端 CA，不挂载任何私钥，且 CA 文件名做白名单校验。"""
    path = state_file(tmp_path)
    tls = tmp_path / 'tls'
    tls.mkdir(mode=0o700)
    private_write(tls / 'client-ca.pem', 'client CA fixture')
    state = read_state(path)
    options = nginx_options(tmp_path, state)
    mounts = [value for value in options if value.startswith('type=bind,')]
    assert len(mounts) == 5
    assert any('dst=/cert/client-ca.pem,readonly' in value for value in mounts)
    assert not any(
        name in value for value in mounts for name in ('ca.key', 'node.key', 'publisher.key')
    )
    configuration = ingress_configuration(state, client_ca_file='client-ca.pem')
    assert 'ssl_client_certificate /cert/client-ca.pem;' in configuration
    assert 'ssl_certificate /cert/server.pem;' in configuration
    with pytest.raises(ValueError, match='文件名非法'):
        ingress_configuration(state, client_ca_file='../publisher.key')


def test_client_ca_merge_preserves_live_mount_inode_and_server_trust(tmp_path):
    """客户端 CA 合并保持已挂载 inode 不变、幂等追加，且不改动服务端信任锚。"""
    root = tmp_path / 'root'
    tls = root / 'tls'
    tls.mkdir(parents=True)
    certificates(tls, '10.7.7.3')
    original = (tls / 'ca.pem').read_bytes()
    extras = []
    for name in ('second', 'third'):
        directory = tmp_path / name
        directory.mkdir(mode=0o700)
        certificates(directory, '10.7.7.3')
        extras.append((directory / 'ca.pem').read_bytes())
    ensure_client_ca(root, extras[0])
    bundle = tls / 'client-ca.pem'
    inode = bundle.stat().st_ino
    with bundle.open('rb') as mounted:
        ensure_client_ca(root, extras[1])
        assert extras[1] in mounted.read()
    assert bundle.stat().st_ino == inode
    before = bundle.read_bytes()
    ensure_client_ca(root, extras[1])
    assert bundle.read_bytes() == before
    assert len(x509.load_pem_x509_certificates(before)) == 3
    assert (tls / 'ca.pem').read_bytes() == original
    with pytest.raises(ValueError, match='CA 证书'):
        ensure_client_ca(root, (tls / 'node.pem').read_bytes())


@pytest.mark.parametrize('address', ['8.8.8.8', '0.0.0.0', '::1', 'bad/host', True])
def test_ingress_rejects_untrusted_or_untyped_docker_gateway(tmp_path, address):
    """Docker 网关地址非可信私网或类型非法时拒绝生成入口配置。"""
    state = read_state(state_file(tmp_path))
    with pytest.raises(ValueError):
        ingress_configuration({**state, 'docker_host_ipv4': address})


@pytest.mark.parametrize('kind', ['public', 'symlink', 'directory'])
def test_ingress_rejects_unsafe_client_ca(tmp_path, kind):
    """客户端 CA 是公开权限文件、符号链接或目录时拒绝生成容器选项。"""
    path = state_file(tmp_path)
    tls = tmp_path / 'tls'
    tls.mkdir(mode=0o700)
    ca = tls / 'client-ca.pem'
    if kind == 'directory':
        ca.mkdir(mode=0o700)
    elif kind == 'symlink':
        ca.symlink_to(tls / 'missing.pem')
    else:
        private_write(ca, 'client CA fixture')
        ca.chmod(0o644)
    with pytest.raises(ValueError, match='私有普通文件'):
        nginx_options(tmp_path, read_state(path))


def test_acceptance_settings_reject_force_sqlite_before_loading_host(tmp_path):
    """验收 settings 在加载宿主配置前拒绝 SQLite 强制开关，不泄漏宿主模块路径。"""
    path = state_file(tmp_path)
    environment = environment_for(path, read_state(path))
    environment['TENON_FORCE_SQLITE'] = 'True'
    settings = Path(__file__).parents[1] / 'e2e/disposable_settings.py'
    result = subprocess.run([sys.executable, str(settings)], env=environment,
        capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert '禁止继承 SQLite 强制开关' in result.stderr
    assert 'Tenon/settings.py' not in result.stderr


@pytest.mark.parametrize('address', ['10.7.7.3', '10.7.7.5'])
def test_effective_settings_keep_database_and_telemetry_inside_stack(tmp_path, address):
    """生效的 settings 把数据库与时序库固定在栈内地址，并把验收地址加入允许主机。"""
    path = state_file(tmp_path)
    state = read_state(path)
    state['address'] = address
    environment = environment_for(path, state)
    script = ('from django.conf import settings; '
        'assert settings.DATABASES["default"]["NAME"] == "training_acceptance"; '
        'assert settings.DATABASES["default"]["HOST"] == "127.0.0.1"; '
        'assert settings.TDENGINE["URL"] == "http://127.0.0.1:18333"; '
        'assert settings.TDENGINE["DATABASE"] == "training_acceptance"; '
        'assert settings.S3["ENDPOINT"] == "127.0.0.1:18331"; '
        f'assert {address!r} in settings.ALLOWED_HOSTS')
    result = subprocess.run([sys.executable, '-c', script], env=environment,
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('failure', ('exit', 'timeout'))
def test_docker_failures_do_not_echo_credential_arguments(monkeypatch, failure):
    """docker 命令失败或超时时，异常信息不回显命令行里的凭据。"""
    secret = 'temporary-storage-password'
    def run(command, **kwargs):
        """按参数化场景抛出带凭据的子进程失败异常。"""
        if failure == 'exit':
            raise subprocess.CalledProcessError(1, command, stderr=secret)
        raise subprocess.TimeoutExpired(command, 120, stderr=secret)
    monkeypatch.setattr(subprocess, 'run', run)
    with pytest.raises(RuntimeError) as captured:
        docker('run', 'mc', 'admin', 'user', 'add', 'training', 'account', secret)
    assert secret not in str(captured.value)
    assert captured.value.__suppress_context__


@pytest.mark.parametrize('failure', ['startup', 'rotation_response'])
def test_telemetry_pending_credentials_survive_start_and_rotation_response_loss(tmp_path, monkeypatch, failure):
    """遥测容器启动失败或改密后响应丢失时，待落盘凭据不丢，重跑后正常收敛为正式回执。"""
    from e2e import disposable_stack as stack
    from types import SimpleNamespace
    import requests
    path = state_file(tmp_path)
    state = read_state(path)
    (tmp_path / 'telemetry.json').unlink()
    image = 'sha256:' + 'a' * 64
    running, rotated, interrupted = [False], [False], [False]
    def container(*args):
        """按子命令返回桩化的镜像、容器与归属信息，并可注入启动失败。"""
        if args[:2] == ('image', 'inspect'):
            return image
        if args[0] == 'ps':
            return 'owned-container' if running[0] else ''
        if args[0] == 'inspect':
            return state['owner']
        if args[0] == 'run':
            if failure == 'startup' and not interrupted[0]:
                interrupted[0] = True
                raise RuntimeError('isolated container start failure')
            running[0] = True
            return 'owned-container'
        raise AssertionError(args)
    class Session:
        """桩化 HTTP 会话：只在改密语句上模拟响应丢失，其余返回受控状态码。"""

        trust_env = True
        def post(self, url, *, auth, data, timeout):
            """桩化时序库 SQL 接口：改密后按场景模拟响应丢失或成功。"""
            assert url == 'http://127.0.0.1:18333/rest/sql'
            if data.startswith('ALTER USER'):
                rotated[0] = True
                if failure == 'rotation_response' and not interrupted[0]:
                    interrupted[0] = True
                    raise requests.ConnectionError('response lost after password rotation')
            success = rotated[0]
            return SimpleNamespace(status_code=200 if success else 401, json=lambda: {'code': 0 if success else 1})
        def close(self):
            """空实现，满足会话关闭协议。"""
            pass
    monkeypatch.setattr(stack, 'docker', container)
    monkeypatch.setattr(stack, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(requests, 'Session', Session)
    if failure == 'startup':
        with pytest.raises(RuntimeError):
            stack.start_telemetry(path, state)
        pending = json.loads((tmp_path / 'telemetry.new').read_text())
    else:
        pending = None
    stack.start_telemetry(path, state)
    receipt = json.loads((tmp_path / 'telemetry.json').read_text())
    assert receipt['owner'] == state['owner'] and receipt['image'] == image
    assert rotated[0] and interrupted[0] and not (tmp_path / 'telemetry.new').exists()
    if pending is not None:
        assert receipt == pending


def test_worker_container_environment_does_not_inherit_unrelated_credentials(tmp_path, monkeypatch):
    """worker 容器环境不继承无关生产变量，只注入栈内地址与私有凭据。"""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e.disposable_worker import container_environment
    path = state_file(tmp_path)
    monkeypatch.setenv('UNRELATED_PRODUCTION_TOKEN', 'must-not-copy')
    monkeypatch.setenv('DATABASE_URL', 'postgresql://production.invalid/main')
    state = read_state(path)
    state['secret_key'] = 'private-127.0.0.1-key'
    state['proxy_secret'] = 'proxy-127.0.0.1-key'
    state['database_password'] = 'database-127.0.0.1-password'
    environment = container_environment(path, state)
    assert 'UNRELATED_PRODUCTION_TOKEN' not in environment
    assert environment['RUSTFS_ENDPOINT'] == 'host.docker.internal:18331'
    assert environment['RUSTFS_ACCESS_KEY'] == state['s3_user']
    assert environment['RUSTFS_SECURE'] == 'False'
    assert environment['RUSTFS_PUBLIC_SECURE'] == 'True'
    assert environment['DATABASE_URL'].endswith('@host.docker.internal:18329/training_acceptance')
    assert 'postgres:database-127.0.0.1-password@' in environment['DATABASE_URL']
    assert environment['TRAINING_E2E_CONTAINER'] == '1'
    assert environment['PLUGIN_BUNDLE_SIGNING_PRIVATE_KEY_FILE'] == '/run/acceptance/publisher.key'
    assert environment['DJANGO_SECRET_KEY'] == state['secret_key']
    assert environment['NODE_MTLS_PROXY_SECRET'] == state['proxy_secret']
    assert environment['NODE_MTLS_TRUSTED_PROXY_CIDRS'] == '127.0.0.1/32,192.168.65.0/24'


def test_worker_start_refuses_stale_image_sources(tmp_path, monkeypatch):
    """镜像内源码或插件清单与本地快照不一致时拒绝启动，一致时放行。"""
    import hashlib
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e import disposable_worker as worker
    source = tmp_path / 'src/apps/example.py'
    source.parent.mkdir(parents=True)
    source.write_text('value = 1\n')
    snapshot = {'src/apps/example.py': hashlib.sha256(source.read_bytes()).hexdigest()}
    monkeypatch.setattr(worker, 'docker', lambda *_args: json.dumps(snapshot))
    worker.verify_image_source('sha256:' + 'a' * 64, tmp_path)
    source.write_text('value = 2\n')
    with pytest.raises(RuntimeError, match='源码'):
        worker.verify_image_source('sha256:' + 'a' * 64, tmp_path)
    source.write_text('value = 1\n')
    manifest = tmp_path / 'src/plugins/training/training-core/plugin.yaml'
    manifest.parent.mkdir(parents=True)
    manifest.write_text('permissions: []\n')
    snapshot['src/plugins/training/training-core/plugin.yaml'] = hashlib.sha256(manifest.read_bytes()).hexdigest()
    worker.verify_image_source('sha256:' + 'a' * 64, tmp_path)
    manifest.write_text('permissions: [database.write]\n')
    with pytest.raises(RuntimeError, match='源码'):
        worker.verify_image_source('sha256:' + 'a' * 64, tmp_path)


@pytest.mark.parametrize('gateway', ['172.17.0.1', '8.8.8.8', '0.0.0.0'])
def test_panel_proxy_trust_is_bound_to_private_bridge_gateway(tmp_path, monkeypatch, gateway):
    """反代可信网段只追加 Docker 私网桥网关，公网或通配地址拒绝。"""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e import disposable_worker as worker
    monkeypatch.setattr(worker, 'docker', lambda *_args: gateway)
    if gateway == '172.17.0.1':
        assert worker.panel_proxy_cidrs('127.0.0.1/32') == '127.0.0.1/32,172.17.0.1/32'
    else:
        with pytest.raises(RuntimeError):
            worker.panel_proxy_cidrs('127.0.0.1/32')


def test_http_account_receipt_recovers_after_complete_write(tmp_path, monkeypatch):
    """完整写入标记存在时把账号回执落为正式文件并清除临时标记。"""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e.disposable_seed import finish_http_accounts
    accounts = {'apiadmin': {'id': 42, 'username': 'owned', 'password': 'private-canary'}}
    private_write(tmp_path / 'http-accounts.complete', json.dumps(accounts))
    finish_http_accounts(tmp_path, accounts)
    assert json.loads((tmp_path / 'http-accounts.json').read_text()) == accounts
    assert not (tmp_path / 'http-accounts.complete').exists()


@pytest.mark.parametrize('change', ['different', 'public'])
def test_http_account_receipt_rejects_invalid_complete_file(tmp_path, monkeypatch, change):
    """完成标记内容不一致或权限过宽时拒绝落正式回执，且不留下半成品文件。"""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'e2e'))
    from e2e.disposable_seed import finish_http_accounts
    path = tmp_path / 'http-accounts.complete'
    private_write(path, json.dumps({'id': 7}))
    if change == 'public':
        path.chmod(0o644)
    with pytest.raises(RuntimeError):
        finish_http_accounts(tmp_path, {'id': 8})
    assert not (tmp_path / 'http-accounts.json').exists()
