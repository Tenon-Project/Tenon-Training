"""精确清理P15只读验收身份与尚未启动的草稿。"""
import json
import sqlite3
from pathlib import Path
root=next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
state=json.loads(Path(__file__).with_name('p15_reader_recovery.json.local').read_text())
c=sqlite3.connect(root/'db.sqlite3')
counts={}
with c:
    assert c.execute('SELECT userName FROM users WHERE id=?',(state['id'],)).fetchone()==(state['username'],)
    assert c.execute('SELECT key FROM perm_group WHERE id=?',(state['role_id'],)).fetchone()==('uiux-p15-reader-1014',)
    if 'study_id' in state:
        raw=state['study_id'].replace('-','')
        row=c.execute('SELECT name,state FROM plugin_training_core_hpo_study WHERE id=?',(raw,)).fetchone()
        assert row==('UI验收-P15-读取恢复-1014','draft')
        for table in ('plugin_training_core_hpo_trial','plugin_training_core_hpo_searcher_snapshot','plugin_training_core_hpo_controller_tick'):
            assert c.execute('SELECT COUNT(*) FROM '+table+' WHERE study_id=?',(raw,)).fetchone()[0]==0
        counts['study']=c.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=?',(raw,)).rowcount
        counts['study_audit']=c.execute('DELETE FROM audit WHERE content LIKE ? OR content LIKE ?',('%'+raw+'%','%'+state['study_id']+'%')).rowcount
    counts['members']=c.execute('DELETE FROM plugin_training_core_project_member WHERE user_id=?',(state['id'],)).rowcount
    counts['member_events']=c.execute('DELETE FROM plugin_training_core_job_outbox_event WHERE payload_json LIKE ? OR payload_json LIKE ?',('%"user_id": '+str(state['id'])+'%','%"user_id":'+str(state['id'])+'%')).rowcount
    for table,column in (('user_session_log','user'),('audit','user_id'),('perm_user_group','user_id')):
        counts[table]=c.execute('DELETE FROM '+table+' WHERE '+column+'=?',(state['id'],)).rowcount
    counts['permissions']=c.execute('DELETE FROM perm_group_node WHERE group_id=?',(state['role_id'],)).rowcount
    counts['role']=c.execute('DELETE FROM perm_group WHERE id=?',(state['role_id'],)).rowcount
    counts['user']=c.execute('DELETE FROM users WHERE id=?',(state['id'],)).rowcount
dump='\n'.join(c.iterdump())
assert state['username'] not in dump and 'uiux-p15-reader-1014' not in dump
if 'study_id' in state: assert state['study_id'] not in dump and state['study_id'].replace('-','') not in dump
assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
print(json.dumps({'deleted':counts,'residue':0,'integrity':'ok'}))
