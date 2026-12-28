"""P07 环境预设动作权限的交互式 HTTP 验收：临时授予 env.read 后恢复原授权。

以 stdin/stdout JSON 行协议驱动：prepare 授予权限（必要时加入项目），
restore 校验未被外部修改后还原角色与成员关系，exit 校验已还原后退出。
"""
from __future__ import annotations

import json
import sys

import p15_access_http as client

PROJECT = 'dde1cda7-428b-42fc-94c3-e3d3c2e3b5e9'
PERMISSION = 'plugin.training-core.env.read'


def main() -> None:
    """通过公共HTTP接口临时配置受控只读成员并恢复原授权。"""
    root, _ = client.login('codex_uiux_p13_export_1005')
    _member_token, member = client.login('codex_uiux_p13_member_1005')
    role_path = f"/api/permissions/roles/{member['roleId']}"
    role = client.success(role_path, root)
    before = sorted(code for code, enabled in role['Permission'].items() if enabled)
    granted = sorted(set(before) | {PERMISSION})
    members = client.success(f'/api/plugins/training-core/projects/{PROJECT}/members', root)['list']
    existed = any(row['user_id'] == member['id'] for row in members)
    prepared = False
    print(json.dumps({'role': member['roleId'], 'member_id': member['id'], 'before': before, 'membership_existed': existed}), flush=True)
    for line in sys.stdin:
        action = json.loads(line)['action']
        if action == 'prepare':
            root, _ = client.login('codex_uiux_p13_export_1005')
            client.success(role_path, root, method='PUT', body={'data': {'permissions': granted}})
            if not existed:
                client.success(f'/api/plugins/training-core/projects/{PROJECT}/members/add', root,
                               method='POST', body={'user_id': member['id'], 'role': 'viewer'})
            prepared = True
            print(json.dumps({'prepared': True}), flush=True)
        elif action == 'restore':
            root, _ = client.login('codex_uiux_p13_export_1005')
            current = client.success(role_path, root)['Permission']
            if sorted(code for code, enabled in current.items() if enabled) != granted:
                raise ValueError('Role changed outside this fixture; refusing overwrite')
            client.success(role_path, root, method='PUT', body={'data': {'permissions': before}})
            if not existed:
                client.success(f"/api/plugins/training-core/projects/{PROJECT}/members/{member['id']}/remove", root,
                               method='POST', body={})
            final = client.success(role_path, root)['Permission']
            if sorted(code for code, enabled in final.items() if enabled) != before:
                raise ValueError('Role restoration mismatch')
            prepared = False
            print(json.dumps({'role_restored': True, 'membership_restored': True}), flush=True)
        elif action == 'exit':
            if prepared:
                raise ValueError('Restore temporary authorization before exit')
            return
        else:
            raise ValueError('Unknown fixture action')


if __name__ == '__main__':
    main()
