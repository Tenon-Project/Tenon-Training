"""向明确指定的测试机或本机 Docker 部署本轮独占的证书认证节点。"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID
from urllib.parse import urlsplit
import certifi

from cryptography.hazmat.primitives import serialization

if __package__:
    from .disposable_stack import OWNER_LABEL, docker, environment_for, private_write, read_state, default_network, network_for
else:
    from disposable_stack import OWNER_LABEL, docker, environment_for, private_write, read_state, default_network, network_for


def require_idle_gpu_node(owner: str, container: str, environment: dict[str, str]) -> None:
    """校验节点容器归属且 GPU 无计算进程，确保空闲独占。

    Args:
        owner: 本轮验收的归属标签。
        container: 容器名称。
        environment: docker 命令环境变量。

    Raises:
        RuntimeError: 容器归属不一致或 GPU 存在计算进程时。
    """
    actual_owner = docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}',
        container, environment=environment)
    if actual_owner != owner:
        raise RuntimeError('GPU 验收节点容器归属不一致')
    processes = docker('exec', container, 'nvidia-smi', '--query-compute-apps=gpu_uuid',
        '--format=csv,noheader', environment=environment)
    if processes.strip():
        raise RuntimeError('GPU 存在计算进程，不能作为空闲独占设备执行拓扑验收')


def verify_image_source(image: str, repository: Path, environment: dict[str, str]) -> None:
    """在隔离容器内计算镜像源码哈希并与伴生仓库比对。

    Args:
        image: 待验证的节点镜像 ID。
        repository: node 伴生仓库路径。
        environment: docker 命令环境变量。

    Raises:
        RuntimeError: 镜像源码与当前伴生仓库不一致时。
    """
    expected = {str(path.relative_to(repository)): hashlib.sha256(path.read_bytes()).hexdigest()
        for name in ('node_agent', 'utils') for path in (repository / name).rglob('*.py')}
    script = ('import hashlib,json,pathlib; root=pathlib.Path("/app"); '
        'print(json.dumps({str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() '
        'for name in ("node_agent","utils") for p in (root/name).rglob("*.py")}))')
    actual = json.loads(docker('run', '--rm', '--network=none', '--read-only', '--cap-drop=ALL',
        '--security-opt=no-new-privileges', '--entrypoint=python', image, '-c', script, environment=environment))
    if not expected or actual != expected:
        raise RuntimeError('节点镜像源码与当前伴生仓库不一致，请重新构建')


def _endpoint_host(value: object) -> str:
    """从 URL 或 host:port 字符串中提取小写主机名。"""
    text = str(value or '').strip()
    if not text:
        return ''
    if '://' not in text:
        text = '//' + text
    return str(urlsplit(text).hostname or '').strip().lower()


def _trusted_download_hosts(state_path: Path, state: dict, server_host: str) -> str:
    """汇总节点可信下载主机列表（Panel 地址与 S3 公共端点主机）。"""
    public_endpoint = environment_for(state_path, state).get('S3_PUBLIC_ENDPOINT', '')
    hosts = {
        str(server_host).strip().lower(),
        str(state.get('address') or '').strip().lower(),
        _endpoint_host(public_endpoint),
    }
    return ','.join(sorted(host for host in hosts if host))


def ensure_spiffe_node_certificate(directory: Path, node_uuid: str) -> str:
    """确保节点客户端证书携带网关要求的 SPIFFE URI SAN。

    网关从客户端证书的 ``spiffe://tenon.local/node/<uuid>`` SAN 绑定节点身份，
    静态验收证书在节点创建前生成，需在拿到节点 UUID 后重签。

    Args:
        directory: 本轮私有 TLS 目录，包含 ``ca.pem``、``ca.key``。
        node_uuid: 验收数据库中的节点 UUID。

    Returns:
        新客户端证书的 SHA-256 指纹（十六进制）。
    """
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    expected_uri = 'spiffe://tenon.local/node/' + node_uuid
    certificate_path = directory / 'node.pem'
    key_path = directory / 'node.key'
    existing = x509.load_pem_x509_certificate(certificate_path.read_bytes())
    try:
        existing_uris = existing.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(x509.UniformResourceIdentifier)
    except x509.ExtensionNotFound:
        existing_uris = []
    if any(str(uri) == expected_uri for uri in existing_uris):
        return existing.fingerprint(hashes.SHA256()).hex()
    ca_certificate = x509.load_pem_x509_certificate((directory / 'ca.pem').read_bytes())
    ca_key = serialization.load_pem_private_key((directory / 'ca.key').read_bytes(), password=None)
    now = datetime.now(timezone.utc)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    certificate = (x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'training-acceptance-node')]))
        .issuer_name(ca_certificate.subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
            ca_certificate.public_key()), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
            key_encipherment=True, data_encipherment=False, key_agreement=False,
            key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=True)
        .add_extension(x509.SubjectAlternativeName([
            x509.UniformResourceIdentifier(expected_uri)]), critical=False)
        .sign(ca_key, hashes.SHA256()))
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    certificate_path.chmod(0o600)
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key_path.chmod(0o600)
    return certificate.fingerprint(hashes.SHA256()).hex()


GATEWAY_MTLS_PORT = 18441


def _node_values(
    *, node: dict, owner: str, server_host: str, tls_root: str,
    signing_key: str, trusted_download_hosts: str, server_port: int | None = None,
    host_data_root: str = '', gateway_endpoint: str = '',
) -> dict:
    """组装节点 config.toml 的 server/safe/plugin_runtime 三段配置。"""
    safe = {
        'execute_command': True, 'process_kill': True, 'load_plugins': True,
        'load_plugin_dependencies': False, 'allow_plugin_sandbox_disable': False,
        'docker_manager': True, 'docker_container_manage': True, 'docker_image_manage': True,
        'allow_docker_privileged': False, 'allow_docker_host_mounts': False,
        'allow_unrestricted_docker_registries': False,
        'trusted_download_hosts': trusted_download_hosts,
        'allow_insecure_trusted_download_http': False,
    }
    if host_data_root:
        safe['host_data_root'] = host_data_root
    server = {
        'server_host': server_host, 'server_port': server_port or default_network().node_tls_port, 'enable_SSL': True,
        'client_name': node['name'], 'client_token': node['token'], 're_connect': True,
        'require_mtls': True, 'tls_ca_file': tls_root + '/ca.pem',
        'tls_client_cert_file': tls_root + '/node.pem', 'tls_client_key_file': tls_root + '/node.key',
    }
    if gateway_endpoint:
        server['gateway_grpc_endpoint'] = gateway_endpoint
    return {
        'server': server,
        'safe': safe,
        'plugin_runtime': {
            'trusted_signing_keys': [owner + ':' + signing_key],
            'worker_require_os_sandbox': True,
            'sandbox_user': 'nobody',
        },
    }


def _write_config(path: Path, values: dict) -> None:
    """渲染节点 TOML 配置；已存在时要求与本轮身份完全一致否则报错。"""
    lines = []
    for section, fields in values.items():
        lines.append('[' + section + ']')
        lines.extend(key + ' = ' + json.dumps(value) for key, value in fields.items())
    configuration = '\n'.join(lines) + '\n'
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.stat().st_mode & 0o077 or path.read_text() != configuration:
            raise RuntimeError('既有节点配置与本轮身份不一致')
    else:
        private_write(path, configuration)


def _receipt_path(state_path: Path, local: bool) -> Path:
    """返回本轮节点部署回执路径（本机或远程）。"""
    return state_path.parent / ('local-node.json' if local else 'remote-node.json')


def _docker_environment(host: str | None) -> dict[str, str]:
    """构造 docker CLI 环境；给定 host 时通过 SSH 连接远程 Docker。"""
    names = ('PATH', 'HOME', 'DOCKER_CONFIG', 'SSH_AUTH_SOCK', 'TMPDIR', 'LANG', 'LC_ALL',
        'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY')
    environment = {name: os.environ[name] for name in names if name in os.environ}
    if host:
        environment['DOCKER_HOST'] = 'ssh://' + host
    return environment


def _node_resources(owner: str, slot: str = '') -> tuple[str, str]:
    """按归属与槽位推导节点容器名与远端数据目录。

    Args:
        owner: 本轮验收归属标签（training-platform- 前缀 + 12 位十六进制）。
        slot: 可选槽位后缀。

    Returns:
        (容器名, 远端目录路径) 二元组。

    Raises:
        ValueError: 归属或槽位格式非法时。
    """
    if re.fullmatch(r'training-platform-[0-9a-f]{12}', owner) is None:
        raise ValueError('节点资源归属非法')
    if slot and re.fullmatch(r'[a-z][a-z0-9-]{0,15}', slot) is None:
        raise ValueError('节点槽位非法')
    return owner + '-node' + ('-' + slot if slot else ''), '/var/tmp/' + owner + ('-node-' + slot if slot else '')


def assigned_node_target(state_path: Path, node_uuid: str) -> tuple[str, str]:
    """解析指定节点 UUID 的部署目标（SSH 测试机与容器名）。

    Args:
        state_path: 验收栈状态文件路径。
        node_uuid: 目标节点 UUID。

    Returns:
        (测试机地址, 容器名) 二元组。

    Raises:
        ValueError: 回执缺失/非法、节点不属于本轮拓扑或地址无效时。
    """
    state = read_state(state_path)
    node_uuid = str(UUID(node_uuid))

    def receipt(name: str) -> dict:
        path = state_path.parent / name
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError('节点回执必须为私有普通文件')
        value = json.loads(path.read_text())
        if type(value) is not dict:
            raise ValueError('节点回执无效')
        return value

    if receipt('node.json').get('uuid') == node_uuid:
        remote = receipt('remote-node.json')
        host, slot = remote.get('host'), ''
        if remote.get('directory') != _node_resources(state['owner'])[1]:
            raise ValueError('节点回执目录不属于本轮验收')
    else:
        topology = receipt('gpu-topology.json')
        if topology.get('owner') != state['owner'] or type(topology.get('nodes')) is not list:
            raise ValueError('节点拓扑不属于本轮验收')
        matches = [row for row in topology['nodes'] if type(row) is dict and row.get('node_uuid') == node_uuid]
        if len(matches) != 1 or matches[0].get('slot') not in {'single-a', 'single-b', 'dual'}:
            raise ValueError('已分配节点不在本轮拓扑中')
        host, slot = topology.get('host'), matches[0]['slot']
    if type(host) is not str or re.fullmatch(r'[a-z_][a-z0-9_-]*@(?:[0-9]{1,3}\.){3}[0-9]{1,3}', host) is None:
        raise ValueError('远程测试机地址无效')
    return host, _node_resources(state['owner'], slot)[0]


def _gpu_request(value: str) -> str:
    """校验并规范化 --gpus 参数（空/all/数量/device= 列表）。"""
    if len(value) > 1 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if value in {'', 'all'} or re.fullmatch(r'[1-9][0-9]?', value):
        return value
    if not value.startswith('device='):
        raise ValueError('GPU 设备参数非法')
    devices = value[7:].split(',')
    if (not 1 <= len(devices) <= 8 or len(set(devices)) != len(devices)
            or any(re.fullmatch(r'(?:[0-9]{1,2}|GPU-[0-9a-fA-F-]{36})', device) is None for device in devices)):
        raise ValueError('GPU 设备参数非法')
    return '"' + value + '"' if len(devices) > 1 else value


def main() -> None:
    """命令行入口：管理本轮独占验收节点的生命周期（start/status/stop/purge）。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'status', 'stop', 'purge'))
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--host', help='SSH 测试机账户与 IP；使用 --local 时省略')
    parser.add_argument('--local', action='store_true', help='在本机 Docker 启动验收节点')
    parser.add_argument('--slot', default='', help='同一验收栈中的独立节点槽位')
    parser.add_argument('--gpus', default='', help='可选 GPU 设备，例如 all 或 device=0')
    parser.add_argument('--image', default='tenon-node:training-audit-20261029')
    parser.add_argument('--source', type=Path, default=next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file()) / 'node')
    arguments = parser.parse_args()
    if arguments.local and arguments.host:
        raise ValueError('--local 与 --host 不能同时使用')
    if not arguments.local and re.fullmatch(r'[a-z_][a-z0-9_-]*@(?:[0-9]{1,3}\.){3}[0-9]{1,3}', arguments.host or '') is None:
        raise ValueError('需要显式的 SSH 测试机账户和 IP，或使用 --local')
    state_path = arguments.state.absolute()
    state = read_state(state_path)
    owner = state['owner']
    container_name, remote_directory = _node_resources(owner, arguments.slot)
    gpu_request = _gpu_request(arguments.gpus)
    if arguments.action == 'start' and arguments.slot and not arguments.gpus.startswith('device='):
        raise ValueError('分区节点需要显式指定 GPU 设备')
    local = arguments.local
    receipt = _receipt_path(state_path, local)
    previous = None
    if receipt.exists() or receipt.is_symlink():
        if receipt.is_symlink() or receipt.stat().st_mode & 0o077:
            raise ValueError('节点部署回执必须为私有文件')
        previous = json.loads(receipt.read_text())
        if type(previous) is not dict or re.fullmatch(r'sha256:[0-9a-f]{64}', previous.get('image', '')) is None:
            raise ValueError('节点部署回执镜像非法')
        if local and (previous.get('local') is not True or previous.get('directory') != str(state_path.parent)):
            raise ValueError('本机节点与本轮部署回执不一致')
        if not local and (previous.get('host') != arguments.host or previous.get('directory') != remote_directory):
            raise ValueError('测试机与本轮节点部署回执不一致')
    elif arguments.action != 'start':
        raise ValueError('缺少本轮节点部署回执')
    environment = _docker_environment(None if local else arguments.host)
    if arguments.action != 'start':
        ids = docker('ps', '-a', '--filter', f'name=^/{container_name}$',
            '--filter', f'label={OWNER_LABEL}={owner}', '--format', '{{.ID}}', environment=environment).split()
        for identity in ids:
            actual_owner = docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}',
                identity, environment=environment)
            if actual_owner != owner:
                raise RuntimeError('节点容器归属与本轮验收不一致')
        if arguments.action in {'stop', 'purge'} and ids:
            docker('rm', '--force', *ids, environment=environment)
        if arguments.action == 'purge':
            if local:
                for path in (state_path.parent / 'local-node-config.toml', receipt):
                    if path.exists() and not path.is_symlink():
                        path.unlink()
                print('本机验收节点容器、配置与回执已回收')
            else:
                cleanup = ('import pathlib,shutil; root=pathlib.Path("/owned"); '
                    '[(shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()) for p in root.iterdir()]')
                docker('run', '--rm', '--network=none', '--read-only', '--user=0:0',
                    '--mount', f'type=bind,src={previous["directory"]},dst=/owned',
                    '--entrypoint=python', previous['image'], '-c', cleanup, environment=environment)
                subprocess.run(['ssh', '-o', 'BatchMode=yes', arguments.host, 'rmdir', previous['directory']],
                    check=True, capture_output=True, timeout=20)
                print('本轮远端目录、节点凭据与私钥已回收')
        elif arguments.action == 'status':
            print(docker('ps', '-a', '--filter', f'name=^/{container_name}$', '--format', '{{.Names}} {{.Status}}', environment=environment))
        return
    image_id = docker('image', 'inspect', '--format', '{{.Id}}', arguments.image, environment=environment)
    if re.fullmatch(r'sha256:[0-9a-f]{64}', image_id) is None:
        raise ValueError('测试节点镜像摘要非法')
    verify_image_source(image_id, arguments.source.resolve(strict=True), environment)
    node = json.loads((state_path.parent / 'node.json').read_text())
    ensure_spiffe_node_certificate(state_path.parent / 'tls', str(node['uuid']))
    public_bytes = (state_path.parent / 'tls/publisher.pub').read_bytes()
    signing_key = base64.b64encode(public_bytes).decode()
    server_host = network_for(state_path).container_host if local else state['address']
    tls_root = '/run/acceptance/tls' if local else remote_directory
    config_path = state_path.parent / ('local-node-config.toml' if local else 'node-config.toml')
    local_data_root = state_path.parent / 'node-data'
    if local:
        local_data_root.mkdir(mode=0o700, exist_ok=True)
    values = _node_values(
        node=node,
        owner=owner,
        server_host=server_host,
        tls_root=tls_root,
        signing_key=signing_key,
        trusted_download_hosts=_trusted_download_hosts(state_path, state, server_host),
        server_port=network_for(state_path).node_tls_port,
        host_data_root=str(local_data_root) if local else '',
        gateway_endpoint=(
            network_for(state_path).container_host if local else str(state['address'])
        ) + ':' + str(GATEWAY_MTLS_PORT),
    )
    _write_config(config_path, values)
    bundle = state_path.parent / 'node-ca-bundle.pem'
    combined = Path(certifi.where()).read_bytes() + b'\n' + (state_path.parent / 'tls/ca.pem').read_bytes()
    if bundle.exists() or bundle.is_symlink():
        if bundle.is_symlink() or bundle.stat().st_mode & 0o077 or bundle.read_bytes() != combined:
            raise RuntimeError('节点 CA 与本轮验收不一致')
    else:
        private_write(bundle, combined)
    if local:
        tls_mounts = [argument for name in ('ca.pem', 'node.pem', 'node.key') for argument in (
            '--mount', f'type=bind,src={state_path.parent}/tls/{name},dst=/run/acceptance/tls/{name},readonly')]
        docker('run', '--detach', '--pull=never', '--name', container_name, '--label', f'{OWNER_LABEL}={owner}',
            '--entrypoint', 'python',
            '--add-host', network_for(state_path).container_host + ':host-gateway',
            '--add-host', str(state['address']) + ':host-gateway',
            '--workdir', '/app',
            *tls_mounts,
            '--mount', f'type=bind,src={bundle},dst=/run/acceptance/node-ca-bundle.pem,readonly',
            '--mount', f'type=bind,src={config_path},dst=/app/config.toml,readonly',
            '--mount', f'type=bind,src={local_data_root},dst=/app/data',
            '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
            *(('--gpus', gpu_request) if gpu_request else ()),
            '--env', 'SSL_CERT_FILE=/run/acceptance/node-ca-bundle.pem',
            '--env', 'REQUESTS_CA_BUNDLE=/run/acceptance/node-ca-bundle.pem',
            '--memory=2g', '--cpus=2', '--pids-limit=512',
            '--user=0:0', '--security-opt=no-new-privileges', '--cap-drop=ALL',
            '--cap-add=SETUID', '--cap-add=SETGID', '--cap-add=CHOWN', '--cap-add=FOWNER', '--cap-add=DAC_OVERRIDE',
            # 本机验收节点运行在 Docker Desktop Linux VM 内，磁盘配额卷需要
            # 创建并挂载 loop 文件系统；Docker Desktop 的默认 seccomp 会拦截
            # mount，只有 privileged 才能完成该测试环境路径。
            '--privileged',
            image_id, '-m', 'node_agent', environment=environment)
        temporary = receipt.with_suffix('.new')
        private_write(temporary, json.dumps({'local': True, 'directory': str(state_path.parent), 'image': image_id}))
        temporary.replace(receipt)
        print('本机 Docker 验收节点已启动；mTLS、发布签名及 OS 沙箱保持启用')
        return
    remote = remote_directory
    subprocess.run(['ssh', '-o', 'BatchMode=yes', arguments.host, 'install', '-d', '-m', '700', remote],
        check=True, timeout=20, capture_output=True)
    files = [(config_path, 'config.toml'), (bundle, 'ca-bundle.pem'),
        *[(state_path.parent / 'tls' / name, name) for name in ('ca.pem', 'node.pem', 'node.key')]]
    for source, target in files:
        subprocess.run(['scp', '-q', '-p', str(source), arguments.host + ':' + remote + '/' + target],
            check=True, timeout=30, capture_output=True)
    docker('run', '--detach', '--pull=never', '--name', container_name, '--label', f'{OWNER_LABEL}={owner}',
        '--entrypoint', 'python', '--workdir', remote, '--mount', f'type=bind,src={remote},dst={remote}',
        '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
        '--gpus', gpu_request or 'device=0', '--memory=2g', '--cpus=2', '--pids-limit=512',
        '--env', 'SSL_CERT_FILE=' + remote + '/ca-bundle.pem',
        '--env', 'REQUESTS_CA_BUNDLE=' + remote + '/ca-bundle.pem',
        '--user=0:0', '--security-opt=no-new-privileges', '--cap-drop=ALL',
        '--cap-add=SETUID', '--cap-add=SETGID', '--cap-add=CHOWN', '--cap-add=FOWNER', '--cap-add=DAC_OVERRIDE',
        image_id, '-m', 'node_agent', environment=environment)
    temporary = receipt.with_suffix('.new')
    private_write(temporary, json.dumps({'host': arguments.host, 'directory': remote, 'image': image_id}))
    temporary.replace(receipt)
    print('独占测试节点已启动；mTLS、发布签名及 OS 沙箱保持启用')


if __name__ == '__main__':
    main()
