"""精确清理本轮尚未启动的单条验收草稿。"""
import json
import sqlite3
from pathlib import Path

root = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
connection = sqlite3.connect(root / 'db.sqlite3')
identifier = 'b4065a2b278a463a82d1ab2e4db99e04'
canonical = 'b4065a2b-278a-463a-82d1-ab2e4db99e04'
name = 'UI验收-P15-模板契约-1013'
with connection:
    row = connection.execute('SELECT name,state,project_id FROM plugin_training_core_hpo_study WHERE id=?', (identifier,)).fetchone()
    assert row == (name, 'draft', 'bc9254f3f73e48909676833aaf23539c'), row
    for table in ('plugin_training_core_hpo_trial', 'plugin_training_core_hpo_searcher_snapshot', 'plugin_training_core_hpo_controller_tick'):
        assert connection.execute('SELECT COUNT(*) FROM '+table+' WHERE study_id=?', (identifier,)).fetchone()[0] == 0
    assert connection.execute('SELECT COUNT(*) FROM plugin_training_core_job_outbox_event WHERE aggregate_id IN (?,?)', (identifier, canonical)).fetchone()[0] == 0
    audit = connection.execute('DELETE FROM audit WHERE id=52946 AND content LIKE ?', ('%'+name+'%',)).rowcount
    removed = connection.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=? AND state=? AND name=?', (identifier, 'draft', name)).rowcount
    assert removed == 1 and audit == 1
dump = '\n'.join(connection.iterdump())
assert all(value not in dump for value in (identifier, canonical, name))
assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
assert connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
print(json.dumps({'study_deleted': removed, 'audit_deleted': audit, 'residue': 0, 'foreign_key_violations': 0, 'integrity': 'ok'}))
