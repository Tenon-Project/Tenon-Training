"""P14 模型动作权限验收账号脚本：创建三身份账号并验证模型列表权限矩阵。

用法：``python p14_actions_accounts.local.py setup|check``。
setup 原子创建 admin/reader/noperm 账号与只读角色（已存在则仅校验）；
check 登录三身份、把 reader 加入项目后请求 10 组模型接口，断言读取放行、
写入/跨项目/无权限被拒且模型列表无残留变化。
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
STATE = Path(__file__).with_name('p14_actions_accounts.json.local')
PROJECT = '66c00f28-53c0-4988-80e7-5b362f73feb7'


def setup():
    """创建 P14 三身份账号与只读角色；状态已存在时仅校验账号仍存在。"""
    import django
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password
    if STATE.exists():
        state = json.loads(STATE.read_text())
        assert all(User.objects.filter(id=item['id'], userName=item['username']).exists() for item in state['accounts'].values())
        print('existing fixture identities verified')
        return
    accounts = {}
    with transaction.atomic():
        reader_role = PermissionGroup.objects.create(key='uiux-p14-actions-1012', name='UI验收 P14 只读 1012')
        for code in ['plugin.training-core.model.read', 'plugin.training-core.project.read']:
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.create(group=reader_role, node=permission.code)
        for kind in ['admin', 'reader', 'noperm']:
            username = f'uiux_p14_{kind}_1012'
            assert not User.objects.filter(userName=username).exists()
            password = secrets.token_urlsafe(24) + 'Aa1!'
            hashed, salt = encrypt_password(password)
            user = User.objects.create(userName=username, realName=f'UI验收 P14 {kind} 1012', password=hashed, passwordSalt=salt, isNewUser=False)
            if kind != 'noperm':
                UserGroupMembership.objects.create(user=user, group=PermissionGroup.objects.get(key='super_admin') if kind == 'admin' else reader_role)
            accounts[kind] = {'id': user.id, 'username': username, 'password': password}
    STATE.write_text(json.dumps({'accounts': accounts, 'reader_role': reader_role.id, 'project': PROJECT}, ensure_ascii=False))
    STATE.chmod(0o600)
    print(json.dumps({'created_user_ids': {key: value['id'] for key, value in accounts.items()}, 'reader_role': reader_role.id}))


def check():
    """登录三身份并请求模型接口，断言权限矩阵与列表最终状态。"""
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    state = json.loads(STATE.read_text())
    def request(path, token='', body=None):
        """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
        req = Request('http://127.0.0.1:8000' + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
                      data=json.dumps(body).encode() if body is not None else None, method='POST' if body is not None else 'GET')
        try:
            with urlopen(req, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)
    tokens = {}
    for kind, account in state['accounts'].items():
        status, response = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'P14 API验收'})
        assert status == 200 and response['status'] == 1, (kind, status)
        tokens[kind] = response['data']['access']
    member_id = state['accounts']['reader']['id']
    members_path = f'/api/plugins/training-core/projects/{PROJECT}/members'
    _, members = request(members_path, tokens['admin'])
    if not any(row['user_id'] == member_id for row in members['data']['list']):
        status, response = request(members_path + '/add', tokens['admin'], {'user_id': member_id, 'role': 'viewer'})
        assert status in (200, 201) and response['status'] == 1, (status, response.get('code'))
    list_path = f'/api/plugins/training-core/projects/{PROJECT}/models'
    status, response = request(list_path, tokens['admin'])
    assert status == 200
    model = next(item for item in response['data'] if item['name'] == 'uiux-p14-road-inspection-actions-1012')
    state['model_id'] = model['id']
    STATE.write_text(json.dumps(state, ensure_ascii=False)); STATE.chmod(0o600)
    cases = [
        ('reader-list', 'reader', list_path, None, 200),
        ('reader-detail', 'reader', '/api/plugins/training-core/models/' + model['id'], None, 200),
        ('reader-delete', 'reader', '/api/plugins/training-core/models/' + model['id'] + '/delete', {'expected_updated_at': model['updated_at']}, 403),
        ('reader-create', 'reader', list_path + '/create', {}, 403),
        ('reader-cross-project', 'reader', '/api/plugins/training-core/projects/bc9254f3-f73e-4890-9676-833aaf23539c/models', None, 403),
        ('noperm-list', 'noperm', list_path, None, 403),
        ('missing-model', 'admin', '/api/plugins/training-core/models/00000000-0000-4000-8000-000000000001', None, 404),
        ('missing-name', 'admin', list_path + '/create', {}, 400),
        ('unknown-field', 'admin', list_path + '/create', {'name': 'invalid', 'unexpected': True}, 400),
        ('invalid-visibility', 'admin', list_path + '/create', {'name': 'invalid', 'visibility': 'wrong'}, 400),
    ]
    for label, role, path, body, expected in cases:
        status, response = request(path, tokens[role], body)
        assert status == expected, (label, status)
        assert response['status'] == (1 if status == 200 else 0)
        print(json.dumps({'case': label, 'status': status, 'code': response.get('code')}))
    _, final = request(list_path, tokens['admin'])
    assert [row['id'] for row in final['data']] == [model['id']]


if __name__ == '__main__':
    check() if sys.argv[-1] == 'check' else setup()
