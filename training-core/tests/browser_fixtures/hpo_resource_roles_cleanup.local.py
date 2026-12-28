"""P15 资源角色验收的清理脚本：删除验收用 HPO 研究、账号与权限组并校验无残留。

用法：``python hpo_resource_roles_cleanup.local.py all|residue``。
all 删除研究与全部验收账号/角色；residue 仅清理 access_log 等残留引用。
删除后对全库 iterdump 断言无残留字符串，并执行外键与完整性检查。
"""
import json
import sqlite3
import sys
from pathlib import Path

root = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
state = json.loads(Path(__file__).with_name('hpo_resource_roles.json.local').read_text())
c = sqlite3.connect(root / 'db.sqlite3')
counts = {}
removed_ids = []
names = ['UI验收-P15-拒绝配置-1014']
if sys.argv[1] in ('all', 'residue'):
    names.append('UI验收-P15-普通创建-1014')
with c:
    for name in names:
        rows = c.execute('SELECT id,state,created_by_user_id FROM plugin_training_core_hpo_study WHERE name=?', (name,)).fetchall()
        assert len(rows) <= 1
        for identifier, phase, actor in rows:
            assert phase == 'draft' and actor == state['writer']['id']
            canonical = f'{identifier[:8]}-{identifier[8:12]}-{identifier[12:16]}-{identifier[16:20]}-{identifier[20:]}'
            for table in ('plugin_training_core_hpo_trial', 'plugin_training_core_hpo_searcher_snapshot', 'plugin_training_core_hpo_controller_tick'):
                assert c.execute('SELECT COUNT(*) FROM ' + table + ' WHERE study_id=?', (identifier,)).fetchone()[0] == 0
            assert c.execute('SELECT COUNT(*) FROM plugin_training_core_job_outbox_event WHERE aggregate_id IN (?,?)', (identifier, canonical)).fetchone()[0] == 0
            audit_ids = [row[0] for row in c.execute('SELECT id FROM audit WHERE user_id=? AND (content LIKE ? OR content LIKE ?)', (actor, '%' + identifier + '%', '%' + canonical + '%'))]
            for audit_id in audit_ids:
                c.execute('DELETE FROM audit_extension WHERE audit_id=?', (audit_id,))
                c.execute('DELETE FROM audit WHERE id=? AND user_id=?', (audit_id, actor))
            counts[name] = c.execute('DELETE FROM plugin_training_core_hpo_study WHERE id=? AND name=?', (identifier, name)).rowcount
            removed_ids.extend((identifier, canonical))
    if sys.argv[1] == 'all':
        for kind, account in state.items():
            user_id, role_id = account['id'], account['role_id']
            assert c.execute('SELECT userName FROM users WHERE id=?', (user_id,)).fetchone() == (account['username'],)
            assert c.execute('SELECT key FROM perm_group WHERE id=?', (role_id,)).fetchone() == (f'uiux-p15-resource-{kind}-1014',)
            assert c.execute('SELECT COUNT(*) FROM plugin_training_core_hpo_study WHERE created_by_user_id=?', (user_id,)).fetchone()[0] == 0
            c.execute('DELETE FROM plugin_training_core_project_member WHERE project_id=? AND user_id=?', ('bc9254f3f73e48909676833aaf23539c', user_id))
            c.execute('DELETE FROM plugin_training_core_job_outbox_event WHERE project_id=? AND event_type=? AND json_extract(payload_json,\'$.user_id\')=?', ('bc9254f3f73e48909676833aaf23539c', 'training.project.member.added', user_id))
            c.execute('DELETE FROM audit_extension WHERE audit_id IN (SELECT id FROM audit WHERE user_id=?) OR related_user_id=?', (user_id, user_id))
            for table, column in (('user_session_log', 'user'), ('user_login_devices', 'user_id'), ('auth_user_session_revocation_event', 'user_id'), ('dashboard_config', 'user_id'), ('audit', 'user_id'), ('access_log', 'user_id'), ('perm_user_group', 'user_id')):
                c.execute('DELETE FROM ' + table + ' WHERE ' + column + '=?', (user_id,))
            c.execute('DELETE FROM perm_group_node WHERE group_id=?', (role_id,))
            counts[kind + '-role'] = c.execute('DELETE FROM perm_group WHERE id=?', (role_id,)).rowcount
            counts[kind + '-user'] = c.execute('DELETE FROM users WHERE id=?', (user_id,)).rowcount
    elif sys.argv[1] == 'residue':
        for kind, account in state.items():
            assert c.execute('SELECT COUNT(*) FROM users WHERE id=?', (account['id'],)).fetchone()[0] == 0
            assert c.execute('SELECT COUNT(*) FROM perm_group WHERE id=?', (account['role_id'],)).fetchone()[0] == 0
            counts[kind + '-access-log'] = c.execute('DELETE FROM access_log WHERE user_id=?', (account['id'],)).rowcount
dump = '\n'.join(c.iterdump())
assert all(identifier not in dump for identifier in removed_ids)
assert all(name not in dump for name in names)
if sys.argv[1] in ('all', 'residue'):
    assert all(account['username'] not in dump and f'uiux-p15-resource-{kind}-1014' not in dump for kind, account in state.items())
    assert all(c.execute('SELECT COUNT(*) FROM plugin_training_core_project_member WHERE user_id=?', (account['id'],)).fetchone()[0] == 0 for account in state.values())
assert c.execute('PRAGMA foreign_key_check').fetchall() == []
assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
print(json.dumps({'deleted': counts, 'residue': 0, 'integrity': 'ok'}))
