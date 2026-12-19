"""为本机 Docker 建立独立身份的无 GPU 验收节点。"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

if __package__:
    from .disposable_stack import OWNER_LABEL, docker, ensure_client_ca, private_write, read_state, network_for, network_path
    from .live_http import Account, ApiClient, record
else:
    from disposable_stack import OWNER_LABEL, docker, ensure_client_ca, private_write, read_state, network_for, network_path
    from live_http import Account, ApiClient, record


def prepare_profile(path: Path) -> Path:
    state = read_state(path)
    root = path.parent / 'local-cpu'
    if not root.exists():
        with tempfile.TemporaryDirectory(prefix='local-cpu-', dir=path.parent) as temporary:
            staging = Path(temporary)
            tls = staging / 'tls'
            tls.mkdir(mode=0o700)
            now = datetime.now(timezone.utc)
            issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, state['owner'] + ' local CPU CA')])
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            ca = (x509.CertificateBuilder().subject_name(issuer).issuer_name(issuer).public_key(ca_key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
                .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
                .sign(ca_key, hashes.SHA256()))
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            leaf = (x509.CertificateBuilder().subject_name(x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, 'Training local CPU node')]))
                .issuer_name(issuer).public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
                .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), True)
                .sign(ca_key, hashes.SHA256()))
            private_write(staging / 'client-ca.pem', ca.public_bytes(serialization.Encoding.PEM))
            private_write(tls / 'node.pem', leaf.public_bytes(serialization.Encoding.PEM))
            private_write(tls / 'node.key', key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            for name in ('ca.pem', 'publisher.pub'):
                private_write(tls / name, (path.parent / 'tls' / name).read_bytes())
            private_write(staging / 'state.json', json.dumps({**state, 'node_fingerprint': leaf.fingerprint(hashes.SHA256()).hex()}))
            private_write(staging / 'telemetry.json', (path.parent / 'telemetry.json').read_bytes())
            private_write(staging / 'network.json', network_path(path).read_bytes())
            staging.replace(root)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError('本机节点配置目录必须为私有目录')
    read_state(root / 'state.json')
    ensure_client_ca(path.parent, (root / 'client-ca.pem').read_bytes())
    return root / 'state.json'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--image', required=True)
    parser.add_argument('--source', type=Path, default=next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file()) / 'node')
    args = parser.parse_args()
    if os.getenv('TRAINING_E2E_DISPOSABLE') != '1':
        raise RuntimeError('本机节点只允许独立验收环境')
    path = args.state.absolute()
    state = read_state(path)
    profile = prepare_profile(path)
    ingress = state['owner'] + '-nginx'
    assert docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', ingress) == state['owner']
    docker('exec', ingress, 'nginx', '-t')
    docker('exec', ingress, 'nginx', '-s', 'reload')
    receipt = profile.parent / 'node.json'
    if not receipt.exists():
        client = ApiClient(network_for(path).panel_url)
        try:
            client.login(Account.parse(json.loads((path.parent / 'accounts.json').read_text())['admin']))
            leaf_state = read_state(profile)
            node = record(client.request('POST', '/api/nodes/', body={'node_name': '本机 CPU 验收节点',
                'node_description': '独立跨主机故障验收', 'node_tags': [state['owner']],
                'node_tls_client_cert_sha256': leaf_state['node_fingerprint']}).success())
            private_write(receipt, json.dumps({'uuid': node['node_uuid'], 'name': node['node_name'], 'token': node['token']}))
        finally:
            client.close()
    subprocess.run([sys.executable, str(Path(__file__).with_name('disposable_node.py')), 'start',
        '--state', str(profile), '--local', '--source', str(args.source), '--image', args.image], check=True)


if __name__ == '__main__':
    main()
