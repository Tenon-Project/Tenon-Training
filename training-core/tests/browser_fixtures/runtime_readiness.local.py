"""运行就绪只读检查：以 admin 身份请求集群容量与 GPU 池接口并落盘结果。"""
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "manage.py").is_file())
ACCOUNT = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']['admin']

def call(path, token='', body=None):
    """向本地 Panel 发起 JSON API 请求，返回 (状态码, 响应体)。"""
    req = Request('http://127.0.0.1:8001' + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urlopen(req, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)

status, data = call('/api/auth/login', body={'username': ACCOUNT['username'], 'password': ACCOUNT['password'], 'device_name': 'Training运行就绪只读检查'})
assert status == 200 and data['status'] == 1
token = data['data']['access']
results = []
for path in ('/api/plugins/training-core/cluster-capacity', '/api/plugins/training-core/gpu-pools/capacity', '/api/plugins/training-core/gpu-pools'):
    status, data = call(path, token)
    results.append({'route': path, 'http': status, 'status': data.get('status'), 'code': data.get('code'), 'data': data.get('data')})
output = ROOT / 'artifacts/training-uiux-browser/2026-10-14-runtime-readiness'
output.mkdir(parents=True, exist_ok=True)
(output / 'capacity.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
print(json.dumps(results, ensure_ascii=False))
