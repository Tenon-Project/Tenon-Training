"""P02 Webhook 的 HTTP 验收：权限矩阵、幂等键语义与临时夹具清理。"""
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from p15_access_http import BASE, login, request


def keyed_post(path, token, body, key):
    """发起带 Idempotency-Key 的 POST 请求，返回 (状态码, 响应体)。"""
    req = Request(BASE + path, method='POST', data=json.dumps(body).encode(), headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'Idempotency-Key': key})
    try:
        with urlopen(req, timeout=45) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


def main():
    """执行 Webhook 读取权限、幂等创建、载荷校验拒绝与清理验收。"""
    project = 'bc9254f3-f73e-4890-9676-833aaf23539c'
    own = 'a932d74e-9376-4aba-8e59-7d6eccf14f89'
    base = '/api/plugins/training-core/projects/' + project + '/notifications/webhooks'
    tokens = {name: login('codex_uiux_p13_' + suffix + '_1005')[0] for name, suffix in [('admin', 'export'), ('member', 'member'), ('noperm', 'noperm')]}
    for role, path in [('admin', base), ('member', base), ('member', '/api/plugins/training-core/projects/' + own + '/notifications/webhooks'), ('noperm', base)]:
        status, envelope = request(path, tokens[role])
        assert status == (200 if role == 'admin' else 403)
        print('read', role, status)
    status, before = request(base, tokens['admin'])
    assert status == 200
    body = {'name': 'Training event delivery fixture', 'url': 'https://8.8.8.8/training-uiux-idempotency-check', 'enabled': False, 'events': ['job.failed']}
    status, created = keyed_post(base + '/create', tokens['admin'], body, 'p02-webhook-http-check-20261011')
    assert status == 201 and created['status'] == 1, (status, created.get('code'))
    id = created['data']['id']
    try:
        status, repeated = keyed_post(base + '/create', tokens['admin'], body, 'p02-webhook-http-check-20261011')
        assert status == 201 and repeated['data']['id'] == id
        status, conflict = keyed_post(base + '/create', tokens['admin'], {**body, 'name': 'Changed intent'}, 'p02-webhook-http-check-20261011')
        assert status == 409 and conflict['status'] == 0
        print('create repeated', 201, 'changed payload', 409)
        for role in ('member', 'noperm'):
            for suffix, payload in [('/create', body), ('/' + id + '/update', {'enabled': True}), ('/' + id + '/delete', {})]:
                status, envelope = request(base + suffix, tokens[role], method='POST', body=payload)
                assert status == 403 and envelope['status'] == 0
            print('denied writes', role, 403)
        for invalid in [{'name': '', 'url': body['url']}, {**body, 'unexpected': True}, {**body, 'enabled': 'yes'}, {**body, 'events': ['unknown']}, {**body, 'url': 'https://127.0.0.1/hook'}]:
            status, envelope = request(base + '/create', tokens['admin'], method='POST', body=invalid)
            assert status == 400 and envelope['status'] == 0
        print('invalid payloads', 400)
        status, updated = request(base + '/' + id + '/update', tokens['admin'], method='POST', body={'enabled': False})
        assert status == 200 and updated['data']['enabled'] is False
    finally:
        status, removed = request(base + '/' + id + '/delete', tokens['admin'], method='POST', body={})
        assert status == 200 and removed['data']['webhook_id'] == id
    status, after = request(base, tokens['admin'])
    assert status == 200 and sorted(item['id'] for item in before['data']['list']) == sorted(item['id'] for item in after['data']['list'])
    print('owned temporary fixture removed; original records preserved')
    records = [item for item in after['data']['list'] if item['url'].startswith('https://8.8.8.8/training-uiux-validation/')]
    assert len(records) == 1 and records[0]['enabled'] is False
    print('browser fixture', records[0]['id'], 'disabled', records[0]['failure_count'])


if __name__ == '__main__':
    main()
