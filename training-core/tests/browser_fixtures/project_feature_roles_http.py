"""在独立本地验收环境准备只读身份，并直接验证项目功能权限。"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


BASE = 'http://127.0.0.1:8000'
PROJECT = '3479c761-411f-41dc-8987-6ad6fec44079'
FOREIGN_PROJECT = '99b663df-c977-4f4f-b828-744dbfd2824c'
ROLE_NAME = '道路模型评审-1026'
PERMISSIONS = ('plugin.training-core.project.read', 'plugin.training-core.model.read')


def record(value: object) -> dict[str, object]:
    """只接收JSON对象，拒绝不符合公开契约的回执。"""
    if not isinstance(value, dict):
        raise ValueError('Response object unavailable')
    return value


def request(path: str, token: str = '', *, method: str = 'GET', body: object = None) -> tuple[int, dict[str, object]]:
    """仅调用固定本地API，不记录Token、口令或错误正文。"""
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    operation = Request(BASE + path, headers=headers, method=method,
        data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(operation, timeout=45) as response:
            return response.status, record(json.load(response))
    except HTTPError as error:
        return error.code, record(json.load(error))


def data(path: str, token: str = '', *, method: str = 'GET', body: object = None) -> object:
    """要求实际API成功后才继续后续设置步骤。"""
    status, envelope = request(path, token, method=method, body=body)
    if status not in {200, 201} or envelope.get('status') != 1:
        raise ValueError(f'{method} {path}: HTTP {status}; {envelope.get("code", "")}')
    return envelope.get('data')


def login(account: dict[str, object]) -> str:
    """使用已创建的专用身份登录，不修改设备安全限制。"""
    key_data = record(data('/api/auth/public-key'))
    public_key_pem = key_data.get('public_key')
    if not isinstance(public_key_pem, str):
        raise ValueError('Login public key unavailable')
    public_key = serialization.load_pem_public_key(public_key_pem.encode('ascii'))
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 2048:
        raise ValueError('Login RSA public key invalid')
    password = account.get('password')
    if not isinstance(password, str):
        raise ValueError('Fixture password unavailable')
    encrypted = public_key.encrypt(password.encode('utf-8'), padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None,
    ))
    result = record(data('/api/auth/login', method='POST', body={
        'username': account['username'], 'encrypted_password': base64.b64encode(encrypted).decode('ascii'),
        'device_name': 'Project feature API acceptance',
    }))
    token = result.get('access')
    if not isinstance(token, str) or not token:
        raise ValueError('Access token unavailable')
    profile = record(result.get('user'))
    if profile.get('userName') != account['username'] or (account.get('id') is not None and profile.get('id') != account['id']):
        raise ValueError('Authenticated identity differs from the fixture account')
    return token


def prepare(accounts: dict[str, object]) -> dict[str, object]:
    """仅配置本轮新账号与专有角色，不更改既有角色或设备数。"""
    administrator = record(accounts['apiadmin'])
    member = record(accounts['member'])
    if administrator.get('username') != 'codex_uiux_1025_api_admin' or member.get('username') != 'codex_uiux_1025_member':
        raise ValueError('Isolated fixture accounts required')
    token = login(administrator)
    listing = record(data('/api/permissions/roles?' + urlencode({'search': ROLE_NAME}), token))
    rows = listing.get('list')
    if not isinstance(rows, list):
        raise ValueError('Role list unavailable')
    matches = [record(row) for row in rows if record(row).get('name') == ROLE_NAME]
    if not matches:
        data('/api/permissions/roles', token, method='POST', body={
            'name': ROLE_NAME, 'disable': False, 'permissions': dict.fromkeys(PERMISSIONS, True),
        })
        listing = record(data('/api/permissions/roles?' + urlencode({'search': ROLE_NAME}), token))
        rows = listing.get('list')
        if not isinstance(rows, list):
            raise ValueError('Created role unavailable')
        matches = [record(row) for row in rows if record(row).get('name') == ROLE_NAME]
    if len(matches) != 1 or type(matches[0].get('id')) is not int:
        raise ValueError('Fixture role identity unavailable')
    role_id = matches[0]['id']
    role = record(data(f'/api/permissions/roles/{role_id}', token))
    permission_map = record(role.get('Permission'))
    granted = {code for code, enabled in permission_map.items() if enabled is True}
    if granted != set(PERMISSIONS) or role.get('creator') != administrator['username']:
        raise ValueError('Fixture role differs from its authorized scope')
    user_id = member.get('id')
    if type(user_id) is not int:
        raise ValueError('Fixture user identity unavailable')
    before = record(data(f'/api/users/{user_id}', token))
    if before.get('id') != user_id or before.get('userName') != member['username']:
        raise ValueError('Refusing to configure a different remote user')
    if before.get('roleId') not in {None, role_id}:
        raise ValueError('Refusing to replace an unrelated user role')
    profile = record(data('/api/users/me', login(member)))
    role_ids = profile.get('roleIds')
    if not isinstance(role_ids, list) or any(type(value) is not int or value != role_id for value in role_ids):
        raise ValueError('Refusing to replace unrelated role assignments')
    if type(before.get('maxLoginDevices')) is not int:
        raise ValueError('Current device limit unavailable')
    for expected_id in (PROJECT, FOREIGN_PROJECT):
        existing_project = record(data(f'/api/plugins/training-core/projects/{expected_id}', token))
        if existing_project.get('id') != expected_id:
            raise ValueError('Existing project identity differs')
    updated = record(data(f'/api/users/{user_id}', token, method='PUT', body={'data': {'roleId': role_id}}))
    if updated.get('roleId') != role_id or updated.get('maxLoginDevices') != before.get('maxLoginDevices'):
        raise ValueError('User role or device limit differs')
    data(f'/api/plugins/training-core/projects/{PROJECT}/members/add', token, method='POST',
        body={'user_id': user_id, 'role': 'viewer'})
    return {'project': PROJECT, 'role_id': role_id, 'member_id': user_id, 'permissions': sorted(granted)}


def verify(accounts: dict[str, object]) -> list[dict[str, object]]:
    """在真实HTTP边界验证只读、未授权、跨项目和拒绝写入。"""
    member = login(record(accounts['member']))
    noperm = login(record(accounts['noperm']))
    root = '/api/plugins/training-core/projects/'
    cases = [
        ('member-project', member, root + PROJECT, 'GET', None, 200),
        ('member-models', member, root + PROJECT + '/models', 'GET', None, 200),
        ('member-foreign-project', member, root + FOREIGN_PROJECT, 'GET', None, 403),
        ('member-foreign-models', member, root + FOREIGN_PROJECT + '/models', 'GET', None, 403),
        ('noperm-project', noperm, root + PROJECT, 'GET', None, 403),
        ('noperm-models', noperm, root + PROJECT + '/models', 'GET', None, 403),
        ('member-model-write', member, root + PROJECT + '/models/create', 'POST', {'name': '道路缺陷识别'}, 403),
    ]
    cases.extend((f'member-denied-{suffix}', member, root + PROJECT + '/' + suffix, 'GET', None, 403)
        for suffix in ('hpo-studies', 'pipelines', 'reports', 'runs/search', 'lineage/graph'))
    results: list[dict[str, object]] = []
    for name, token, path, method, body, expected in cases:
        status, envelope = request(path, token, method=method, body=body)
        if status != expected or envelope.get('status') != (1 if expected == 200 else 0):
            raise ValueError(f'{name}: HTTP {status}; {envelope.get("code", "")}')
        if name == 'member-models' and envelope.get('data') != []:
            raise ValueError('Expected an actual empty model catalog before seeding')
        if name == 'member-project' and record(envelope.get('data')).get('id') != PROJECT:
            raise ValueError('Visible project identity differs')
        if expected == 403 and envelope.get('code') != ('training.idor' if name.startswith('member-foreign') else 'PERMISSION_DENIED'):
            raise ValueError('Refusal code differs from the tested boundary')
        results.append({'case': name, 'http': status, 'status': envelope.get('status'), 'code': envelope.get('code')})
    if data(root + PROJECT + '/models', member) != []:
        raise ValueError('Denied write changed the model catalog')
    return results


def main() -> None:
    """以本地私有凭据文件运行，输出可归档的无凭据结果。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--accounts', type=Path, required=True)
    args = parser.parse_args()
    accounts = record(json.loads(args.accounts.read_text()))
    prepared = prepare(accounts)
    print(json.dumps({'prepared': prepared, 'requests': verify(accounts)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
