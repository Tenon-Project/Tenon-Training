"""管理停机恢复测试的独立 Panel、Worker 和 Scheduler。"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
from pathlib import Path
from time import monotonic, sleep
import re
import certifi
import requests
import hashlib
import ipaddress
from urllib.parse import urlsplit, urlunsplit

from disposable_stack import OWNER_LABEL, docker, environment_for, private_write, read_state, network_for, network_path, default_network


def wait_for_panel(url: str | None = None) -> None:
    """等待本轮真实认证入口就绪，不把容器启动等同于应用可用。"""
    url = url or default_network().panel_url
    deadline = monotonic() + 60
    with requests.Session() as session:
        session.trust_env = False
        while monotonic() < deadline:
            try:
                with session.get(url + '/api/auth/public-key',
                        timeout=(1, 1), allow_redirects=False) as response:
                    if response.status_code == 200:
                        payload = response.json()
                        data = payload.get('data') if type(payload) is dict else None
                        if (type(payload) is dict and payload.get('status') == 1
                                and type(data) is dict
                                and data.get('algorithm') == 'ML-KEM-1024+HKDF-SHA384+AES-256-GCM'
                                and data.get('envelope_version') == 'pqc1'
                                and type(data.get('key_id')) is str
                                and re.fullmatch(r'kem_[0-9]+_[a-f0-9]{12}', data['key_id'])
                                and type(data.get('public_key')) is str
                                and len(base64.b64decode(data['public_key'], validate=True)) == 1568):
                            return
            except (requests.RequestException, ValueError, binascii.Error):
                pass
            sleep(1)
    raise RuntimeError('独立 Panel 认证入口未在限定时间就绪')



def verify_image_source(image: str, repository: Path) -> None:
    """启动前核对实际产品源码，拒绝旧 Worker 镜像。"""
    roots = ('Tenon', 'src/apps', 'src/gen', 'src/middleware', 'src/util', 'src/plugin_sdk',
        *(f'src/plugins/training/{name}/{part}' for name in ('training-core', 'training-scheduler',
            'training-runner-docker', 'training-runner-venv', 'training-cvat') for part in ('backend', 'node')))
    manifests = tuple(f'src/plugins/training/{name}/{filename}' for name in ('training-core', 'training-scheduler',
        'training-runner-docker', 'training-runner-venv', 'training-cvat') for filename in ('plugin.yaml', 'requirements.txt'))
    expected = {str(path.relative_to(repository)): hashlib.sha256(path.read_bytes()).hexdigest()
        for name in roots for path in (repository / name).rglob('*.py')}
    expected.update({name: hashlib.sha256((repository / name).read_bytes()).hexdigest()
        for name in manifests if (repository / name).is_file()})
    script = ('import hashlib,json,pathlib; root=pathlib.Path("/app"); names=' + repr(roots) + '; '
        'files=' + repr(manifests) + '; '
        'result={str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() '
        'for name in names for p in (root/name).rglob("*.py")}; '
        'result.update({name:hashlib.sha256((root/name).read_bytes()).hexdigest() '
        'for name in files if (root/name).is_file()}); print(json.dumps(result))')
    actual = json.loads(docker('run', '--rm', '--network=none', '--read-only', '--cap-drop=ALL',
        '--security-opt=no-new-privileges', '--entrypoint=python', image, '-c', script))
    if not expected or actual != expected:
        raise RuntimeError('Worker 镜像源码与当前仓库不一致，请重新构建')


def panel_proxy_cidrs(existing: str) -> str:
    """仅信任本机 Docker 网桥网关，仍要求独立代理密钥和客户端证书。"""
    gateway = docker('network', 'inspect', 'bridge', '--format', '{{(index .IPAM.Config 0).Gateway}}')
    address = ipaddress.ip_address(gateway)
    if not address.is_private or address.is_unspecified or address.is_multicast:
        raise RuntimeError('Docker 网桥网关必须为明确的私网地址')
    return existing + ',' + str(address) + '/' + str(address.max_prefixlen)


def container_environment(
    path: Path,
    state: dict,
    gateway_internal_address: str | None = None,
) -> dict[str, str]:
    """构造 Worker/Scheduler/Panel 容器的环境变量（绑定容器侧可达地址）。

    Args:
        path: state.json 路径。
        state: 验收栈状态字典。
        gateway_internal_address: Gateway 内部地址，缺省用容器宿主端口。

    Returns:
        容器内可用的环境变量字典。
    """
    network = network_for(path)
    source = environment_for(path, state)
    names = ('TRAINING_E2E_DISPOSABLE', 'DJANGO_SETTINGS_MODULE', 'DEBUG', 'SKIP_READY_DB_ACCESS',
        'TENON_FORCE_SQLITE', 'DJANGO_SECRET_KEY', 'JWT_SECRET_KEY', 'DATABASE_URL', 'REDIS_URL',
        'S3_ENDPOINT', 'S3_PUBLIC_ENDPOINT', 'S3_ACCESS_KEY', 'S3_SECRET_KEY', 'S3_BUCKET',
        'S3_SECURE', 'S3_PUBLIC_SECURE', 'TRAINING_E2E_NETWORK_CONFIG',
        'TRAINING_E2E_TDENGINE_PASSWORD', 'TDENGINE_URL', 'TDENGINE_DB', 'TDENGINE_USER', 'TDENGINE_PASSWORD',
        'TDENGINE_KEEP_DAYS', 'TENON_WORKER_MODE', 'PLUGIN_BUNDLE_SIGNING_KEY_ID',
        'NODE_MTLS_MODE', 'NODE_MTLS_TRUSTED_PROXY_CIDRS', 'NODE_MTLS_PROXY_SECRET')
    environment = {name: source[name] for name in names}
    for name in ('DATABASE_URL', 'REDIS_URL', 'TDENGINE_URL'):
        value = urlsplit(environment[name])
        authority = value.netloc.rsplit('@', 1)
        host = authority[-1]
        if value.hostname == network.bind_host:
            authority[-1] = network.container_host + ':' + str(value.port)
        environment[name] = urlunsplit((value.scheme, '@'.join(authority), value.path, value.query, value.fragment))
    environment['S3_ENDPOINT'] = f'{network.container_host}:{network.storage_port}'
    for suffix in ('ENDPOINT', 'PUBLIC_ENDPOINT', 'ACCESS_KEY', 'SECRET_KEY', 'BUCKET', 'SECURE', 'PUBLIC_SECURE'):
        environment['RUSTFS_' + suffix] = environment['S3_' + suffix]
    environment.update({'TRAINING_E2E_CONTAINER': '1', 'TRAINING_E2E_STATE_DIRECTORY': '/run/acceptance',
        'TRAINING_E2E_NETWORK_CONFIG': '/run/acceptance/network.json',
        'PLUGIN_BUNDLE_SIGNING_PRIVATE_KEY_FILE': '/run/acceptance/publisher.key',
        # 覆盖后的 certifi 证书库同时包含系统根证书与本轮验收 CA，公共 HTTPS
        # 和私有验收入口都可用；只指向验收 CA 会破坏 HF/ModelScope 等出口。
        'REQUESTS_CA_BUNDLE': '/usr/local/lib/python3.11/site-packages/certifi/cacert.pem',
        'TENON_GATEWAY_INTERNAL_SECRET': state['proxy_secret'],
        'TENON_GATEWAY_INTERNAL_ADDR': gateway_internal_address or f'{network.container_host}:19441'})
    # 宿主机代理栈（Surge/Clash）会把公网域名解析到 Fake-IP 保留段；只豁免
    # 显式登记的网段，回环/私网/元数据地址仍由出站校验拒绝。
    exempt_ips = os.environ.get('TENON_OUTBOUND_EXEMPT_IPS', '').strip()
    if exempt_ips:
        environment['TENON_OUTBOUND_EXEMPT_IPS'] = exempt_ips
    return environment


def main() -> None:
    """命令行入口：管理停机恢复测试的 Panel/Worker/Scheduler 容器。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'status', 'stop'))
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--image', default='tenon-worker:training-audit-20261029')
    parser.add_argument('--role', choices=('worker', 'scheduler', 'panel'), default='worker')
    parser.add_argument('--gateway-internal-address')
    parser.add_argument('--network')
    arguments = parser.parse_args()
    path = arguments.state.absolute()
    state = read_state(path)
    owner = state['owner']
    name = owner + '-' + arguments.role
    existing = docker('ps', '-aq', '--filter', 'name=^/' + name + '$')
    if existing:
        actual_owner = docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', existing)
        if actual_owner != owner:
            raise RuntimeError('同名 Worker 不属于本轮验收')
    if arguments.action == 'status':
        print(docker('ps', '-a', '--filter', 'name=^/' + name + '$', '--format', '{{.Names}} {{.Status}}'))
        return
    if arguments.action == 'stop':
        if existing:
            docker('rm', '--force', existing)
        return
    if existing:
        raise RuntimeError('本轮 Worker 已存在，禁止覆盖')
    image = docker('image', 'inspect', '--format', '{{.Id}}', arguments.image)
    if re.fullmatch(r'sha256:[0-9a-f]{64}', image) is None:
        raise RuntimeError('Worker 镜像摘要非法')
    verify_image_source(image, next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file()))
    gateway_internal_address = arguments.gateway_internal_address
    if gateway_internal_address is not None:
        host, separator, port_text = gateway_internal_address.rpartition(':')
        if (not separator or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', host) is None
                or not port_text.isdigit() or not 1 <= int(port_text) <= 65535):
            raise ValueError('Gateway 内部地址必须为 host:port')
    network_arguments = []
    if arguments.network:
        if arguments.role != 'panel':
            raise ValueError('验收内部网络仅用于 Panel 接入 Gateway')
        network_owner = docker(
            'network', 'inspect', '--format', '{{index .Labels "' + OWNER_LABEL + '"}}',
            arguments.network,
        )
        if network_owner != owner:
            raise RuntimeError('Panel 内部网络不属于本轮验收')
        network_arguments = ['--network', arguments.network]
    environment = container_environment(path, state, gateway_internal_address)
    if arguments.role == 'panel':
        environment['NODE_MTLS_TRUSTED_PROXY_CIDRS'] = panel_proxy_cidrs(environment['NODE_MTLS_TRUSTED_PROXY_CIDRS'])
    media = path.parent / (arguments.role + '-media')
    media.mkdir(mode=0o700, exist_ok=True)
    mounts = []
    for source, target in ((path.parent / 'tls/ca.pem', '/run/acceptance/ca.pem'),
        (path.parent / 'tls/publisher.key', '/run/acceptance/publisher.key')):
        if source.is_symlink() or not source.is_file() or source.stat().st_mode & 0o077:
            raise RuntimeError('Worker 凭据必须为本轮私有文件')
        mounts.extend(['--mount', f'type=bind,src={source},dst={target},readonly'])
    certificate_path = docker('run', '--rm', '--network=none', '--read-only', '--cap-drop=ALL',
        '--entrypoint=python', image, '-c', 'import certifi; print(certifi.where())')
    if re.fullmatch(r'/usr/local/lib/python3\.11/site-packages/certifi/cacert\.pem', certificate_path) is None:
        raise RuntimeError('Worker CA 路径不符合固定镜像布局')
    ca_bundle = path.parent / 'worker-ca-bundle.pem'
    combined = Path(certifi.where()).read_bytes() + b'\n' + (path.parent / 'tls/ca.pem').read_bytes()
    if ca_bundle.exists():
        if ca_bundle.is_symlink() or ca_bundle.stat().st_mode & 0o077 or ca_bundle.read_bytes() != combined:
            raise RuntimeError('Worker CA 与本轮验收不一致')
    else:
        private_write(ca_bundle, combined)
    mounts.extend(['--mount', f'type=bind,src={ca_bundle},dst={certificate_path},readonly'])
    env_arguments = [item for key in environment for item in ('--env', key)]
    network = network_for(path)
    mounts.extend(['--mount', f'type=bind,src={network_path(path)},dst=/run/acceptance/network.json,readonly'])
    runtime_arguments = ['--publish', f'{network.bind_host}:{network.panel_port}:8000', '--entrypoint', 'python'] if arguments.role == 'panel' else []
    command = ['-m', 'daphne', '-b', '0.0.0.0', '-p', '8000', 'Tenon.asgi:application'] if arguments.role == 'panel' else ['run_' + arguments.role]
    client_environment = {key: os.environ[key] for key in ('PATH', 'HOME', 'DOCKER_CONFIG') if key in os.environ}
    client_environment.update(environment)
    docker('run', '--detach', '--pull=never', '--restart=always', '--name', name, '--label', f'{OWNER_LABEL}={owner}',
        '--memory=1536m', '--cpus=2', '--pids-limit=512', '--security-opt=no-new-privileges',
        '--cap-drop=ALL', *network_arguments,
        '--mount', f'type=bind,src={media},dst=/run/acceptance/media',
        *mounts, *env_arguments, *runtime_arguments, image, *command, environment=client_environment)
    receipt = path.parent / (arguments.role + '.json')
    temporary = receipt.with_suffix('.new')
    private_write(temporary, json.dumps({'owner': owner, 'image': image, 'container': name}))
    temporary.replace(receipt)
    if arguments.role == 'panel':
        wait_for_panel(network_for(path).panel_url)
    print(f'独占 {arguments.role} 容器已启动')


if __name__ == '__main__':
    main()
