"""隔离验收进程共享的网络配置。"""
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re


EXAMPLE_CONFIG = Path(__file__).with_name('acceptance-network.example.json')


@dataclass(frozen=True)
class AcceptanceNetwork:
    bind_host: str
    container_host: str
    panel_port: int
    database_port: int
    redis_port: int
    storage_port: int
    telemetry_port: int
    node_tls_port: int
    storage_tls_port: int
    cvat_tls_port: int
    cvat_port: int
    trusted_proxy_cidrs: tuple[str, ...]

    @property
    def panel_url(self) -> str:
        return f'http://{self.bind_host}:{self.panel_port}'

    @property
    def redis_url(self) -> str:
        return f'redis://{self.bind_host}:{self.redis_port}/0'

    @property
    def storage_endpoint(self) -> str:
        return f'{self.bind_host}:{self.storage_port}'

    @property
    def telemetry_url(self) -> str:
        return f'http://{self.bind_host}:{self.telemetry_port}'


def load_network(path: Path) -> AcceptanceNetwork:
    if path.is_symlink() or not path.is_file():
        raise ValueError('验收网络配置必须为普通文件')
    value = json.loads(path.read_text())
    required = {'bind_host', 'container_host', 'panel_port', 'database_port', 'redis_port', 'storage_port',
        'telemetry_port', 'node_tls_port', 'storage_tls_port', 'cvat_tls_port', 'cvat_port', 'trusted_proxy_cidrs'}
    if type(value) is not dict or set(value) != required:
        raise ValueError('验收网络配置字段不完整或包含未知字段')
    if type(value['bind_host']) is not str or not ipaddress.IPv4Address(value['bind_host']).is_loopback:
        raise ValueError('验收基础服务必须绑定 IPv4 回环地址')
    if type(value['container_host']) is not str or re.fullmatch(r'[A-Za-z0-9.-]{1,253}', value['container_host']) is None:
        raise ValueError('容器宿主名称非法')
    ports = [value[key] for key in required if key.endswith('_port')]
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in ports) or len(ports) != len(set(ports)):
        raise ValueError('验收端口必须为互不重复的非特权端口')
    cidrs = value['trusted_proxy_cidrs']
    if type(cidrs) is not list or not cidrs or any(type(cidr) is not str for cidr in cidrs):
        raise ValueError('可信代理网段必须为列表')
    for cidr in cidrs:
        network = ipaddress.ip_network(cidr, strict=True)
        if not network.is_private or network.is_multicast or network.is_unspecified:
            raise ValueError('可信代理必须为明确的私网网段')
    return AcceptanceNetwork(value['bind_host'], value['container_host'], value['panel_port'], value['database_port'],
        value['redis_port'], value['storage_port'], value['telemetry_port'], value['node_tls_port'],
        value['storage_tls_port'], value['cvat_tls_port'], value['cvat_port'], tuple(cidrs))


def network_path(state_path: Path) -> Path:
    configured = os.getenv('TRAINING_E2E_NETWORK_CONFIG')
    return Path(configured).expanduser().absolute() if configured else state_path.parent / 'network.json'


def network_for(state_path: Path) -> AcceptanceNetwork:
    return load_network(network_path(state_path))


def default_network() -> AcceptanceNetwork:
    return load_network(Path(os.getenv('TRAINING_E2E_NETWORK_CONFIG', str(EXAMPLE_CONFIG))))
