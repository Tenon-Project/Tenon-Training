"""P15 公共 HTTP 验收客户端：登录、请求封装与临时授权/恢复的交互协议。

其他 p02/p03/p07/p08 等验收脚本复用本模块的 login/request/success。
main 以 stdin/stdout JSON 行协议驱动 prepare/restore/exit 三阶段：
prepare 临时授予 hpo.read 并采集权限矩阵快照，restore 还原角色与成员，
exit 直接退出。账号密码来自环境变量 TRAINING_UIUX_TEST_PASSWORD。
"""
from __future__ import annotations

import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = 'http://127.0.0.1:8000'
PROJECT = 'dde1cda7-428b-42fc-94c3-e3d3c2e3b5e9'
STUDY = '9f740683-472b-4ad1-80d7-c7b0e55373db'
PASSWORD = os.environ['TRAINING_UIUX_TEST_PASSWORD']


def request(path: str, token: str = '', *, body=None, method='GET'):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = Request(BASE + path, headers=headers, method=method, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=45) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def success(path: str, token: str = '', **options):
    """发起请求并要求成功（HTTP<400 且 status==1），否则抛 ValueError。"""
    status, envelope = request(path, token, **options)
    if status >= 400 or envelope.get('status') != 1:
        raise ValueError(f'{path}: HTTP {status}, {envelope.get("code", "")}')
    return envelope.get('data')


def login(name: str):
    """以指定账号登录，返回 (access_token, 用户信息)。"""
    value = success('/api/auth/login', body={'username': name, 'password': PASSWORD, 'device_name': 'Training UI 验收'}, method='POST')
    return value['access'], value['user']


def main():
    """执行临时授权 prepare/restore/exit 交互协议并输出权限矩阵快照。"""
    root, root_user = login('codex_uiux_p13_export_1005')
    member, member_user = login('codex_uiux_p13_member_1005')
    noperm, _ = login('codex_uiux_p13_noperm_1005')
    role_id = member_user['roleId']
    role_path = f'/api/permissions/roles/{role_id}'
    role = success(role_path, root)
    before = sorted(code for code, value in role['Permission'].items() if value)
    granted = sorted(set(before) | {'plugin.training-core.hpo.read'})
    members = success(f'/api/plugins/training-core/projects/{PROJECT}/members', root)['list']
    existed = any(value['user_id'] == member_user['id'] for value in members)
    print(json.dumps({'authenticated': True, 'role': role_id, 'before': before, 'member_id': member_user['id'], 'membership_existed': existed}), flush=True)
    for line in sys.stdin:
        command = json.loads(line)
        try:
            if command['action'] == 'prepare':
                success(role_path, root, method='PUT', body={'data': {'permissions': granted}})
                if not existed:
                    success(f'/api/plugins/training-core/projects/{PROJECT}/members/add', root, method='POST', body={'user_id': member_user['id'], 'role': 'viewer'})
                results = []
                base = f'/api/plugins/training-core/projects/{PROJECT}/hpo-studies'
                cases = [('admin-list', root, base, 200), ('member-list', member, base, 200), ('member-detail', member, base + '/' + STUDY, 200),
                    ('noperm-list', noperm, base, 403), ('member-foreign-project', member, '/api/plugins/training-core/projects/99b663df-c977-4f4f-b828-744dbfd2824c/hpo-studies', 403),
                    ('member-foreign-resource', member, '/api/plugins/training-core/projects/a932d74e-9376-4aba-8e59-7d6eccf14f89/hpo-studies/' + STUDY, 404)]
                for name, token, path, expected in cases:
                    status, envelope = request(path, token)
                    if status != expected:
                        raise ValueError(f'{name}: HTTP {status}')
                    results.append({'case': name, 'status': status, 'envelope_status': envelope.get('status'), 'code': envelope.get('code')})
                for action in ['start', 'pause', 'cancel']:
                    status, envelope = request(base + '/' + STUDY + '/' + action, member, method='POST', body={})
                    if status != 403:
                        raise ValueError(f'member {action}: HTTP {status}')
                    results.append({'case': 'member-' + action, 'status': status, 'code': envelope.get('code')})
                print(json.dumps({'prepared': True, 'results': results}), flush=True)
            elif command['action'] == 'restore':
                current = success(role_path, root)['Permission']
                if {code for code, value in current.items() if value} != set(granted):
                    raise ValueError('Role changed outside this fixture')
                success(role_path, root, method='PUT', body={'data': {'permissions': before}})
                if not existed:
                    success(f'/api/plugins/training-core/projects/{PROJECT}/members/{member_user["id"]}/remove', root, method='POST', body={})
                print(json.dumps({'role_restored': True, 'membership_restored': True}), flush=True)
            elif command['action'] == 'exit':
                return
            else:
                raise ValueError('Unknown fixture action')
        except Exception as error:
            print(json.dumps({'error': str(error)}), flush=True)


if __name__ == '__main__':
    main()
