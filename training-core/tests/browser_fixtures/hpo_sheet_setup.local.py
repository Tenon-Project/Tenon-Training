"""创建仅供容器验收的HPO草稿，不启动控制器。"""
import json
from pathlib import Path
from urllib.request import Request, urlopen

account = json.loads(Path(__file__).with_name('p14_actions_accounts.json.local').read_text())['accounts']['admin']
origin = 'http://127.0.0.1:8001'
def post(path, body, token=''):
    """向本地 Panel 发起 JSON POST 请求，返回 (状态码, 响应体)。"""
    request = Request(origin + path, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer '+token}, data=json.dumps(body).encode())
    with urlopen(request, timeout=20) as response:
        return response.status, json.load(response)
status, auth = post('/api/auth/login', {'username': account['username'], 'password': account['password'], 'device_name': 'HPO详情容器验收'})
assert status == 200
status, data = post('/api/plugins/training-core/projects/bc9254f3-f73e-4890-9676-833aaf23539c/hpo-studies/create', {
    'experiment_id': '9d8af9d3-f466-476b-bfac-8ecc3dae9e62',
    'name': 'UI验收-P15-详情容器-1013-道路巡检夜间高速公路裂缝与坑洼识别模型学习率和优化器对比-LongDatasetNameLongDatasetNameLongDatasetNameLongDatasetName',
    'search_space': {'learning_rate': {'type': 'double', 'minval': 0.0001, 'maxval': 0.1}, 'optimizer': {'type': 'categorical', 'vals': ['adam', 'sgd']}},
    'job_template': {'entrypoint': 'python train.py', 'gpu_request': {'count': 1, 'kind': 'gpu'}},
}, auth['data']['access'])
assert status == 201 and data['status'] == 1
print(json.dumps({'id':data['data']['id'], 'state':data['data']['state']}))
