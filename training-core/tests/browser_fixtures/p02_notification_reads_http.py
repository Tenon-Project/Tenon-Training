"""P02 通知偏好读取的 HTTP 验收：角色可见性、非法载荷拒绝与恢复值校验。"""
from p15_access_http import login, request


def main():
    """执行通知偏好 API 的读取、校验拒绝与越权拒绝验收。"""
    own = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    foreign = 'bc9254f3-f73e-4890-9676-833aaf23539c'
    tokens = {name: login('codex_uiux_p13_' + suffix + '_1005')[0] for name, suffix in [('admin', 'export'), ('member', 'member'), ('noperm', 'noperm')]}
    path = lambda project: '/api/plugins/training-core/projects/' + project + '/notifications/preferences'
    for role, project, expected in [('admin', foreign, 200), ('member', own, 200), ('member', foreign, 403), ('noperm', own, 403)]:
        status, envelope = request(path(project), tokens[role])
        assert status == expected, (role, status)
        assert envelope['status'] == (1 if status == 200 else 0)
        print('read', role, status)
    status, before = request(path(own), tokens['member'])
    assert status == 200
    for body in [{'enabled': 'yes'}, {'channels': ['email']}, {'rate_limit_seconds': 59}, {'quiet_hours': {'start': '25:00'}}, {'quiet_hours': {'timezone': 'UTC'}}, {'user_id': 1}]:
        status, envelope = request(path(own), tokens['member'], method='POST', body=body)
        assert status == 400 and envelope['status'] == 0, (body, status)
        print('invalid preference', next(iter(body)), status)
    status, after = request(path(own), tokens['member'])
    assert status == 200 and before['data'] == after['data']
    for role, project in [('member', foreign), ('noperm', own)]:
        status, envelope = request(path(project), tokens[role], method='POST', body={'enabled': True})
        assert status == 403 and envelope['status'] == 0
        print('denied write', role, status)
    status, actual = request(path(foreign), tokens['admin'])
    assert status == 200 and actual['data']['rate_limit_seconds'] == 300
    print('browser save restored', actual['data']['rate_limit_seconds'])


if __name__ == '__main__':
    main()
