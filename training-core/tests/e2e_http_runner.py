#!/usr/bin/env python3
"""针对 localhost:8100 运行中的 training-core 栈执行 HTTP 级 e2e 测试。

用法：
  docker compose -f docker-compose.training-e2e.yml up -d
  E2E_TOKEN=... E2E_PANEL_CONTAINER=... python3 plugins/training-core/tests/e2e_http_runner.py

在线 Panel 必须暴露主机可达的 S3 存储公共端点，并使用能够签发
AssumeRole STS 的非 root S3 存储服务账号。
"""
from __future__ import annotations
import json, os, sys, uuid, time
import urllib.request, urllib.parse

BASE = os.environ.get('E2E_BASE_URL', 'http://localhost:8100').rstrip('/')
PANEL_CONTAINER = os.environ.get('E2E_PANEL_CONTAINER', '').strip()


def _load_token() -> str:
    """从环境变量或令牌文件加载 E2E access token，缺失时退出。"""
    token = os.environ.get('E2E_TOKEN', '').strip()
    if token:
        return token
    token_path = os.environ.get('E2E_TOKEN_FILE', '/tmp/e2e_token.txt')
    try:
        with open(token_path, encoding='utf-8') as handle:
            token = handle.read().strip()
    except FileNotFoundError as exc:
        raise SystemExit(
            '缺少 E2E_TOKEN；或设置 E2E_TOKEN_FILE 指向 training-e2e access token 文件'
        ) from exc
    if not token:
        raise SystemExit(f'E2E token 文件为空: {token_path}')
    return token


TOKEN = _load_token()
if not PANEL_CONTAINER:
    raise SystemExit('缺少 E2E_PANEL_CONTAINER；请提供 training-e2e Panel 容器名')
HEADERS = {'Authorization': f'Bearer {TOKEN}', 'Content-Type': 'application/json'}


def req(method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
    """向 E2E 栈发起 HTTP 请求，返回 (状态码, 响应体)；非 JSON 响应包装为 _raw。"""
    url = f'{BASE}{path}'
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    request_headers = {**HEADERS, **dict(headers or {})}
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            txt = resp.read().decode('utf-8')
            try: return resp.status, json.loads(txt) if txt else {}
            except json.JSONDecodeError: return resp.status, {'_raw': txt}
    except urllib.error.HTTPError as e:
        txt = e.read().decode('utf-8')
        try: return e.code, json.loads(txt) if txt else {}
        except json.JSONDecodeError: return e.code, {'_raw': txt}


def unwrap(body: dict) -> dict:
    """API 包装: {status, message, data}; 提取 data 字段。"""
    if isinstance(body, dict) and 'data' in body and 'status' in body:
        return body.get('data') or {}
    return body


passed, failed = 0, 0
def assert_eq(a, b, label):
    """比较实际与期望值并累计通过/失败计数。"""
    global passed, failed
    if a == b:
        print(f'  ✓ {label}')
        passed += 1
    else:
        print(f'  ✗ {label}: expected={b!r} actual={a!r}')
        failed += 1


def step(title):
    """打印测试阶段分隔标题。"""
    print(f'\n=== {title} ===')


step('E1: 项目生命周期')
status, body = req('POST', '/api/plugins/training-core/projects/create',
                   {'name': f'e2e-{uuid.uuid4().hex[:6]}', 'pool_total_gpu_hours': '100'})
assert_eq(status, 201, '创建项目')
proj = unwrap(body)
PROJECT_ID = proj.get('id')
print(f'    project_id={PROJECT_ID}')

status, body = req('GET', '/api/plugins/training-core/projects')
assert_eq(status, 200, '列出项目')
items = unwrap(body).get('list', [])
assert_eq(any(p['id'] == PROJECT_ID for p in items), True, '项目在列表中')

status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}')
assert_eq(status, 200, '项目详情')

step('E2: 成员管理 (B4+B5)')
# 创建第二个用户用于添加为成员
import urllib.request
ADD_USER_SCRIPT = '''
from src.apps.user_manager.models import User
from src.util.passwordUtils import encrypt_password
h, s = encrypt_password('test123')
u, _ = User.objects.get_or_create(userName='member1', defaults={'realName':'M1'})
u.password=h; u.passwordSalt=s; u.disable=False; u.save()
print(u.id)
'''
# 通过 docker exec 创建（HTTP API 创建用户需要更复杂的 admin 权限链）。
# 容器名必须由显式 E2E_PANEL_CONTAINER 提供，避免误连宿主或不存在的固定容器。
import subprocess
result = subprocess.run(['docker', 'exec', PANEL_CONTAINER, 'python', 'manage.py', 'shell', '-c', ADD_USER_SCRIPT],
                        capture_output=True, text=True, timeout=30)
if result.returncode != 0:
    detail = (result.stderr or result.stdout or '').strip()[-1_000:]
    raise SystemExit(
        f'E2E_PANEL_CONTAINER 执行用户创建失败 (exit={result.returncode}): {detail}'
    )
lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
if not lines or not lines[-1].isdigit():
    raise SystemExit(
        f'E2E_PANEL_CONTAINER 用户创建输出无效: {result.stdout.strip()[-1_000:]}'
    )
member_uid = int(lines[-1])
print(f'    member_uid={member_uid}')

status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/members/add',
                   {'user_id': member_uid, 'role': 'developer'})
assert_eq(status, 201, '添加成员')

status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}/members')
assert_eq(status, 200, '列出成员 (B4)')
members = unwrap(body).get('list', [])
assert_eq(len(members) >= 2, True, f'成员数 >=2 (实际 {len(members)})')
m_by_uid = {m['user_id']: m['role'] for m in members}
assert_eq(m_by_uid.get(member_uid), 'developer', '新成员角色 = developer')

status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/members/{member_uid}/update-role',
                   {'role': 'admin'})
assert_eq(status, 200, '更新角色 (B5)')
result = unwrap(body)
assert_eq(result.get('role'), 'admin', '新角色 = admin')

status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/members/{member_uid}/remove')
assert_eq(status, 200, '移除成员')

step('E3: 环境预设 (B2)')
status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/env-presets/create',
                   {'name': 'preset-docker', 'kind': 'docker', 'spec_json': {'image': 'pytorch/pytorch:2.0'}},
                   {'Idempotency-Key': f'e2e-env-preset-{uuid.uuid4()}'})
assert_eq(status, 201, '创建 docker 预设')
preset = unwrap(body)
PRESET_ID = preset.get('preset_id')
print(f'    preset_id={PRESET_ID}')

# 追加一个版本
status, body = req('POST', f'/api/plugins/training-core/env-presets/{PRESET_ID}/versions/create',
                   {'kind': 'docker', 'spec_json': {'image': 'pytorch/pytorch:2.1'}},
                   {'Idempotency-Key': f'e2e-env-version-{uuid.uuid4()}'})
assert_eq(status, 201, '追加新版本')

# 列出版本（B2 新增 API）
status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}/env-presets/{PRESET_ID}/versions')
assert_eq(status, 200, '列出版本 (B2)')
vers = unwrap(body).get('list', [])
assert_eq(len(vers), 2, '版本数 == 2')

step('E4: 数据集 + Web 直传 (B1+B3)')
status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/create',
                   {'name': 'ds-1', 'version': 'v1', 'content_hash': 'a' * 64})
assert_eq(status, 201, '创建数据集')
v1 = unwrap(body)
DATASET_ID = v1.get('dataset_id')
print(f'    dataset_id={DATASET_ID}')

# 列出版本（B1 新增 API）
status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions')
assert_eq(status, 200, '列出数据集版本 (B1)')
vers = unwrap(body).get('list', [])
assert_eq(len(vers), 1, '版本数 == 1')

# 三种上传方式准备凭证：SFTP 返回临时账号，Git 返回短期推送 Token，均不返回 S3 凭据。
status, body = req('POST',
                   f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions/prepare-upload',
                   {'version': 'v-sftp', 'upload_type': 'sftp', 'file_name': 'data.tar.gz'})
assert_eq(status, 200, 'prepare-upload [sftp] (B3)')
sftp_info = unwrap(body)
assert_eq(sftp_info.get('upload_type'), 'sftp', 'SFTP upload_type')
assert_eq(bool(sftp_info.get('host') and sftp_info.get('username') and sftp_info.get('password')), True, 'SFTP 返回临时账号')
assert_eq('s3' in sftp_info, False, 'SFTP 不返回 S3 凭据')

status, body = req('POST',
                   f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions/prepare-upload',
                   {'version': 'v-git', 'upload_type': 'git'})
assert_eq(status, 200, 'prepare-upload [git] (B3)')
git_info = unwrap(body)
assert_eq(git_info.get('upload_type'), 'git', 'Git upload_type')
assert_eq(git_info.get('upload_mode'), 'git_push', 'Git upload_mode')
assert_eq(git_info.get('credential_type'), 'git_push_token', 'Git credential_type')
assert_eq(bool(git_info.get('git_push_url')), True, 'Git 返回 git_push_url')
assert_eq(bool(git_info.get('token')), True, 'Git 返回 token')
for forbidden in ('s3', 'endpoint', 'bucket', 'access_key', 'secret_key', 'session_token', 's3_uri'):
    assert_eq(forbidden in git_info, False, f'Git 不返回 {forbidden}')

# Web 上传完整链路：拿到 presigned URL → PUT 到 S3存储 → commit
step('E4.1: Web 真实上传到 S3存储')
status, body = req('POST',
                   f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions/prepare-upload',
                   {'version': 'v-web-real', 'upload_type': 'web', 'file_name': 'real.bin'})
assert_eq(status, 200, 'prepare web upload')
ticket = unwrap(body)
presigned = ticket.get('presigned_put_url')
object_key = ticket.get('object_key')
assert_eq(bool(presigned), True, '获得 presigned URL')

# SigV4 会签署 Host；Panel 必须生成主机可达 URL，测试不得改写 origin。
presigned_parts = urllib.parse.urlsplit(presigned)
if presigned_parts.scheme not in {'http', 'https'} or not presigned_parts.netloc:
    raise SystemExit('Panel 返回的 presigned_put_url 不是有效 HTTP(S) URL')
external_url = presigned
TEST_DATA = b'hello-from-e2e-test-' + uuid.uuid4().hex.encode()
put_req = urllib.request.Request(external_url, data=TEST_DATA, method='PUT',
                                 headers={'Content-Type': 'application/octet-stream'})
try:
    with urllib.request.urlopen(put_req, timeout=10) as resp:
        assert_eq(resp.status in (200, 204), True, f'S3存储 PUT 成功 (status={resp.status})')
except Exception as e:
    print(f'  ✗ S3存储 PUT 失败: {e}')
    failed += 1

# commit-upload（流量已直传 S3存储）
status, body = req('POST',
                   f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions/commit-upload',
                   {'version': 'v-web-real', 'upload_type': 'web', 'manifest_object_key': object_key,
                    'total_size_bytes': len(TEST_DATA)})
assert_eq(status, 201, 'commit-upload')
committed = unwrap(body)
assert_eq(committed.get('total_size_bytes'), len(TEST_DATA), 'size 匹配')

# 重新列版本，应该有 2 个
status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}/datasets/{DATASET_ID}/versions')
vers = unwrap(body).get('list', [])
assert_eq(len(vers), 2, '上传后版本数 == 2')

step('E5: 实验 + 任务提交')
status, body = req('POST', f'/api/plugins/training-core/projects/{PROJECT_ID}/experiments/create',
                   {'name': 'exp-1', 'description': 'e2e exp'},
                   {'Idempotency-Key': f'e2e-experiment-{uuid.uuid4()}'})
assert_eq(status, 201, '创建实验')
exp = unwrap(body)
EXP_ID = exp.get('id')

# 找一个 EnvPresetVersion ID
status, body = req('GET', f'/api/plugins/training-core/projects/{PROJECT_ID}/env-presets/{PRESET_ID}/versions')
versions = unwrap(body).get('list', [])
ENV_VERSION_ID = versions[0]['id']

# 提交训练任务（模拟 JobSubmit.vue 产生的 payload）
status, body = req('POST', f'/api/plugins/training-core/experiments/{EXP_ID}/jobs/submit',
                   {'entrypoint': 'train.py',
                    'env_preset_version_id': ENV_VERSION_ID,
                    'dataset_version_ids': [],
                    'gpu_request': {'count': 1, 'kind': 'gpu'},
                    'max_runtime_seconds': 60,
                    'priority': 0,
                    'args': [],
                    'env_vars': {},
                    'idempotency_key': f'e2e-job-{uuid.uuid4()}',
                    'repro_bundle': {'git_commit_sha': 'abc123', 'image_digest': 'sha256:0000', 'seed': 42}})
assert_eq(status, 201, '提交训练任务')
job = unwrap(body)
JOB_ID = job.get('job_id')
assert_eq(bool(JOB_ID), True, f'返回 job_id ({JOB_ID})')

status, body = req('POST', f'/api/plugins/training-core/jobs/{JOB_ID}/cancel')
assert_eq(status in (200, 201), True, '取消任务')

print(f'\n{"="*60}')
print(f'通过: {passed}, 失败: {failed}, 总计: {passed + failed}')
sys.exit(0 if failed == 0 else 1)
