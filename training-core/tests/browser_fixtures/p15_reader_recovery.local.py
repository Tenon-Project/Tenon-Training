"""P15 最小只读角色及读取恢复验收夹具。"""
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
STATE = Path(__file__).with_name('p15_reader_recovery.json.local')
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'

def request(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request('http://127.0.0.1:8001'+path, headers={'Content-Type':'application/json','Authorization':'Bearer '+token}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response: return response.status, json.load(response)
    except HTTPError as exc: return exc.code, json.load(exc)

def login(account):
    """以指定账号登录并返回 access token。"""
    status, data = request('/api/auth/login', body={'username':account['username'],'password':account['password'],'device_name':'P15读取恢复验收'})
    assert status == 200 and data['status'] == 1
    return data['data']['access']

accounts = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']
if sys.argv[1] == 'reader':
    import django
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password
    assert not STATE.exists()
    with transaction.atomic():
        role = PermissionGroup.objects.create(key='uiux-p15-reader-1014',name='UI验收 P15只读 1014')
        for code in ('plugin.training-core.project.read','plugin.training-core.hpo.read'):
            permission = PermissionCode.objects.get(code=code)
            GroupPermissionNode.objects.create(group=role,node=permission.code)
        password = secrets.token_urlsafe(24)+'Aa1!'
        hashed, salt = encrypt_password(password)
        user = User.objects.create(userName='uiux_p15_reader_1014',realName='UI验收 P15只读 1014',password=hashed,passwordSalt=salt,isNewUser=False)
        UserGroupMembership.objects.create(user=user,group=role)
    state = {'username':user.userName,'password':password,'id':user.id,'role_id':role.id}
    STATE.write_text(json.dumps(state)); STATE.chmod(0o600)
    status, data = request(f'/api/plugins/training-core/projects/{PROJECT}/members/add',login(accounts['admin']),{'user_id':user.id,'role':'viewer'})
    assert status == 201 and data['status'] == 1
    print(json.dumps({'reader':user.id,'role':role.id}))
elif sys.argv[1] == 'member':
    state=json.loads(STATE.read_text())
    token=login(accounts['admin'])
    status,data=request(f'/api/plugins/training-core/projects/{PROJECT}/members',token)
    assert status==200
    if not any(row['user_id']==state['id'] for row in data['data']['list']):
        status,data=request(f'/api/plugins/training-core/projects/{PROJECT}/members/add',token,{'user_id':state['id'],'role':'viewer'})
        assert status==201 and data['status']==1
    print('reader membership verified')
elif sys.argv[1] == 'fixture':
    state = json.loads(STATE.read_text())
    status,data = request(f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies/create',login(accounts['admin']),{'experiment_id':'9d8af9d3-f466-476b-bfac-8ecc3dae9e62','name':'UI验收-P15-读取恢复-1014','search_space':{'lr':{'type':'const','val':0.01}},'job_template':{'entrypoint':'train.py','gpu_request':{'count':1,'kind':'gpu'}}})
    assert status == 201 and data['status'] == 1
    state['study_id'] = data['data']['id']; STATE.write_text(json.dumps(state)); STATE.chmod(0o600)
    print(json.dumps({'study_id':state['study_id']}))
elif sys.argv[1] == 'check':
    state = json.loads(STATE.read_text())
    tokens = {'admin':login(accounts['admin']),'reader':login(state),'noperm':login(accounts['noperm'])}
    base=f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies'
    detail=base+'/'+state['study_id']
    _,before=request(detail,tokens['admin'])
    results=[]
    for name,role,path,body,expected in (
        ('reader-list','reader',base,None,200),('reader-detail','reader',detail,None,200),('reader-trials','reader',detail+'/trials',None,200),
        ('reader-start','reader',detail+'/start',{},403),('reader-cancel','reader',detail+'/cancel',{},403),
        ('noperm-detail','noperm',detail,None,403),
        ('reader-cross-project','reader',base.replace(PROJECT,'66c00f28-53c0-4988-80e7-5b362f73feb7'),None,403),
    ):
        status,data=request(path,tokens[role],body)
        assert status == expected,(name,status,data.get('code'))
        results.append({'case':name,'http':status,'code':data.get('code')})
    _,after=request(detail,tokens['admin']); assert before['data']==after['data']
    print(json.dumps({'cases':results,'study_unchanged':True}))
