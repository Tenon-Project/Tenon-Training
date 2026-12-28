"""HPO 执行身份验收脚本：创建非项目成员账号并通过真实 API 验证启动被拒。

用法：``python hpo_executor.local.py setup|check|cleanup``。
setup 创建超管账号并建立 HPO 研究；check 以该身份重复请求启动，断言被
403 executor_not_member 拒绝且研究状态与 trial 表无任何变化；cleanup
删除研究、账号及关联数据并做库完整性校验。
"""
import json
import os
import secrets
import sqlite3
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
sys.path.insert(0, str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Tenon.settings')
os.environ.setdefault('DEBUG', 'True')
os.environ.setdefault('SKIP_READY_DB_ACCESS', '1')
STATE = ROOT / 'data/uiux-hpo-executor/state.json'
REPORT = ROOT / 'artifacts/training-uiux-browser/2026-10-14-runtime-readiness'
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
BASE = f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies'
NAME = 'UI验收-P15-执行身份-1014'

def save(state):
    """将验收状态落盘（0600 权限），供后续阶段复用。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state)); STATE.chmod(0o600)

def call(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request('http://127.0.0.1:8001'+path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer '+token}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response: return response.status, json.load(response)
    except HTTPError as error: return error.code, json.load(error)

import django
django.setup()
from django.conf import settings
from django.db import connection, transaction
from src.apps.user_manager.models import User
from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
from src.util.passwordUtils import encrypt_password
assert settings.DEBUG and connection.vendor == 'sqlite' and Path(connection.settings_dict['NAME']).resolve() == ROOT/'db.sqlite3'

if sys.argv[1] == 'setup':
    assert not STATE.exists()
    password = secrets.token_urlsafe(24)+'Aa1!'; hashed, salt = encrypt_password(password)
    with transaction.atomic():
        user = User.objects.create(userName='uiux_hpo_executor_1014', realName='UI验收 HPO执行身份', password=hashed, passwordSalt=salt, isNewUser=False)
        UserGroupMembership.objects.create(user=user, group=PermissionGroup.objects.get(key='super_admin'))
    state = {'username': user.userName, 'password': password, 'user_id': user.id}
    save(state)
    status, data = call('/api/auth/login', body={'username':state['username'], 'password':password, 'device_name':'HPO执行身份API验收'})
    assert status == 200 and data['status'] == 1
    state['token'] = data['data']['access']; save(state)
    status, data = call(BASE+'/create', state['token'], {'experiment_id':'9d8af9d3-f466-476b-bfac-8ecc3dae9e62','name':NAME,'search_space':{'lr':{'type':'const','val':0.01}},'job_template':{'entrypoint':'python train.py','env_preset_version_id':'ebe89841-ae3a-5d95-a95e-98b1baca5941','code_snapshot_id':'80116844-f8e3-5a78-962b-20d584c80668','gpu_request':{'count':1,'kind':'gpu'}}})
    assert status == 201 and data['status'] == 1
    state['study_id'] = data['data']['id']; save(state)
    print(json.dumps({'user_id':user.id,'study_id':state['study_id']}))
elif sys.argv[1] == 'check':
    state = json.loads(STATE.read_text())
    status, before = call(BASE+'/'+state['study_id'], state['token']); assert status == 200, (status,before.get('code'))
    c = sqlite3.connect('file:'+str(ROOT/'db.sqlite3')+'?mode=ro', uri=True)
    assert c.execute('SELECT COUNT(*) FROM plugin_training_core_project_member WHERE project_id=? AND user_id=?',(PROJECT.replace('-',''),state['user_id'])).fetchone()[0] == 0
    results = []
    for repeat in range(2):
        status, data = call(BASE+'/'+state['study_id']+'/start', state['token'], {})
        assert status == 403 and data['status'] == 0 and data['code'] == 'training.hpo.executor_not_member', (status,data.get('code'))
        results.append({'request':repeat+1,'http':status,'code':data['code']})
    status, after = call(BASE+'/'+state['study_id'], state['token']); assert status == 200 and before['data'] == after['data']
    assert c.execute('SELECT COUNT(*) FROM plugin_training_core_hpo_trial WHERE study_id=?',(state['study_id'].replace('-',''),)).fetchone()[0] == 0
    REPORT.mkdir(parents=True, exist_ok=True)
    (REPORT/'executor-api.json').write_text(json.dumps({'cases':results,'study_unchanged':True,'trial_count':0,'live_training_started':False}, indent=2))
    print(json.dumps({'cases':results,'study_unchanged':True,'trial_count':0}))
elif sys.argv[1] == 'cleanup':
    state = json.loads(STATE.read_text()); c = sqlite3.connect(ROOT/'db.sqlite3'); raw = state['study_id'].replace('-',''); user_id=state['user_id']
    with c:
        assert c.execute('SELECT name,state,created_by_user_id FROM plugin_training_core_hpo_study WHERE id=?',(raw,)).fetchone() == (NAME,'draft',user_id)
        for table in ('plugin_training_core_hpo_trial','plugin_training_core_hpo_searcher_snapshot','plugin_training_core_hpo_controller_tick'):
            assert c.execute('SELECT COUNT(*) FROM '+table+' WHERE study_id=?',(raw,)).fetchone()[0] == 0
        deleted = c.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=?',(raw,)).rowcount
        c.execute('DELETE FROM audit_extension WHERE audit_id IN (SELECT id FROM audit WHERE user_id=?) OR related_user_id=?',(user_id,user_id))
        for table,column in (('audit','user_id'),('access_log','user_id'),('user_session_log','user'),('user_login_devices','user_id'),('auth_user_session_revocation_event','user_id'),('dashboard_config','user_id'),('perm_user_group','user_id')):
            c.execute('DELETE FROM '+table+' WHERE '+column+'=?',(user_id,))
        assert c.execute('SELECT userName FROM users WHERE id=?',(user_id,)).fetchone() == (state['username'],)
        users = c.execute('DELETE FROM users WHERE id=?',(user_id,)).rowcount
    dump='\n'.join(c.iterdump()); assert all(value not in dump for value in (raw,state['study_id'],NAME,state['username']))
    assert c.execute('PRAGMA foreign_key_check').fetchall() == [] and c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    result={'study_deleted':deleted,'user_deleted':users,'residue':0,'integrity':'ok'}
    (REPORT/'executor-cleanup.json').write_text(json.dumps(result,indent=2)); print(json.dumps(result))
