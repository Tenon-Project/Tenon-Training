"""P16 只读账号脚本：创建 pipeline.read 只读账号并验证流水线权限矩阵。

用法：``python p16_reader_accounts.local.py setup|check``。
setup 原子创建只读角色与账号（已存在则仅校验）；check 以 admin/reader/noperm
三身份请求 14 组流水线接口，断言读取放行、写入/跨项目被拒且流水线与
运行记录不变。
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
STATE = Path(__file__).with_name('p16_reader_accounts.json.local')
PROJECT = '66c00f28-53c0-4988-80e7-5b362f73feb7'
PIPELINE = '34f1063b-3e09-4d8c-a150-397a7b9ddd02'

def setup():
    """创建 P16 只读角色与账号；状态已存在时仅校验账号仍存在。"""
    import django
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password
    if STATE.exists():
        data = json.loads(STATE.read_text())
        assert User.objects.filter(id=data['id'], userName=data['username']).exists()
        print('existing P16 reader verified')
        return
    with transaction.atomic():
        assert not User.objects.filter(userName='uiux_p16_reader_1012').exists()
        role = PermissionGroup.objects.create(key='uiux-p16-reader-1012', name='UI验收 P16 只读 1012')
        for code in ['plugin.training-core.project.read', 'plugin.training-core.pipeline.read']:
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.create(group=role, node=permission.code)
        password = secrets.token_urlsafe(24) + 'Aa1!'
        hashed, salt = encrypt_password(password)
        user = User.objects.create(userName='uiux_p16_reader_1012', realName='UI验收 P16 只读 1012', password=hashed, passwordSalt=salt, isNewUser=False)
        UserGroupMembership.objects.create(user=user, group=role)
    STATE.write_text(json.dumps({'id': user.id, 'username': user.userName, 'password': password, 'role_id': role.id}))
    STATE.chmod(0o600)
    print(json.dumps({'reader_id': user.id, 'role_id': role.id}))

def check():
    """登录三身份并请求流水线接口，断言权限矩阵与数据不变。"""
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    state = json.loads(STATE.read_text())
    existing = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())
    def request(path, token='', body=None):
        """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
        req = Request(os.environ.get('TRAINING_UIUX_BASE_URL', 'http://127.0.0.1:8000') + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, data=json.dumps(body).encode() if body is not None else None, method='POST' if body is not None else 'GET')
        try:
            with urlopen(req, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, json.load(exc)
    accounts = {'admin': existing['accounts']['admin'], 'reader': state, 'noperm': existing['accounts']['noperm']}
    tokens = {}
    for role, account in accounts.items():
        status, response = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'P16 API验收'})
        assert status == 200 and response['status'] == 1, (role, status, response.get('code'), response.get('message'))
        tokens[role] = response['data']['access']
    members_path = f'/api/plugins/training-core/projects/{PROJECT}/members'
    _, members = request(members_path, tokens['admin'])
    if not any(row['user_id'] == state['id'] for row in members['data']['list']):
        status, response = request(members_path + '/add', tokens['admin'], {'user_id': state['id'], 'role': 'viewer'})
        assert status in (200, 201) and response['status'] == 1
    base = '/api/plugins/training-core'
    list_path = f'{base}/projects/{PROJECT}/pipelines'
    detail_path = f'{base}/pipelines/{PIPELINE}'
    runs_path = f'{base}/projects/{PROJECT}/pipeline-runs?pipeline_id={PIPELINE}&limit=10'
    before_status, before = request(detail_path, tokens['admin'])
    _, before_runs = request(runs_path, tokens['admin'])
    assert before_status == 200
    cases = [
        ('admin-list', 'admin', list_path, None, 200),
        ('reader-list', 'reader', list_path, None, 200),
        ('reader-detail', 'reader', detail_path, None, 200),
        ('reader-runs', 'reader', runs_path, None, 200),
        ('reader-detail-repeat', 'reader', detail_path, None, 200),
        ('reader-create', 'reader', list_path + '/create', {}, 403),
        ('reader-update', 'reader', detail_path + '/update', {}, 403),
        ('reader-delete', 'reader', detail_path + '/delete', {}, 403),
        ('reader-run', 'reader', detail_path + '/run', {}, 403),
        ('noperm-list', 'noperm', list_path, None, 403),
        ('noperm-detail', 'noperm', detail_path, None, 403),
        ('reader-cross-project', 'reader', f'{base}/projects/bc9254f3-f73e-4890-9676-833aaf23539c/pipelines', None, 403),
        ('admin-missing-name', 'admin', list_path + '/create', {}, 400),
        ('admin-unknown-field', 'admin', list_path + '/create', {'name': 'invalid', 'unexpected': True}, 400),
    ]
    results = []
    for name, role, path, body, expected in cases:
        status, response = request(path, tokens[role], body)
        assert status == expected, (name, status, response.get('code'))
        assert response['status'] == (1 if status == 200 else 0), (name, status, response.get('status'), response.get('code'))
        results.append({'case': name, 'status': status, 'code': response.get('code')})
    _, after = request(detail_path, tokens['admin'])
    _, after_runs = request(runs_path, tokens['admin'])
    assert before['data'] == after['data'] and before_runs['data'] == after_runs['data']
    print(json.dumps({'cases': results, 'unchanged_pipeline_and_runs': True}))

if __name__ == '__main__':
    check() if sys.argv[-1] == 'check' else setup()
