"""P03 作业动作权限的交互式 HTTP 验收：临时授权 job.read 后验证列表可见性。

以 stdin/stdout JSON 行协议驱动：prepare 授予权限并采集三身份的作业列表
快照，restore 还原角色与成员关系，exit 校验已还原后退出。
"""
from __future__ import annotations

import json
import sys
import p15_access_http as client

PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
EXPERIMENT = '9d8af9d3-f466-476b-bfac-8ecc3dae9e62'
PERMISSION = 'plugin.training-core.job.read'

def main() -> None:
    """按 stdin 指令执行 prepare/restore/exit 三阶段权限验收。"""
    root, _ = client.login('codex_uiux_p13_export_1005')
    _, member = client.login('codex_uiux_p13_member_1005')
    role_path = f"/api/permissions/roles/{member['roleId']}"
    before = sorted(code for code, enabled in client.success(role_path, root)['Permission'].items() if enabled)
    granted = sorted(set(before) | {PERMISSION})
    members_path = f'/api/plugins/training-core/projects/{PROJECT}/members'
    original = [row for row in client.success(members_path, root)['list'] if row['user_id'] == member['id']]
    prepared = False
    print(json.dumps({'before': before, 'membership_existed': bool(original)}), flush=True)
    for line in sys.stdin:
        action = json.loads(line)['action']
        root, _ = client.login('codex_uiux_p13_export_1005')
        if action == 'prepare':
            if prepared:
                raise ValueError('Already prepared')
            current = sorted(code for code, enabled in client.success(role_path, root)['Permission'].items() if enabled)
            if current != before:
                raise ValueError('Role changed before prepare')
            client.success(role_path, root, method='PUT', body={'data': {'permissions': granted}})
            prepared = True
            if not original:
                client.success(members_path + '/add', root, method='POST', body={'user_id': member['id'], 'role': 'viewer'})
            token, _ = client.login('codex_uiux_p13_member_1005')
            denied, _ = client.login('codex_uiux_p13_noperm_1005')
            results = []
            for name, credential in [('admin', root), ('member', token), ('noperm', denied)]:
                status, value = client.request(f'/api/plugins/training-core/jobs?experiment_id={EXPERIMENT}', credential)
                results.append({'case': name, 'status': status, 'code': value.get('code'), 'jobs': len(value.get('data', {}).get('list', [])), 'can_archive': [row.get('can_archive') for row in value.get('data', {}).get('list', [])]})
            print(json.dumps({'prepared': True, 'results': results}), flush=True)
        elif action == 'restore':
            current = sorted(code for code, enabled in client.success(role_path, root)['Permission'].items() if enabled)
            if current != granted:
                raise ValueError('Role changed outside fixture')
            membership = [row for row in client.success(members_path, root)['list'] if row['user_id'] == member['id']]
            if not original and (len(membership) != 1 or membership[0]['role'] != 'viewer'):
                raise ValueError('Membership changed outside fixture')
            client.success(role_path, root, method='PUT', body={'data': {'permissions': before}})
            if not original:
                client.success(members_path + f"/{member['id']}/remove", root, method='POST', body={})
            final = sorted(code for code, enabled in client.success(role_path, root)['Permission'].items() if enabled)
            remaining = [row for row in client.success(members_path, root)['list'] if row['user_id'] == member['id']]
            if final != before or remaining != original:
                raise ValueError('Restoration mismatch')
            prepared = False
            print(json.dumps({'role_restored': True, 'membership_restored': True}), flush=True)
        elif action == 'exit':
            if prepared:
                raise ValueError('Restore before exit')
            return
        else:
            raise ValueError('Unknown action')

if __name__ == '__main__':
    main()
