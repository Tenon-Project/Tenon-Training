"""为真实训练验收管理独占基础设施与私有凭据。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from uuid import uuid4
from urllib.parse import urlsplit

if __package__:
    from .acceptance_network import default_network, network_for, network_path
else:
    from acceptance_network import default_network, network_for, network_path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import mldsa, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
OWNER_LABEL = 'tenon.training.acceptance'
IMAGES = {
    'postgres': 'docker.1ms.run/library/postgres:16-alpine',
    'redis': 'docker.1ms.run/library/redis:7-alpine',
    's3': 'rustfs/rustfs:1.0.4@sha256:ed9210d6411d77ffceb70d94b964a3cb7d225983368bc25bebe01e995293dcc2',
    'mc': 'rustfs/rc:v0.1.37@sha256:7e93fd410a8fe51514f89373e093392c92095b98dc6140335fcfe956810c4c80',
    'nginx': 'nginx:1.27-alpine',
}


def private_write(path: Path, content: str | bytes) -> None:
    """以独占创建方式写入 0600 私有文件；目标已存在时报错。"""
    with path.open('xb') as output:
        path.chmod(0o600)
        output.write(content.encode() if isinstance(content, str) else content)


def docker(*arguments: str, environment: dict[str, str] | None = None) -> str:
    """执行 docker CLI；DOCKER_HOST 为 SSH 时对只读/管理子命令改走 SSH 透传。

    Args:
        arguments: docker 子命令与参数。
        environment: 子进程环境变量。

    Returns:
        命令 stdout（去除首尾空白）。

    Raises:
        ValueError: 远程 Docker SSH 目标格式非法时。
        RuntimeError: 命令失败或超时时。
    """
    command = ['docker', *arguments]
    target = urlsplit((environment or {}).get('DOCKER_HOST', ''))
    if target.scheme == 'ssh' and arguments and arguments[0] in {'inspect', 'ps', 'info', 'network', 'restart', 'start', 'stop', 'rm'}:
        if (not target.hostname or not target.username or target.password or target.path or target.query or target.fragment
                or re.fullmatch(r'[a-z_][a-z0-9_-]*', target.username) is None
                or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', target.hostname) is None):
            raise ValueError('远程 Docker SSH 目标非法')
        command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
            *(['-p', str(target.port)] if target.port else []), target.username + '@' + target.hostname,
            shlex.join(['docker', *arguments])]
    try:
        result = subprocess.run(command, check=True, capture_output=True,
            text=True, timeout=120, env=environment)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f'独立验收 Docker 操作失败，退出码 {error.returncode}') from None
    except subprocess.TimeoutExpired:
        raise RuntimeError('独立验收 Docker 操作超时') from None
    return result.stdout.strip()


def certificates(directory: Path, address: str, *, container_host: str | None = None) -> str:
    """生成验收栈 TLS 材料：CA、服务端/节点证书与 ML-DSA-87 发布密钥。

    Args:
        directory: TLS 材料输出目录。
        address: 验收入口地址（写入服务端证书 SAN）。
        container_host: 容器宿主名，缺省取默认网络配置。

    Returns:
        节点客户端证书的 SHA-256 指纹（十六进制）。
    """
    network = default_network()
    container_host = container_host or network.container_host
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Training disposable acceptance CA')])
    ca = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256()))
    private_write(directory / 'ca.pem', ca.public_bytes(serialization.Encoding.PEM))
    private_write(directory / 'ca.key', ca_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    fingerprint = ''
    for name, usage in (('server', ExtendedKeyUsageOID.SERVER_AUTH), ('node', ExtendedKeyUsageOID.CLIENT_AUTH)):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        builder = (x509.CertificateBuilder().subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, 'training-acceptance-' + name)]))
            .issuer_name(ca.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                key_encipherment=True, data_encipherment=False, key_agreement=False,
                key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=True))
        if name == 'server':
            builder = builder.add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address(address)), x509.IPAddress(ipaddress.ip_address(network.bind_host)),
                x509.DNSName('localhost'), x509.DNSName(container_host)]), critical=False)
        certificate = builder.sign(ca_key, hashes.SHA256())
        private_write(directory / f'{name}.pem', certificate.public_bytes(serialization.Encoding.PEM))
        private_write(directory / f'{name}.key', key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        if name == 'node':
            fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
    # 节点插件 bundle 使用 ML-DSA-87 发布签名；节点信任配置需要原始公钥字节。
    publisher = mldsa.MLDSA87PrivateKey.generate()
    private_write(directory / 'publisher.key', publisher.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    private_write(directory / 'publisher.pub', publisher.public_key().public_bytes_raw())
    return fingerprint


def ensure_client_ca(directory: Path, ca_bytes: bytes) -> None:
    """把额外的客户端 CA 追加进信任链；要求原始信任完整且文件私有。

    Args:
        directory: TLS 目录。
        ca_bytes: 待追加的 PEM CA 证书串。

    Raises:
        ValueError: 追加内容不是 CA 证书、信任链不完整或文件非私有普通文件时。
    """
    added = x509.load_pem_x509_certificates(ca_bytes)
    if not added or any(not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca for cert in added):
        raise ValueError('客户端信任必须为 CA 证书')
    path = directory / 'tls/client-ca.pem'
    server_ca = (directory / 'tls/ca.pem').read_bytes()
    if not path.exists() and not path.is_symlink():
        private_write(path, server_ca + b'\n' + ca_bytes)
        return
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('客户端 CA 文件必须为私有普通文件')
    present = x509.load_pem_x509_certificates(path.read_bytes())
    identities = {cert.fingerprint(hashes.SHA256()) for cert in present}
    if not all(cert.fingerprint(hashes.SHA256()) in identities for cert in x509.load_pem_x509_certificates(server_ca)):
        raise ValueError('客户端 CA 缺少本轮原始信任')
    missing = [cert for cert in added if cert.fingerprint(hashes.SHA256()) not in identities]
    if missing:
        with path.open('ab') as output:
            output.write(b'\n' + b''.join(cert.public_bytes(serialization.Encoding.PEM) for cert in missing))
            output.flush()
            os.fsync(output.fileno())


def ingress_configuration(state: dict, *, client_ca_file: str = 'ca.pem', network=None) -> str:
    """渲染 nginx TLS 入口配置（Panel/存储/CVAT 三 server 块）。

    Args:
        state: 验收栈状态字典。
        client_ca_file: 客户端 CA 文件名，仅允许 ca.pem 或 client-ca.pem。
        network: 网络配置，缺省取默认网络。

    Returns:
        完整的 nginx.conf 文本。

    Raises:
        ValueError: CA 文件名非法、Docker 宿主地址非明确私网 IPv4 时。
    """
    network = network or default_network()
    if client_ca_file not in {'ca.pem', 'client-ca.pem'}:
        raise ValueError('客户端 CA 文件名非法')
    gateway = state.get('docker_host_ipv4', network.container_host)
    if type(gateway) is not str:
        raise ValueError('Docker 宿主地址必须为字符串')
    if gateway != network.container_host:
        parsed = ipaddress.ip_address(gateway)
        if parsed.version != 4 or not parsed.is_private or parsed.is_unspecified or parsed.is_multicast:
            raise ValueError('Docker 宿主地址必须为明确的私网 IPv4')
    return '''events {}\nhttp {
  client_max_body_size 64m;
  map $http_upgrade $connection_upgrade { default upgrade; '' close; }
  server {
    listen 8443 ssl;
    ssl_certificate /cert/server.pem;
    ssl_certificate_key /cert/server.key;
    ssl_client_certificate /cert/CLIENT_CA_FILE;
    ssl_verify_client optional;
    location / {
      proxy_pass http://PANEL_UPSTREAM;
      proxy_set_header Host $http_host;
      proxy_set_header X-Forwarded-Proto https;
      proxy_set_header X-Node-Mtls-Proxy-Secret "PROXY_SECRET";
      proxy_set_header X-SSL-Client-Verify $ssl_client_verify;
      proxy_set_header X-SSL-Client-Cert $ssl_client_escaped_cert;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection $connection_upgrade;
      proxy_read_timeout 300s;
    }
  }
  server {
    listen 8445 ssl;
    ssl_certificate /cert/server.pem;
    ssl_certificate_key /cert/server.key;
    location / { proxy_pass http://STORAGE_UPSTREAM; proxy_set_header Host $http_host; }
  }
  server {
    listen 8446 ssl;
    ssl_certificate /cert/server.pem;
    ssl_certificate_key /cert/server.key;
    location / { proxy_pass http://CVAT_UPSTREAM; proxy_set_header Host $http_host; }
  }
}\n'''.replace('PROXY_SECRET', state['proxy_secret']).replace('CLIENT_CA_FILE', client_ca_file).replace('PANEL_UPSTREAM', f'{gateway}:{network.panel_port}').replace('STORAGE_UPSTREAM', f'{gateway}:{network.storage_port}').replace('CVAT_UPSTREAM', f'{gateway}:{network.cvat_port}')


def initialize(address: str) -> Path:
    """创建独占验收栈：私有目录、随机凭据、TLS 证书与状态文件。

    Args:
        address: 验收入口地址，必须为私网地址。

    Returns:
        state.json 的路径。

    Raises:
        ValueError: 入口地址非私网时。
    """
    network = default_network()
    if not ipaddress.ip_address(address).is_private:
        raise ValueError('验收入口必须绑定私网地址')
    directory = Path(tempfile.mkdtemp(prefix='training-platform-acceptance-'))
    directory.chmod(0o700)
    tls_directory = directory / 'tls'
    tls_directory.mkdir(mode=0o700)
    private_write(directory / 'network.json', json.dumps({
        'bind_host': network.bind_host, 'container_host': network.container_host,
        'panel_port': network.panel_port, 'database_port': network.database_port, 'redis_port': network.redis_port,
        'storage_port': network.storage_port, 'telemetry_port': network.telemetry_port,
        'node_tls_port': network.node_tls_port, 'storage_tls_port': network.storage_tls_port,
        'cvat_tls_port': network.cvat_tls_port, 'cvat_port': network.cvat_port,
        'trusted_proxy_cidrs': list(network.trusted_proxy_cidrs)}))
    state = {
        'owner': 'training-platform-' + uuid4().hex[:12], 'address': address,
        'images': {key: docker('image', 'inspect', '--format', '{{.Id}}', image) for key, image in IMAGES.items()},
        'database_password': secrets.token_urlsafe(32), 'secret_key': secrets.token_urlsafe(48),
        'jwt_key': secrets.token_urlsafe(48), 'proxy_secret': secrets.token_urlsafe(48),
        's3_root_user': 'root' + secrets.token_hex(8), 's3_root_password': secrets.token_urlsafe(32),
        's3_user': 'training' + secrets.token_hex(8), 's3_password': secrets.token_urlsafe(32),
        'node_fingerprint': certificates(tls_directory, address),
    }
    private_write(directory / 'state.json', json.dumps(state))
    for name in ('postgres', 'redis', 's3', 'media'):
        (directory / name).mkdir(mode=0o700)
    configuration = ingress_configuration(state)
    private_write(directory / 'nginx.conf', configuration)
    return directory / 'state.json'


def read_state(path: Path) -> dict:
    """读取并严格校验验收状态文件（私有、owner 合法、镜像固定摘要）。

    Args:
        path: state.json 路径。

    Returns:
        校验通过的状态字典。

    Raises:
        ValueError: 文件或父目录非私有、标识非法或镜像未固定摘要时。
    """
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.parent.stat().st_mode & 0o077:
        raise ValueError('验收状态及其目录必须为私有文件')
    state = json.loads(path.read_text())
    if type(state) is not dict or re.fullmatch(r'training-platform-[0-9a-f]{12}', state.get('owner', '')) is None:
        raise ValueError('验收资源标识非法')
    if set(state.get('images', {})) != set(IMAGES) or any(re.fullmatch(r'sha256:[0-9a-f]{64}', image) is None for image in state['images'].values()):
        raise ValueError('验收镜像必须固定为本地内容摘要')
    return state


def nginx_options(directory: Path, state: dict, *, publish: bool = True) -> list[str]:
    """构造 nginx 容器的挂载与端口发布参数。

    Args:
        directory: 验收栈状态目录。
        state: 验收栈状态字典。
        publish: 是否发布 TLS 入口端口。

    Returns:
        docker run 的附加参数列表。

    Raises:
        ValueError: 客户端 CA 文件非私有普通文件时。
    """
    network = network_for(directory / 'state.json')
    options = ['--memory=128m', '--mount', f'type=bind,src={directory}/nginx.conf,dst=/etc/nginx/nginx.conf,readonly']
    names = ('server.pem', 'server.key', 'ca.pem')
    client_ca = directory / 'tls/client-ca.pem'
    if client_ca.exists() or client_ca.is_symlink():
        if client_ca.is_symlink() or not client_ca.is_file() or client_ca.stat().st_mode & 0o077:
            raise ValueError('客户端 CA 文件必须为私有普通文件')
        names += ('client-ca.pem',)
    for name in names:
        options.extend(['--mount', f'type=bind,src={directory}/tls/{name},dst=/cert/{name},readonly'])
    if publish:
        for public_port, internal_port in ((network.node_tls_port, 8443), (network.storage_tls_port, 8445), (network.cvat_tls_port, 8446)):
            options.extend(['--publish', f'{state["address"]}:{public_port}:{internal_port}'])
            if state['address'] != network.bind_host:
                options.extend(['--publish', f'{network.bind_host}:{public_port}:{internal_port}'])
    return options


def refresh_ingress(path: Path, state: dict) -> None:
    """校验入口归属后原子替换 nginx 配置并重建入口容器。

    Args:
        path: state.json 路径。
        state: 验收栈状态字典。

    Raises:
        RuntimeError: 现有 nginx 容器不属于本轮验收时。
    """
    name = state['owner'] + '-nginx'
    owner = docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', name)
    if owner != state['owner']:
        raise RuntimeError('TLS 入口不属于本轮验收')
    temporary = path.parent / ('nginx-' + uuid4().hex + '.conf')
    client_ca = 'client-ca.pem' if (path.parent / 'tls/client-ca.pem').is_file() else 'ca.pem'
    private_write(temporary, ingress_configuration(state, client_ca_file=client_ca, network=network_for(path)))
    temporary.replace(path.parent / 'nginx.conf')
    docker('run', '--rm', '--pull=never', *nginx_options(path.parent, state, publish=False),
        state['images']['nginx'], 'nginx', '-t')
    docker('rm', '--force', name)
    docker('run', '--detach', '--pull=never', '--name', name, '--label', f'{OWNER_LABEL}={state["owner"]}',
        '--pids-limit=256', '--security-opt=no-new-privileges', *nginx_options(path.parent, state), state['images']['nginx'])
    print('独占 TLS 入口已更新')


def start(path: Path, state: dict) -> None:
    """启动本轮独占的 PostgreSQL、Redis、RustFS 与 TLS 入口容器。

    Args:
        path: state.json 路径。
        state: 验收栈状态字典。

    Raises:
        RuntimeError: 同名基础容器已存在时（要求先查看状态或明确回收）。
    """
    network = network_for(path)
    directory, owner = path.parent, state['owner']
    existing = docker('ps', '-a', '--filter', f'label={OWNER_LABEL}={owner}', '--format', '{{.Names}}').splitlines()
    infrastructure = {
        owner + '-postgres', owner + '-redis', owner + '-s3', owner + '-nginx',
    }
    if infrastructure.intersection(existing):
        raise RuntimeError('本轮基础容器已存在，请先查看状态或明确回收')
    commands = [
        ('postgres', ['--publish', f'{network.bind_host}:{network.database_port}:5432', '--memory=768m', '--env', 'POSTGRES_PASSWORD',
            '--env', 'POSTGRES_DB=training_acceptance', '--mount', f'type=bind,src={directory}/postgres,dst=/var/lib/postgresql/data']),
        ('redis', ['--publish', f'{network.bind_host}:{network.redis_port}:6379', '--memory=192m']),
        ('s3', ['--publish', f'{network.bind_host}:{network.storage_port}:9000', '--memory=512m', '--env', 'RUSTFS_ACCESS_KEY', '--env', 'RUSTFS_SECRET_KEY',
            '--env', 'RUSTFS_VOLUMES=/data', '--env', 'RUSTFS_ADDRESS=0.0.0.0:9000',
            '--mount', f'type=bind,src={directory}/s3,dst=/data']),
        ('nginx', nginx_options(directory, state)),
    ]
    environment = os.environ.copy()
    environment.update({'POSTGRES_PASSWORD': state['database_password'], 'RUSTFS_ACCESS_KEY': state['s3_root_user'],
        'RUSTFS_SECRET_KEY': state['s3_root_password']})
    for service, arguments in commands:
        suffix = [] if service == 's3' else []
        if service == 'redis':
            suffix = ['redis-server', '--save', '', '--appendonly', 'no']
        docker('run', '--detach', '--pull=never', '--name', owner + '-' + service, '--label', f'{OWNER_LABEL}={owner}',
            '--pids-limit=256', '--security-opt=no-new-privileges', *arguments, state['images'][service], *suffix,
            environment=environment)
    print('已启动独占 PostgreSQL、Redis、RustFS 和 TLS 入口')


def environment_for(path: Path, state: dict) -> dict[str, str]:
    """组装独立验收栈子进程环境变量（数据库/Redis/S3/TDengine/mTLS 等）。

    Args:
        path: state.json 路径。
        state: 验收栈状态字典。

    Returns:
        合并后的环境变量字典。

    Raises:
        RuntimeError: TDengine 回执缺失、非私有或不属于本轮验收时。
    """
    network = network_for(path)
    telemetry = path.parent / 'telemetry.json'
    if telemetry.is_symlink() or not telemetry.is_file() or telemetry.stat().st_mode & 0o077:
        raise RuntimeError('独立验收 TDengine 配置尚未建立')
    telemetry_state = json.loads(telemetry.read_text())
    if telemetry_state.get('owner') != state['owner'] or re.fullmatch(r'Ta[0-9a-f]{20}9!', telemetry_state.get('password', '')) is None:
        raise RuntimeError('TDengine 配置不属于本轮验收')
    environment = os.environ.copy()
    environment.update({
        'TRAINING_E2E_NETWORK_CONFIG': str(network_path(path)),
        'TRAINING_CVAT_PORT': str(network.cvat_port),
        'TRAINING_E2E_DISPOSABLE': '1', 'TRAINING_E2E_CONTAINER': '0',
        'TRAINING_E2E_STATE_DIRECTORY': str(path.parent),
        'DJANGO_SETTINGS_MODULE': 'disposable_settings', 'DEBUG': 'True', 'SKIP_READY_DB_ACCESS': '1',
        'TENON_FORCE_SQLITE': 'False',
        'DJANGO_SECRET_KEY': state['secret_key'], 'JWT_SECRET_KEY': state['jwt_key'],
        'DATABASE_URL': f'postgresql://postgres:{state["database_password"]}@{network.bind_host}:{network.database_port}/training_acceptance',
        'REDIS_URL': network.redis_url, 'S3_ENDPOINT': network.storage_endpoint,
        # Docker Desktop 容器无法访问宿主机 LAN 地址，容器侧需经 host.docker.internal
        # 访问验收对象存储入口；远端节点可用 --add-host 把该名称指向宿主机 LAN。
        'S3_PUBLIC_ENDPOINT': os.environ.get('TENON_ACCEPTANCE_S3_PUBLIC_ENDPOINT')
        or f'{state["address"]}:{network.storage_tls_port}',
        'S3_ACCESS_KEY': state['s3_user'],
        'S3_SECRET_KEY': state['s3_password'], 'S3_BUCKET': 'training-acceptance',
        'S3_SECURE': 'False', 'S3_PUBLIC_SECURE': 'True',
        'TRAINING_E2E_TDENGINE_PASSWORD': telemetry_state['password'],
        'TDENGINE_URL': network.telemetry_url, 'TDENGINE_DB': 'training_acceptance',
        'TDENGINE_USER': 'root', 'TDENGINE_PASSWORD': telemetry_state['password'],
        'TDENGINE_KEEP_DAYS': '180',
        'TENON_WORKER_MODE': 'standalone', 'NODE_MTLS_MODE': 'required',
        'NODE_MTLS_TRUSTED_PROXY_CIDRS': ','.join(network.trusted_proxy_cidrs),
        'NODE_MTLS_PROXY_SECRET': state['proxy_secret'],
        'PLUGIN_BUNDLE_SIGNING_PRIVATE_KEY_FILE': str(path.parent / 'tls/publisher.key'),
        'PLUGIN_BUNDLE_SIGNING_KEY_ID': state['owner'],
        'PYTHONPATH': os.pathsep.join([str(Path(__file__).parent), str(ROOT)]),
        'REQUESTS_CA_BUNDLE': str(path.parent / 'tls/ca.pem'),
    })
    for suffix in ('ENDPOINT', 'PUBLIC_ENDPOINT', 'ACCESS_KEY', 'SECRET_KEY', 'BUCKET', 'SECURE', 'PUBLIC_SECURE'):
        environment['RUSTFS_' + suffix] = environment['S3_' + suffix]
    return environment


def start_telemetry(path: Path, state: dict) -> None:
    """启动独立 TDengine 容器，等待就绪并轮换初始 root 口令。

    Args:
        path: state.json 路径。
        state: 验收栈状态字典。

    Raises:
        RuntimeError: 回执非法、同名容器归属不符或 60 秒内未就绪时。
    """
    network = network_for(path)
    import requests
    receipt = path.parent / 'telemetry.json'
    temporary = receipt.with_suffix('.new')
    image = docker('image', 'inspect', '--format', '{{.Id}}', 'tdengine/tdengine:latest')
    existing = docker('ps', '-aq', '--filter', f'name=^/{state["owner"]}-tdengine$')
    previous = None
    pending = None
    for candidate in (receipt, temporary):
        if not candidate.exists():
            continue
        if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_mode & 0o077:
            raise RuntimeError('TDengine 回执必须为私有文件')
        value = json.loads(candidate.read_text())
        if (value.get('owner') != state['owner'] or value.get('image') != image
                or re.fullmatch(r'Ta[0-9a-f]{20}9!', value.get('password', '')) is None):
            raise RuntimeError('TDengine 回执与本轮资源不符')
        if candidate == receipt:
            previous = value
        else:
            pending = value
    if existing:
        owner = docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', existing)
        if owner != state['owner']:
            raise RuntimeError('同名 TDengine 容器不属于本轮验收')
        if previous is None and pending is None:
            raise RuntimeError('既有 TDengine 缺少本轮私有回执')
    password = pending['password'] if pending else previous['password'] if previous else 'Ta' + secrets.token_hex(10) + '9!'
    if pending is None:
        private_write(temporary, json.dumps({'owner': state['owner'], 'password': password, 'image': image}))
    if not existing:
        docker('run', '--detach', '--pull=never', '--name', state['owner'] + '-tdengine',
            '--label', f'{OWNER_LABEL}={state["owner"]}', '--publish', f'{network.bind_host}:{network.telemetry_port}:6041',
            '--memory=1536m', '--pids-limit=512', '--security-opt=no-new-privileges',
            '--tmpfs', '/var/lib/taos:rw,nosuid,nodev,size=4g', '--tmpfs', '/var/log/taos:rw,nosuid,nodev,size=128m', image)
    session = requests.Session()
    session.trust_env = False
    deadline = monotonic() + 60
    try:
        while True:
            try:
                verified = session.post(network.telemetry_url + '/rest/sql', auth=('root', password),
                    data='SELECT SERVER_VERSION()', timeout=3)
                successful = verified.status_code == 200 and verified.json().get('code') == 0
                if successful:
                    temporary.replace(receipt)
                    break
                for credential in ([previous['password']] if previous else []) + ['taosdata']:
                    response = session.post(network.telemetry_url + '/rest/sql', auth=('root', credential),
                        data=f"ALTER USER root PASS '{password}'", timeout=3)
                    if response.status_code == 200 and response.json().get('code') == 0:
                        successful = True
                        break
                if successful:
                    temporary.replace(receipt)
                    break
            except (requests.RequestException, ValueError):
                pass
            if monotonic() >= deadline:
                raise RuntimeError('独立 TDengine 未能就绪并完成口令轮换')
            sleep(1)
    finally:
        session.close()
    print('独立 TDengine 已启动并轮换初始口令')


def main() -> int:
    """命令行入口：init/start/telemetry/ingress/status/stop/run 子命令分发。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('init', 'start', 'telemetry', 'ingress', 'status', 'stop', 'run'))
    parser.add_argument('--state', type=Path)
    parser.add_argument('--address', default=os.getenv('TRAINING_E2E_PUBLIC_HOST'))
    supplied = sys.argv[1:]
    boundary = supplied.index('--') if '--' in supplied else len(supplied)
    arguments = parser.parse_args(supplied[:boundary])
    if arguments.action == 'init':
        if not arguments.address:
            parser.error('init 需要 --address 或 TRAINING_E2E_PUBLIC_HOST')
        print(initialize(arguments.address))
        return 0
    if arguments.state is None:
        parser.error('需要本轮私有 --state 文件')
    path = arguments.state.absolute()
    state = read_state(path)
    if arguments.action == 'start':
        start(path, state)
    elif arguments.action == 'telemetry':
        start_telemetry(path, state)
    elif arguments.action == 'ingress':
        refresh_ingress(path, state)
    elif arguments.action == 'status':
        print(docker('ps', '-a', '--filter', f'label={OWNER_LABEL}={state["owner"]}', '--format', '{{.Names}} {{.Status}}'))
    elif arguments.action == 'stop':
        names = docker('ps', '-a', '--filter', f'label={OWNER_LABEL}={state["owner"]}', '--format', '{{.ID}}').split()
        if names:
            docker('rm', '--force', *names)
        print('本轮容器已回收；私有数据目录保留')
    else:
        command = supplied[boundary + 1:]
        if not command:
            parser.error('run 需要实际命令')
        return subprocess.run(command, cwd=ROOT, env=environment_for(path, state), check=False).returncode
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
