"""精确清理未启动的HPO详情容器验收草稿。"""
import json
import sqlite3
from pathlib import Path

connection = sqlite3.connect(next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file()) / 'db.sqlite3')
identifier = '356cb6fe22f84daeab13157f5134dd2d'
canonical = '356cb6fe-22f8-4dae-ab13-157f5134dd2d'
with connection:
    row = connection.execute('SELECT name,state,project_id FROM plugin_training_core_hpo_study WHERE id=?', (identifier,)).fetchone()
    assert row and row[0].startswith('UI验收-P15-详情容器-1013-') and row[1:] == ('draft', 'bc9254f3f73e48909676833aaf23539c'), row
    name = row[0]
    for table in ('plugin_training_core_hpo_trial', 'plugin_training_core_hpo_searcher_snapshot', 'plugin_training_core_hpo_controller_tick'):
        assert connection.execute('SELECT COUNT(*) FROM '+table+' WHERE study_id=?', (identifier,)).fetchone()[0] == 0
    assert connection.execute('SELECT COUNT(*) FROM plugin_training_core_job_outbox_event WHERE aggregate_id IN (?,?)', (identifier, canonical)).fetchone()[0] == 0
    audit = connection.execute('DELETE FROM audit WHERE id=52950 AND content LIKE ?', ('%'+name+'%',)).rowcount
    removed = connection.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=? AND state=? AND name=?', (identifier, 'draft', name)).rowcount
    assert removed == 1 and audit == 1
dump = '\n'.join(connection.iterdump())
assert all(value not in dump for value in (identifier, canonical, name))
assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
assert connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
print(json.dumps({'study_deleted': removed, 'audit_deleted': audit, 'residue': 0, 'foreign_key_violations': 0, 'integrity': 'ok'}))
