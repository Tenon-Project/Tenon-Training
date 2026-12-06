"""对既有代码验收资源执行真实 HTTP 只读及拒绝写入验证。"""
from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile


BASE = 'http://127.0.0.1:8000'
PROJECT = 'bc9254f3-f73e-4890-9676-833aaf23539c'
GIT_SNAPSHOT = '6283c630-a574-465c-a9f3-9026ff81d6bf'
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
        return error.code, json.load(error)


def main() -> None:
    """核对真实身份、提交摘要、图片原字节及错误边界。"""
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
    cases = [
        ('admin-list', tokens['admin'], snapshots_path, 200, None),
        ('reader-list', tokens['reader'], snapshots_path, 200, None),
        ('reader-image', tokens['reader'], image_path, 200, None),
        ('reader-image-repeat', tokens['reader'], image_path, 200, None),
        ('anonymous-list', '', snapshots_path, 403, None),
        ('unknown-query', tokens['reader'], snapshots_path + '&unknown=1', 400, None),
        ('duplicate-project', tokens['reader'], snapshots_path + '&project_id=' + PROJECT, 400, None),
        ('missing-project', tokens['reader'], '/api/plugins/training-core/code-snapshots', 400, None),
        ('unknown-file', tokens['reader'], image_path.replace('assets%2Fsample.png', 'missing.txt'), 404, None),
        ('traversal', tokens['reader'], image_path.replace('assets%2Fsample.png', '..%2Fsecret'), 400, None),
        ('foreign-project', tokens['reader'], snapshots_path.replace(PROJECT, '99b663df-c977-4f4f-b828-744dbfd2824c'), 403, None),
        ('reader-create-denied', tokens['reader'], '/api/plugins/training-core/code-uploads', 403,
         {'project_id': PROJECT, 'source_filename': 'denied.zip', 'size_bytes': 1}),
    ]
    with ZipFile(Path(__file__).parent / 'p06_upload' / '图像预览样例.zip') as archive:
        expected_image = archive.read('assets/sample.png')
    for name, token, path, expected_status, body in cases:
        status, envelope = request(path, token, body=body)
        assert status == expected_status, (name, status, envelope.get('code'))
        if status == 200:
            assert envelope['status'] == 1
            data = envelope['data']
            if name.endswith('list'):
                snapshot = next(row for row in data['list'] if row['id'] == GIT_SNAPSHOT)
                assert snapshot['commit_author'] == 'The Octocat'
                assert snapshot['commit_subject'] == 'Merge pull request #6 from Spaceghost/patch-1'
                assert snapshot['commit_sha'].startswith('7fd1a60b')
                assert snapshot['committed_at'] is not None
            if name.startswith('reader-image'):
                preview = data['preview']
                assert preview['kind'] == 'image' and preview['mime_type'] == 'image/png'
                assert base64.b64decode(preview['content'], validate=True) == expected_image
        results.append({'case': name, 'http': status, 'code': envelope.get('code'), 'passed': True})
    print(json.dumps({'results': results}, ensure_ascii=False))


if __name__ == '__main__':
    main()
