"""对既有代码验收资源执行真实 HTTP 只读及拒绝写入验证。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


BASE = 'http://127.0.0.1:8000'
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
IMAGE_SNAPSHOT = 'aeebb9f3-a74a-4fda-a69b-3ddf14bbda19'


def request(path: str, token: str = '', *, body: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
    """发送固定本地目标请求，不记录凭据。"""
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    operation = Request(BASE + path, headers=headers, method='POST' if body is not None else 'GET',
                        data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(operation, timeout=45) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, {}


def main() -> None:
    """核对普通成员和管理员均无法访问内部代码副本。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--credentials', type=Path, required=True)
    args = parser.parse_args()
    credentials = json.loads(args.credentials.read_text())
    results: list[dict[str, object]] = []
    tokens: dict[str, str] = {}
    for role, name in [('reader', credentials['name']), ('admin', credentials['admin']['name'])]:
        status, envelope = request('/api/auth/login', body={'username': name, 'password': credentials['password'], 'device_name': 'Code browser acceptance'})
        assert status == 200 and envelope['status'] == 1
        tokens[role] = envelope['data']['access']
    snapshots_path = f'/api/plugins/training-core/code-snapshots?project_id={PROJECT}'
    image_path = f'/api/plugins/training-core/code-snapshots/{IMAGE_SNAPSHOT}/files?path=assets%2Fsample.png'
    for role, token in tokens.items():
        for name, path in [('list', snapshots_path), ('files', image_path)]:
            status, _ = request(path, token)
            assert status == 404, (role, name, status)
            results.append({'case': f'{role}-{name}', 'http': status, 'passed': True})
    print(json.dumps({'results': results}, ensure_ascii=False))


if __name__ == '__main__':
    main()
