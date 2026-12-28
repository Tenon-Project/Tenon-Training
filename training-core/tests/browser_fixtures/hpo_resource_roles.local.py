"""P15 资源角色验收脚本：创建受限角色账号并经真实 API 验证 HPO 权限矩阵。

用法：``python hpo_resource_roles.local.py setup|members|check``。
setup 创建 writer/noenv 两个受限角色并加入项目；members 补授权实验读取；
check 以多角色身份发起 14 组越权/非法参数请求，断言拒绝状态码且研究列表不变。
"""
import json
import os
import secrets
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Tenon.settings')
os.environ.setdefault('DEBUG', 'True')
os.environ.setdefault('SKIP_READY_DB_ACCESS', '1')
STATE = Path(__file__).with_name('hpo_resource_roles.json.local')
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
EXPERIMENT = '9d8af9d3-f466-476b-bfac-8ecc3dae9e62'
BASE = f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies'

def request(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request('http://127.0.0.1:8001' + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)

def login(account):
    """以指定账号登录并返回 access token。"""
    status, data = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'P15普通身份配置验收'})
    assert status == 200 and data['status'] == 1
    return data['data']['access']

accounts = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']
if sys.argv[1] == 'setup':
    import django
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password
    assert not STATE.exists()
    state = {}
    with transaction.atomic():
        for kind in ('writer', 'noenv'):
            role = PermissionGroup.objects.create(key=f'uiux-p15-resource-{kind}-1014', name=f'UI验收 P15配置 {kind} 1014')
            codes = ['plugin.training-core.project.read', 'plugin.training-core.experiment.read', 'plugin.training-core.hpo.read', 'plugin.training-core.hpo.write']
            if kind == 'writer':
                codes.append('plugin.training-core.env.read')
            for code in codes:
                permission = PermissionCode.objects.get(code=code)
                GroupPermissionNode.objects.create(group=role, node=permission.code)
            password = secrets.token_urlsafe(24) + 'Aa1!'
            hashed, salt = encrypt_password(password)
            user = User.objects.create(userName=f'uiux_p15_resource_{kind}_1014', realName=f'UI验收 P15配置 {kind}', password=hashed, passwordSalt=salt, isNewUser=False)
            UserGroupMembership.objects.create(user=user, group=role)
            state[kind] = {'id': user.id, 'username': user.userName, 'password': password, 'role_id': role.id, 'permission_codes': codes}
    STATE.write_text(json.dumps(state)); STATE.chmod(0o600)
    token = login(accounts['admin'])
    for account in state.values():
        status, data = request(f'/api/plugins/training-core/projects/{PROJECT}/members/add', token, {'user_id': account['id'], 'role': 'developer'})
        assert status == 201 and data['status'] == 1, (status, data.get('code'))
    print(json.dumps({'users': {key: value['id'] for key, value in state.items()}, 'admin_permissions_granted': False}))
elif sys.argv[1] == 'members':
    import django
    django.setup()
    from src.apps.permission_manager.models import PermissionCode, GroupPermissionNode
    state = json.loads(STATE.read_text())
    for account in state.values():
        code = 'plugin.training-core.experiment.read'
        if code not in account['permission_codes']:
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.get_or_create(
                group_id=account['role_id'],
                node=permission.code,
                defaults={'value': True},
            )
            account['permission_codes'].append(code)
    STATE.write_text(json.dumps(state)); STATE.chmod(0o600)
    token = login(accounts['admin'])
    status, data = request(f'/api/plugins/training-core/projects/{PROJECT}/members', token)
    assert status == 200 and data['status'] == 1
    members = {row['user_id'] for row in data['data']['list']}
    for account in state.values():
        if account['id'] not in members:
            status, data = request(f'/api/plugins/training-core/projects/{PROJECT}/members/add', token, {'user_id': account['id'], 'role': 'developer'})
            assert status == 201 and data['status'] == 1, (status, data.get('code'))
    print(json.dumps({'users': {key: value['id'] for key, value in state.items()}, 'project_role': 'developer', 'admin_permissions_granted': False}))
elif sys.argv[1] == 'check':
    state = json.loads(STATE.read_text())
    tokens = {key: login(account) for key, account in state.items()}
    tokens['noperm'] = login(accounts['noperm'])
    tokens['reader'] = login(json.loads(Path(__file__).with_name('p15_reader_recovery.json.local').read_text()))
    results = []
    _, baseline = request(BASE, tokens['writer'])
    template = {'env_preset_version_id': 'ebe89841-ae3a-5d95-a95e-98b1baca5941', 'entrypoint': 'python train.py', 'gpu_request': {'count': 1, 'kind': 'gpu'}}
    payload = {'name': 'UI验收-P15-拒绝配置-1014', 'experiment_id': EXPERIMENT, 'search_space': {'lr': {'type': 'double', 'minval': 0.0001, 'maxval': 0.1}}, 'job_template': template}
    cases = [
        ('writer-list', 'writer', BASE, None, 200),
        ('writer-environments', 'writer', f'/api/plugins/training-core/projects/{PROJECT}/env-presets', None, 200),
        ('noenv-environments', 'noenv', f'/api/plugins/training-core/projects/{PROJECT}/env-presets', None, 403),
        ('reader-create', 'reader', BASE + '/create', payload, 403),
        ('noperm-list', 'noperm', BASE, None, 403),
        ('noperm-create', 'noperm', BASE + '/create', payload, 403),
        ('writer-cross-project', 'writer', BASE.replace(PROJECT, '66c00f28-53c0-4988-80e7-5b362f73feb7') + '/create', payload, 403),
        ('snapshot-type', 'writer', BASE + '/create', {**payload, 'job_template': {**template, 'code_snapshot_id': 7}}, 400),
        ('snapshot-type-repeat', 'writer', BASE + '/create', {**payload, 'job_template': {**template, 'code_snapshot_id': 7}}, 400),
        ('missing-name', 'writer', BASE + '/create', {**payload, 'name': ''}, 400),
        ('snapshot-malformed-uuid', 'writer', BASE + '/create', {**payload, 'job_template': {**template, 'code_snapshot_id': 'invalid'}}, 400),
        ('snapshot-unknown-field', 'writer', BASE + '/create', {**payload, 'job_template': {**template, 'code_commit': 'fake'}}, 400),
        ('strategy-invalid-enum', 'writer', BASE + '/create', {**payload, 'strategy': 'unsupported'}, 400),
        ('sensitive-env', 'writer', BASE + '/create', {**payload, 'job_template': {**template, 'env_vars': {'API_TOKEN': 'disposable-value'}}}, 400),
    ]
    for name, role, path, body, expected in cases:
        status, data = request(path, tokens[role], body)
        assert status == expected, (name, status, data.get('code'))
        results.append({'case': name, 'http': status, 'code': data.get('code')})
    _, final = request(BASE, tokens['writer'])
    assert baseline['data'] == final['data']
    output = ROOT / 'artifacts/training-uiux-browser/2026-10-14-p15-resource-roles'
    output.mkdir(parents=True, exist_ok=True)
    report = {'cases': results, 'studies_unchanged': True, 'live_training_started': False}
    (output / 'api-role-results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report))
