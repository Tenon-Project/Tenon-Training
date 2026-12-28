"""P15 Trial 列表验收脚本：建研究、播种模拟 Trial 并经真实 API 校验读取权限。

用法：``python hpo_trials.local.py setup|seed|check|cleanup``。
setup 建三身份与 HPO 研究；seed 直接写库注入 80 条模拟 Trial（不启动真实训练）；
check 验证跨项目资源引用被拒、reader 可见全部 Trial 而 noperm 被拒；
cleanup 删除全部验收数据并做全库残留与完整性校验。
"""
import json
import os
import secrets
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Tenon.settings')
os.environ.setdefault('DEBUG', 'True')
os.environ.setdefault('SKIP_READY_DB_ACCESS', '1')
STATE = ROOT / 'data/uiux-p15-trials/state.json'
REPORT = ROOT / 'artifacts/training-uiux-browser/2026-10-14-p15-trials'
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
BASE = f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies'
TITLE = 'UI验收-P15-Trial列表-1014-道路巡检与夜间裂缝模型的超参数组合验证'
LONG_VALUE = 'AdamW-道路巡检与夜间复杂场景的稳定收敛策略-' * 8

def save(state):
    """将验收状态落盘（0600 权限），供后续阶段复用。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state)); STATE.chmod(0o600)

def request(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request('http://127.0.0.1:8001' + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)

def token_for(state, kind):
    """获取指定角色的 access token，未登录时自动登录并缓存。"""
    if kind not in state['tokens']:
        account = state['accounts'][kind]
        status, data = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'P15 Trial与资源API验收'})
        assert status == 200 and data['status'] == 1
        state['tokens'][kind] = data['data']['access']; save(state)
    return state['tokens'][kind]

import django
django.setup()
from django.conf import settings
from django.db import connection, transaction
from src.apps.user_manager.models import User
from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
from src.util.passwordUtils import encrypt_password
assert settings.DEBUG and connection.vendor == 'sqlite'
assert Path(connection.settings_dict['NAME']).resolve() == ROOT / 'db.sqlite3'

if sys.argv[1] == 'setup':
    assert not STATE.exists()
    state = {'accounts': {}, 'tokens': {}, 'empty_verified': False}
    with transaction.atomic():
        role = PermissionGroup.objects.create(key='uiux-p15-trials-reader-1014', name='UI验收 P15 Trial只读')
        for code in ('plugin.training-core.project.read', 'plugin.training-core.hpo.read'):
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.create(group=role, node=permission.code)
        state['reader_role_id'] = role.id
        for kind in ('admin', 'reader', 'noperm'):
            username = f'uiux_p15_trials_{kind}_1014'
            assert not User.objects.filter(userName=username).exists()
            password = secrets.token_urlsafe(24) + 'Aa1!'; hashed, salt = encrypt_password(password)
            user = User.objects.create(userName=username, realName=f'UI验收 P15 Trial {kind}', password=hashed, passwordSalt=salt, isNewUser=False)
            if kind != 'noperm':
                UserGroupMembership.objects.create(user=user, group=PermissionGroup.objects.get(key='super_admin') if kind == 'admin' else role)
            state['accounts'][kind] = {'id': user.id, 'username': username, 'password': password}
    save(state)
    status, data = request(f'/api/plugins/training-core/projects/{PROJECT}/members/add', token_for(state, 'admin'), {'user_id': state['accounts']['reader']['id'], 'role': 'viewer'})
    assert status == 201 and data['status'] == 1
    payload = {'experiment_id': '9d8af9d3-f466-476b-bfac-8ecc3dae9e62', 'name': TITLE, 'max_trials': 100, 'max_concurrent_trials': 4,
        'search_space': {'learning_rate': {'type': 'double', 'minval': 0.0001, 'maxval': 0.1}, 'optimizer': {'type': 'categorical', 'vals': ['AdamW', LONG_VALUE]}},
        'job_template': {'entrypoint': 'python train.py', 'env_preset_version_id': 'ebe89841-ae3a-5d95-a95e-98b1baca5941', 'code_snapshot_id': '80116844-f8e3-5a78-962b-20d584c80668', 'gpu_request': {'count': 1, 'kind': 'gpu'}}}
    status, data = request(BASE + '/create', token_for(state, 'admin'), payload)
    assert status == 201 and data['status'] == 1
    state['study_id'] = data['data']['id']; save(state)
    print(json.dumps({'study_id': state['study_id'], 'users': {key: value['id'] for key, value in state['accounts'].items()}}))
elif sys.argv[1] == 'seed':
    state = json.loads(STATE.read_text()); assert state['empty_verified']
    c = sqlite3.connect(ROOT / 'db.sqlite3')
    raw = state['study_id'].replace('-', ''); project = PROJECT.replace('-', '')
    assert c.execute('SELECT name,state FROM plugin_training_core_hpo_study WHERE id=?', (raw,)).fetchone() == (TITLE, 'draft')
    assert c.execute('SELECT COUNT(*) FROM plugin_training_core_hpo_trial WHERE study_id=?', (raw,)).fetchone()[0] == 0
    now = datetime.now(timezone.utc).isoformat()
    with c:
        c.execute('UPDATE plugin_training_core_hpo_study SET state=?,version=version+1 WHERE id=?', ('paused', raw))
        for number in range(1, 81):
            phase = 'completed' if number <= 18 else 'failed' if number <= 76 else 'pending'
            params = {'learning_rate': number / 1000, 'optimizer': LONG_VALUE if number == 80 else 'AdamW'}
            objective = str((18 - number) / 20) if phase == 'completed' else None
            c.execute('INSERT INTO plugin_training_core_hpo_trial (id,version,write_idempotency_key,study_id,project_id,trial_no,params_json,state,job_id,objective_value,rung,pruned,failure_type,idempotency_key,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (uuid.uuid4().hex, 0, None, raw, project, number, json.dumps(params), phase, None, objective, 0, False, 'submission_error' if phase == 'failed' else '', 'uiux-p15-trials-1014-' + str(number), now, now))
    state['seeded'] = True; save(state)
    print(json.dumps({'trials': 80, 'terminal_trials': 76, 'max_trials': 100, 'study_state': 'paused', 'simulated_records': True, 'live_training_started': False}))
elif sys.argv[1] == 'check':
    state = json.loads(STATE.read_text())
    token = token_for(state, 'admin')
    status, before = request(BASE, token); assert status == 200
    template = {'env_preset_version_id': 'ebe89841-ae3a-5d95-a95e-98b1baca5941', 'code_snapshot_id': '80116844-f8e3-5a78-962b-20d584c80668'}
    payload = {'experiment_id': '9d8af9d3-f466-476b-bfac-8ecc3dae9e62', 'name': 'uiux-hpo-cross-resource-1014', 'search_space': {'lr': {'type': 'const', 'val': 0.01}}, 'job_template': template}
    results = []
    for name, changed in (('foreign-environment', {'env_preset_version_id': 'f0050000-0000-0000-0000-000000000002'}), ('foreign-ready-snapshot', {'code_snapshot_id': 'f0050000-0000-0000-0000-000000000003'})):
        status, data = request(BASE + '/create', token, {**payload, 'job_template': {**template, **changed}})
        assert status == 404 and data['status'] == 0
        results.append({'case': name, 'http': status, 'code': data.get('code')})
    status, after = request(BASE, token); assert status == 200 and before['data'] == after['data']
    for kind, expected in (('reader', 200), ('noperm', 403)):
        status, data = request(BASE + '/' + state['study_id'] + '/trials', token_for(state, kind))
        assert status == expected
        if kind == 'reader': assert len(data['data']) == (80 if state.get('seeded') else 0)
        results.append({'role': kind, 'trials_http': status, 'count': len(data['data']) if status == 200 else None})
    status, data = request(BASE + '/' + state['study_id'], token); assert status == 200
    if state.get('seeded'): assert data['data']['trial_count'] == 80 and data['data']['completed_trial_count'] == 76 and float(data['data']['best_objective_value']) == 0
    REPORT.mkdir(parents=True, exist_ok=True)
    (REPORT / ('api-seeded.json' if state.get('seeded') else 'api-empty.json')).write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(json.dumps({'cases': results, 'rejected_requests_unchanged': True, 'live_training_started': False}))
elif sys.argv[1] == 'cleanup':
    state = json.loads(STATE.read_text())
    ids = [row['id'] for row in state['accounts'].values()]
    raw = state['study_id'].replace('-', '')
    c = sqlite3.connect(ROOT / 'db.sqlite3')
    counts = {}
    with c:
        assert c.execute('SELECT name,state,created_by_user_id FROM plugin_training_core_hpo_study WHERE id=?', (raw,)).fetchone() == (TITLE, 'paused', state['accounts']['admin']['id'])
        assert c.execute('SELECT COUNT(*) FROM plugin_training_core_hpo_trial WHERE study_id=? AND job_id IS NOT NULL', (raw,)).fetchone()[0] == 0
        for table in ('plugin_training_core_hpo_controller_tick', 'plugin_training_core_hpo_searcher_snapshot'):
            assert c.execute('SELECT COUNT(*) FROM ' + table + ' WHERE study_id=?', (raw,)).fetchone()[0] == 0
        counts['trials'] = c.execute('DELETE FROM plugin_training_core_hpo_trial WHERE study_id=?', (raw,)).rowcount
        assert counts['trials'] == 80
        counts['study'] = c.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=?', (raw,)).rowcount
        for kind, account in state['accounts'].items():
            user_id = account['id']
            assert c.execute('SELECT userName FROM users WHERE id=?', (user_id,)).fetchone() == (account['username'],)
            c.execute('DELETE FROM plugin_training_core_job_outbox_event WHERE project_id=? AND event_type=? AND json_extract(payload_json,\'$.user_id\')=?', (PROJECT.replace('-', ''), 'training.project.member.added', user_id))
            c.execute('DELETE FROM plugin_training_core_project_member WHERE project_id=? AND user_id=?', (PROJECT.replace('-', ''), user_id))
            c.execute('DELETE FROM audit_extension WHERE audit_id IN (SELECT id FROM audit WHERE user_id=?) OR related_user_id=?', (user_id, user_id))
            for table, column in (('audit', 'user_id'), ('access_log', 'user_id'), ('user_session_log', 'user'), ('user_login_devices', 'user_id'), ('auth_user_session_revocation_event', 'user_id'), ('dashboard_config', 'user_id'), ('perm_user_group', 'user_id')):
                c.execute('DELETE FROM ' + table + ' WHERE ' + column + '=?', (user_id,))
            counts[kind + '-user'] = c.execute('DELETE FROM users WHERE id=?', (user_id,)).rowcount
        role_id = state['reader_role_id']
        assert c.execute('SELECT key FROM perm_group WHERE id=?', (role_id,)).fetchone() == ('uiux-p15-trials-reader-1014',)
        c.execute('DELETE FROM perm_group_node WHERE group_id=?', (role_id,))
        counts['reader-role'] = c.execute('DELETE FROM perm_group WHERE id=?', (role_id,)).rowcount
    dump = '\n'.join(c.iterdump())
    assert raw not in dump and state['study_id'] not in dump and TITLE not in dump
    assert all(account['username'] not in dump for account in state['accounts'].values())
    assert 'uiux-p15-trials-reader-1014' not in dump
    assert c.execute('PRAGMA foreign_key_check').fetchall() == []
    assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    result = {'deleted': counts, 'residue': 0, 'integrity': 'ok'}
    (REPORT / 'cleanup.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result))
