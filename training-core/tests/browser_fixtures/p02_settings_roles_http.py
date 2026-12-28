"""P02 设置类读取的角色权限 HTTP 验收：通知偏好与 Secrets 的可见性矩阵。"""
from __future__ import annotations

from p15_access_http import login, request

OWNED_PROJECT = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
OTHER_PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'


def main():
    """以三种角色请求通知偏好与 Secrets，断言权限矩阵符合预期。"""
    root, _ = login('codex_uiux_p13_export_1005')
    member, _ = login('codex_uiux_p13_member_1005')
    denied, _ = login('codex_uiux_p13_noperm_1005')
    base = '/api/plugins/training-core/projects/'
    cases = [
        ('admin-preferences', root, OTHER_PROJECT, '/notifications/preferences', 200),
        ('member-preferences', member, OWNED_PROJECT, '/notifications/preferences', 200),
        ('member-foreign-preferences', member, OTHER_PROJECT, '/notifications/preferences', 403),
        ('denied-preferences', denied, OWNED_PROJECT, '/notifications/preferences', 403),
        ('admin-secrets', root, OTHER_PROJECT, '/secrets', 200),
        ('member-secrets', member, OWNED_PROJECT, '/secrets', 403),
        ('denied-secrets', denied, OTHER_PROJECT, '/secrets', 403),
    ]
    for name, token, project, suffix, expected in cases:
        status, response = request(base + project + suffix, token)
        assert status == expected, (name, status)
        assert response['status'] == (1 if status == 200 else 0), name
        if name == 'member-preferences':
            assert response['data']['rate_limit_seconds'] == 300
        print(name, status)


if __name__ == '__main__':
    main()
