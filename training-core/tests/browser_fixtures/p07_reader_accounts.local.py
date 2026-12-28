"""P07 只读验收账号脚本：创建受限只读角色账号并验证环境预设权限矩阵。

用法：``python p07_reader_accounts.local.py setup|check``。
setup 创建只读角色与账号（已存在则仅校验）；check 以 admin/reader/noperm
三身份请求 14 组环境预设接口，断言读取放行、写入与跨项目被拒且版本不变。
"""
from __future__ import annotations
import json
import os
import secrets
import sys
from pathlib import Path
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Tenon.settings')
os.environ.setdefault('DEBUG', 'True')
os.environ.setdefault('SKIP_READY_DB_ACCESS', '1')
STATE = Path(__file__).with_name('p07_reader_accounts.json.local')
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
PRESET = '5a99ef63-d06e-55ef-9e3e-76730805ccf6'
VERSION = 'ebe89841-ae3a-5d95-a95e-98b1baca5941'

def setup():
    """创建 P07 只读角色与账号；状态文件已存在时仅校验账号仍存在。"""
    import django
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password
    if STATE.exists():
        state = json.loads(STATE.read_text())
        assert User.objects.filter(id=state['id'], userName=state['username']).exists()
        print('existing P07 reader verified')
        return
    with transaction.atomic():
        assert not User.objects.filter(userName='uiux_p07_reader_1013').exists()
        role = PermissionGroup.objects.create(key='uiux-p07-reader-1013', name='UI验收 P07 只读 1013')
        for code in ['plugin.training-core.project.read', 'plugin.training-core.env.read']:
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.create(group=role, node=permission.code)
        password = secrets.token_urlsafe(24) + 'Aa1!'
        hashed, salt = encrypt_password(password)
        user = User.objects.create(userName='uiux_p07_reader_1013', realName='UI验收 P07 只读 1013', password=hashed, passwordSalt=salt, isNewUser=False)
        UserGroupMembership.objects.create(user=user, group=role)
    STATE.write_text(json.dumps({'id': user.id, 'username': user.userName, 'password': password, 'role_id': role.id}))
    STATE.chmod(0o600)
    print(json.dumps({'reader_id': user.id, 'role_id': role.id}))

def check():
    """以三身份请求环境预设接口，断言只读矩阵与版本数据不变。"""
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    state = json.loads(STATE.read_text())
    existing = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())
    def request(path, token='', body=None):
        """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
        req = Request('http://127.0.0.1:8001' + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, data=json.dumps(body).encode() if body is not None else None, method='POST' if body is not None else 'GET')
        try:
            with urlopen(req, timeout=20) as response: return response.status, json.load(response)
        except HTTPError as exc: return exc.code, json.load(exc)
    tokens = {}
    for name, account in {'admin': existing['accounts']['admin'], 'reader': state, 'noperm': existing['accounts']['noperm']}.items():
        status, response = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'P07 API验收'})
        assert status == 200 and response['status'] == 1
        tokens[name] = response['data']['access']
    members = f'/api/plugins/training-core/projects/{PROJECT}/members'
    _, response = request(members, tokens['admin'])
    if not any(row['user_id'] == state['id'] for row in response['data']['list']):
        status, response = request(members + '/add', tokens['admin'], {'user_id': state['id'], 'role': 'viewer'})
        assert status in (200, 201) and response['status'] == 1
    base = '/api/plugins/training-core'
    catalog = f'{base}/projects/{PROJECT}/env-presets'
    versions = f'{catalog}/{PRESET}/versions'
    version = f'{base}/env-presets/{PRESET}/versions/{VERSION}'
    _, before = request(version, tokens['admin'])
    cases = [
        ('reader-list', 'reader', catalog, None, 200),
        ('reader-versions', 'reader', versions, None, 200),
        ('reader-version', 'reader', version, None, 200),
        ('reader-repeat', 'reader', version, None, 200),
        ('reader-create', 'reader', catalog + '/create', {}, 403),
        ('reader-new-version', 'reader', f'{base}/env-presets/{PRESET}/versions/create', {}, 403),
        ('reader-build', 'reader', version + '/wheelhouse/build', {}, 403),
        ('reader-delete', 'reader', f'{base}/env-presets/{PRESET}/delete', {}, 403),
        ('noperm-list', 'noperm', catalog, None, 403),
        ('noperm-version', 'noperm', version, None, 403),
        ('reader-cross-project', 'reader', f'{base}/projects/66c00f28-53c0-4988-80e7-5b362f73feb7/env-presets', None, 403),
        ('mismatched-preset-project', 'admin', f'{base}/projects/66c00f28-53c0-4988-80e7-5b362f73feb7/env-presets/{PRESET}/versions', None, 400),
        ('invalid-enum', 'admin', catalog + '?status=wrong', None, 400),
        ('unknown-field', 'admin', catalog + '?unexpected=true', None, 400),
    ]
    results = []
    for name, role, path, body, expected in cases:
        status, response = request(path, tokens[role], body)
        assert status == expected, (name, status, response.get('code'))
        assert response['status'] == (1 if status == 200 else 0), (name, response.get('status'))
        results.append({'case': name, 'http': status, 'code': response.get('code')})
    _, after = request(version, tokens['admin'])
    assert before['data'] == after['data']
    print(json.dumps({'cases': results, 'version_unchanged': True}))

if __name__ == '__main__': check() if sys.argv[-1] == 'check' else setup()
