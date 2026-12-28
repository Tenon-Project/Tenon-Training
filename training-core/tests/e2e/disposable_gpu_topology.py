"""为独立验收栈建立两个单卡节点和一个双卡节点。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from disposable_node import _docker_environment, _node_resources
from disposable_stack import OWNER_LABEL, docker, ensure_client_ca, private_write, read_state, refresh_ingress, network_for, network_path
from live_http import Account, ApiClient, record

PARTITIONS = (('single-a', '单卡节点 A', ('0',)), ('single-b', '单卡节点 B', ('1',)), ('dual', '双卡节点', ('2', '3')))


def _private_json(path: Path) -> dict:
    """读取必须为私有文件（非符号链接、无组/他人权限）的 JSON 状态。"""
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('拓扑状态必须为私有文件')
    value = json.loads(path.read_text())
    if type(value) is not dict:
        raise ValueError('拓扑状态格式非法')
    return value


def prepare_profiles(state_path: Path) -> list[dict]:
    """为三个 GPU 分区生成 TLS 证书、节点状态并在 Panel 注册节点。

    Args:
        state_path: 验收栈状态文件路径。

    Returns:
        每个分区的 slot/name/devices/node_uuid/state_path 字典列表。

    Raises:
        ValueError: 拓扑目录非私有或节点身份与拓扑不一致时。
        RuntimeError: TLS 入口归属不一致时。
    """
    state = read_state(state_path)
    root = state_path.parent / 'gpu-topology'
    if not root.exists():
        with tempfile.TemporaryDirectory(prefix='gpu-topology-', dir=state_path.parent) as temporary:
            staging = Path(temporary)
            now = datetime.now(timezone.utc)
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, state['owner'] + ' GPU topology CA')])
            ca = (x509.CertificateBuilder().subject_name(issuer).issuer_name(issuer).public_key(ca_key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
                .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
                .sign(ca_key, hashes.SHA256()))
            ca_bytes = ca.public_bytes(serialization.Encoding.PEM)
            private_write(staging / 'client-ca.pem', ca_bytes)
            trust = (state_path.parent / 'tls/ca.pem').read_bytes() + b'\n' + ca_bytes
            for slot, name, devices in PARTITIONS:
                directory = staging / slot
                tls = directory / 'tls'
                tls.mkdir(mode=0o700, parents=True)
                directory.chmod(0o700)
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
                    .issuer_name(issuer).public_key(key.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3))
                    .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                    .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), True)
                    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), False)
                    .sign(ca_key, hashes.SHA256()))
                private_write(tls / 'node.pem', cert.public_bytes(serialization.Encoding.PEM))
                private_write(tls / 'node.key', key.private_bytes(serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
                private_write(tls / 'ca.pem', trust)
                private_write(tls / 'publisher.pub', (state_path.parent / 'tls/publisher.pub').read_bytes())
                private_write(directory / 'state.json', json.dumps({**state, 'node_fingerprint': cert.fingerprint(hashes.SHA256()).hex()}))
                private_write(directory / 'telemetry.json', (state_path.parent / 'telemetry.json').read_bytes())
                private_write(directory / 'network.json', network_path(state_path).read_bytes())
            staging.replace(root)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('拓扑目录必须为私有目录')
    ca_bytes = (root / 'client-ca.pem').read_bytes()
    ensure_client_ca(state_path.parent, ca_bytes)
    ingress = state['owner'] + '-nginx'
    if docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', ingress) != state['owner']:
        raise RuntimeError('TLS 入口归属不一致')
    refresh_ingress(state_path, state)
    client = ApiClient(network_for(state_path).panel_url)
    result = []
    try:
        client.login(Account.parse(_private_json(state_path.parent / 'http-accounts.json')['apiadmin']))
        for slot, name, devices in PARTITIONS:
            directory = root / slot
            leaf = read_state(directory / 'state.json')
            receipt = directory / 'node.json'
            if not receipt.exists():
                node = record(client.request('POST', '/api/nodes/', body={'node_name': name,
                    'node_description': '独立 GPU 调度验收', 'node_tags': [state['owner']],
                    'node_tls_client_cert_sha256': leaf['node_fingerprint']}).success())
                private_write(receipt, json.dumps({'uuid': node['node_uuid'], 'name': node['node_name'], 'token': node['token']}))
            node = _private_json(receipt)
            if node['name'] != name:
                raise ValueError('节点身份与拓扑不一致')
            result.append({'slot': slot, 'name': name, 'devices': list(devices), 'node_uuid': node['uuid'],
                'state_path': str(directory / 'state.json')})
    finally:
        client.close()
    return result


def main():
    """命令行入口：按 1/1/2 GPU 分区启动三个 mTLS 验收节点并写回执。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--host', required=True)
    parser.add_argument('--source', type=Path, required=True)
    arguments = parser.parse_args()
    state_path = arguments.state.absolute()
    state = read_state(state_path)
    original = _private_json(state_path.parent / 'remote-node.json')
    if original['host'] != arguments.host:
        raise ValueError('测试机与原节点回执不一致')
    slots = prepare_profiles(state_path)
    environment = _docker_environment(arguments.host)
    for item in slots:
        name, _ = _node_resources(state['owner'], item['slot'])
        existing = docker('ps', '-aq', '--filter', 'name=^/' + name + '$', environment=environment)
        if existing:
            if docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', name,
                environment=environment) != state['owner']:
                raise ValueError('分区节点容器归属非法')
            requests = json.loads(docker('inspect', '--format', '{{json .HostConfig.DeviceRequests}}', name, environment=environment))
            if [device for request in requests for device in request.get('DeviceIDs', [])] != item['devices']:
                raise ValueError('既有节点的 GPU 分区不一致')
            continue
        subprocess.run([sys.executable, str(Path(__file__).with_name('disposable_node.py')), 'start',
            '--state', item['state_path'], '--host', arguments.host, '--slot', item['slot'],
            '--gpus', 'device=' + ','.join(item['devices']), '--source', str(arguments.source),
            '--image', original['image']], check=True)
    receipt = state_path.parent / 'gpu-topology.json'
    payload = {'owner': state['owner'], 'host': arguments.host, 'nodes': slots}
    if receipt.exists():
        if _private_json(receipt) != payload:
            raise ValueError('既有拓扑回执不一致')
    else:
        private_write(receipt, json.dumps(payload))
    print('三个 mTLS 验收节点已按 1、1、2 张 GPU 启动')


if __name__ == '__main__':
    main()
