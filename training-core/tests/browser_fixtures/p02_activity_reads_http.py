"""通过公共 HTTP 接口验证项目活动读取与身份边界。"""
from __future__ import annotations

import json

import p15_access_http as client

PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
MEMBER_PROJECT = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
ABSENT_PROJECT = 'f0050000-0000-4000-8000-ffffffffffff'


def main() -> None:
    """只执行登录与读取，验证统一响应及项目归属，不修改权限或业务记录。"""
    root, _ = client.login('codex_uiux_p13_export_1005')
    member, _ = client.login('codex_uiux_p13_member_1005')
    denied, _ = client.login('codex_uiux_p13_noperm_1005')
    base = f'/api/plugins/training-core/projects/{PROJECT}'
    cases = [
        ('admin-experiments', root, base + '/experiments', 200),
        ('admin-jobs', root, f'/api/plugins/training-core/jobs?project_id={PROJECT}', 200),
        ('admin-jobs-repeat', root, f'/api/plugins/training-core/jobs?project_id={PROJECT}', 200),
        ('admin-invalid-page', root, f'/api/plugins/training-core/jobs?project_id={PROJECT}&page=bad', 400),
        ('admin-unknown-query', root, f'/api/plugins/training-core/jobs?project_id={PROJECT}&unknown=true', 400),
        ('admin-invalid-state', root, f'/api/plugins/training-core/jobs?project_id={PROJECT}&state=future', 400),
        ('admin-missing-project', root, f'/api/plugins/training-core/projects/{ABSENT_PROJECT}', 404),
        ('member-own-experiments', member, f'/api/plugins/training-core/projects/{MEMBER_PROJECT}/experiments', 200),
        ('member-foreign-experiments', member, base + '/experiments', 403),
        ('member-jobs-without-permission', member, f'/api/plugins/training-core/jobs?project_id={MEMBER_PROJECT}', 403),
        ('noperm-project', denied, base, 403),
        ('noperm-experiments', denied, base + '/experiments', 403),
    ]
    results: list[dict[str, str | int]] = []
    for name, token, path, expected in cases:
        status, response = client.request(path, token)
        if status != expected or (response.get('status') == 1) != (expected == 200):
            raise ValueError(f'{name}: HTTP {status}, {response.get("code", "")}')
        rows = response.get('data', {}).get('list', []) if expected == 200 else []
        if name.startswith('admin-') and expected == 200 and (len(rows) != 8 or any(row['project_id'].replace('-', '') != PROJECT.replace('-', '') for row in rows)):
            raise ValueError(f'{name}: project activity mismatch')
        results.append({'case': name, 'status': status, 'code': response.get('code') or '', 'rows': len(rows)})
    print(json.dumps({'read_only': True, 'results': results}, ensure_ascii=False))


if __name__ == '__main__':
    main()
