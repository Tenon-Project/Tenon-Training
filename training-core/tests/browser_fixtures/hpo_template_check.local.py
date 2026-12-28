"""本地真实 HTTP HPO 模板拒绝验收，不创建业务夹具。"""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

accounts = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']
origin = 'http://127.0.0.1:8001'
project = 'bc9254f3-f73e-4890-9676-833aaf23539c'
base = f'/api/plugins/training-core/projects/{project}/hpo-studies'


def request(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request(origin + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
                  data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        return exc.code, json.load(exc)


tokens = {}
for role in ('admin', 'noperm'):
    account = accounts[role]
    status, data = request('/api/auth/login', body={'username': account['username'], 'password': account['password'], 'device_name': 'HPO模板契约验收'})
    assert status == 200 and data['status'] == 1
    tokens[role] = data['data']['access']
status, before = request(base, tokens['admin'])
assert status == 200
results = []
for name, role, template, expected in (
    ('unknown-template', 'admin', {'entrypoint': 'train.py', 'ignored': True}, 400),
    ('unknown-template-repeat', 'admin', {'entrypoint': 'train.py', 'ignored': True}, 400),
    ('unknown-gpu', 'admin', {'gpu_request': {'count': 1, 'model': 'unused'}}, 400),
    ('invalid-priority', 'admin', {'priority': 1.5}, 400),
    ('no-permission', 'noperm', {'entrypoint': 'train.py'}, 403),
):
    status, data = request(base + '/create', tokens[role], {
        'experiment_id': '9d8af9d3-f466-476b-bfac-8ecc3dae9e62', 'name': 'uiux-hpo-rejected-template',
        'search_space': {'lr': {'type': 'const', 'val': 0.1}}, 'job_template': template,
    })
    assert status == expected and data['status'] == 0, (name, status, data.get('code'))
    results.append({'case': name, 'http': status, 'code': data.get('code')})
status, after = request(base, tokens['admin'])
assert status == 200 and before['data'] == after['data']
print(json.dumps({'cases': results, 'studies_unchanged': True}))
