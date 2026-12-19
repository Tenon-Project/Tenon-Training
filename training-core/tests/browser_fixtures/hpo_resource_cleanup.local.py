"""精确清理本轮配置草稿，不触碰既有环境和快照。"""
import json
import sqlite3
from pathlib import Path
c=sqlite3.connect(next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())/'db.sqlite3')
identifier='28ec517c8262450e904dc96ecc255525'
canonical='28ec517c-8262-450e-904d-c96ecc255525'
name='UI验收-P15-执行引用-1014'
with c:
    assert c.execute('SELECT name,state FROM plugin_training_core_hpo_study WHERE id=?',(identifier,)).fetchone()==(name,'draft')
    for table in ('plugin_training_core_hpo_trial','plugin_training_core_hpo_searcher_snapshot','plugin_training_core_hpo_controller_tick'):
        assert c.execute('SELECT COUNT(*) FROM '+table+' WHERE study_id=?',(identifier,)).fetchone()[0]==0
    assert c.execute('SELECT COUNT(*) FROM plugin_training_core_job_outbox_event WHERE aggregate_id IN (?,?)',(identifier,canonical)).fetchone()[0]==0
    audit=c.execute('DELETE FROM audit WHERE id=52972 AND content LIKE ?',('%'+name+'%',)).rowcount
    deleted=c.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=? AND name=?',(identifier,name)).rowcount
    assert audit==1 and deleted==1
dump='\n'.join(c.iterdump()); assert all(value not in dump for value in (identifier,canonical,name))
assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
print(json.dumps({'study_deleted':deleted,'audit_deleted':audit,'residue':0,'integrity':'ok'}))
