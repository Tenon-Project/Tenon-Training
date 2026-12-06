from p15_access_http import login, request


def main():
    tokens = {name: login('codex_uiux_p13_' + suffix + '_1005')[0] for name, suffix in [('admin', 'export'), ('member', 'member'), ('noperm', 'noperm')]}
    own = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    foreign = 'bc9254f3-f73e-4890-9676-833aaf23539c'
    cases = [
        ('repositories', lambda project: '/api/plugins/training-core/code-repositories?project_id=' + project),
        ('snapshots', lambda project: '/api/plugins/training-core/code-snapshots?project_id=' + project),
        ('members', lambda project: '/api/plugins/training-core/projects/' + project + '/members'),
    ]
    for name, path in cases:
        for role, project, expected in [('admin', foreign, 200), ('member', own, 200), ('member', foreign, 403), ('noperm', own, 403)]:
            status, envelope = request(path(project), tokens[role])
            assert status == expected, (name, role, status)
            assert envelope.get('status') == (1 if expected == 200 else 0), (name, role, envelope.get('status'))
            if status == 200:
                assert isinstance(envelope['data']['list'], list)
            print(name, role, 'own' if project == own else 'foreign', status)
    status, envelope = request(cases[1][1](foreign), tokens['admin'])
    assert status == 200 and len(envelope['data']['list']) == 1
    print('repeat snapshots', status)


if __name__ == '__main__':
    main()
