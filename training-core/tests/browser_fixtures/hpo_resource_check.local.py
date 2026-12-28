"""本地真实HTTP资源拒绝验收，不启动完整任务。"""
import json
import sqlite3
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError
root=next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
account=json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']['admin']
def request(path,token='',body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req=Request('http://127.0.0.1:8001'+path,headers={'Content-Type':'application/json','Authorization':'Bearer '+token},data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req,timeout=20) as response: return response.status,json.load(response)
    except HTTPError as error: return error.code,json.load(error)
status,data=request('/api/auth/login',body={'username':account['username'],'password':account['password'],'device_name':'HPO配置契约验收'})
assert status==200 and data['status']==1
token=data['data']['access']
project='bc9254f3-f73e-4890-9676-833aaf23539c'
base=f'/api/plugins/training-core/projects/{project}/hpo-studies'
_,before=request(base,token)
results=[]
for name,path,body,expected in (
    ('incomplete-start',base+'/55219397-7b56-4e2b-8e60-ffb6dfeee3df/start',{},400),
    ('missing-environment',base+'/create',{'experiment_id':'9d8af9d3-f466-476b-bfac-8ecc3dae9e62','name':'uiux-hpo-invalid-resource','search_space':{'lr':{'type':'const','val':0.1}},'job_template':{'env_preset_version_id':'00000000-0000-4000-8000-000000000099'}},404),
    ('missing-snapshot',base+'/create',{'experiment_id':'9d8af9d3-f466-476b-bfac-8ecc3dae9e62','name':'uiux-hpo-invalid-resource','search_space':{'lr':{'type':'const','val':0.1}},'job_template':{'code_snapshot_id':'00000000-0000-4000-8000-000000000099'}},404),
):
    status,data=request(path,token,body)
    assert status==expected and data['status']==0,(name,status,data.get('code'))
    results.append({'case':name,'http':status,'code':data.get('code')})
_,after=request(base,token); assert before['data']==after['data']
c=sqlite3.connect('file:'+str(root/'db.sqlite3')+'?mode=ro',uri=True)
row=c.execute('SELECT id,state,job_template_json FROM plugin_training_core_hpo_study WHERE name=?',('UI验收-P15-执行引用-1014',)).fetchone()
assert row and row[1]=='draft'
template=json.loads(row[2]); assert template['env_preset_version_id'] and template['code_snapshot_id']
print(json.dumps({'cases':results,'studies_unchanged':True,'browser_created_id':row[0],'browser_template_has_both_refs':True}))
