"""P02 资源池绑定的 HTTP 验收：权限矩阵、非法 slug 拒绝与解绑幂等。"""
from p15_access_http import login, request


def main():
    """执行资源池选项读取、绑定校验与解绑幂等的验收。"""
    own = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    project = 'bc9254f3-f73e-4890-9676-833aaf23539c'
    tokens = {name: login('codex_uiux_p13_' + suffix + '_1005')[0] for name, suffix in [('admin', 'export'), ('member', 'member'), ('noperm', 'noperm')]}
    path = lambda value: '/api/plugins/training-core/projects/' + value
    for role, value, expected in [('admin', project, 200), ('member', own, 403), ('member', project, 403), ('noperm', own, 403)]:
        status, envelope = request(path(value) + '/resource-pool-options', tokens[role])
        assert status == expected and envelope['status'] == (1 if expected == 200 else 0), (role, status)
        if status == 200:
            assert envelope['data']['list'] == []
        print('options', role, expected)
    status, before = request(path(project), tokens['admin'])
    assert status == 200 and before['data']['default_resource_pool'] is None
    for body in [{}, {'slug': 5}, {'slug': ''}, {'slug': '../pool'}, {'slug': None, 'project_id': own}]:
        status, envelope = request(path(project) + '/resource-pool', tokens['admin'], method='POST', body=body)
        assert status == 400 and envelope['status'] == 0, (body, status)
        print('invalid binding', status)
    status, envelope = request(path(project) + '/resource-pool', tokens['admin'], method='POST', body={'slug': 'uiux-unavailable-pool'})
    assert status == 404 and envelope['status'] == 0
    print('missing pool', status)
    for role, value in [('member', own), ('member', project), ('noperm', own)]:
        status, envelope = request(path(value) + '/resource-pool', tokens[role], method='POST', body={'slug': None})
        assert status == 403 and envelope['status'] == 0
        print('denied binding', role, status)
    for _ in range(2):
        status, envelope = request(path(project) + '/resource-pool', tokens['admin'], method='POST', body={'slug': None})
        assert status == 200 and envelope['data']['default_resource_pool'] is None
    status, after = request(path(project), tokens['admin'])
    assert status == 200 and before['data'] == after['data']
    print('repeat unset binding', 200, 'project unchanged')


if __name__ == '__main__':
    main()
