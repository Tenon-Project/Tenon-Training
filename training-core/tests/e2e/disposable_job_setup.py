"""通过真实 API 准备独立 GPU 项目和不可变环境版本。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import re

from disposable_stack import private_write, read_state, network_for
from live_http import Account, ApiClient, record


def build_training_image(directory: Path, state: dict, remote: dict, *, suffix: str = '') -> str:
    """在远程测试机构建验收训练镜像并返回镜像引用。

    Args:
        directory: 验收栈状态目录（含 tls/ca.pem）。
        state: 验收栈状态字典。
        remote: 远程节点信息（含 host）。
        suffix: 可选镜像后缀，仅允许小写字母数字与连字符。

    Returns:
        构建出的镜像名称（含 owner 标签）。

    Raises:
        ValueError: 后缀非法时。
        subprocess.CalledProcessError: docker build 失败时。
    """
    if suffix and re.fullmatch(r'[a-z0-9-]{1,32}', suffix) is None:
        raise ValueError('验收镜像后缀非法')
    context = directory / ('training-image' + ('-' + suffix if suffix else ''))
    context.mkdir(mode=0o700, exist_ok=True)
    for name in ('gpu_smoke_training.py', 'Dockerfile.training-acceptance'):
        shutil.copyfile(Path(__file__).parent / name, context / name)
    shutil.copyfile(Path(__file__).parent / 'training_image/sitecustomize.py', context / 'sitecustomize.py')
    shutil.copyfile(directory / 'tls/ca.pem', context / 'ca.pem')
    image = 'tenon/training-acceptance:' + state['owner'] + ('-' + suffix if suffix else '')
    import os
    environment = {**os.environ, 'DOCKER_HOST': 'ssh://' + remote['host']}
    command = ['docker', 'build', '-f', str(context / 'Dockerfile.training-acceptance'), '-t', image]
    # 默认基础镜像只在内部构建机存在；其它机器用 TRAINING_E2E_BASE_IMAGE
    # 指向本地等价镜像（见 PASCAL_GPU.md），否则构建会直接 pull 失败。
    base_image = os.environ.get('TRAINING_E2E_BASE_IMAGE')
    if base_image:
        command.extend(['--build-arg', 'TRAINING_BASE=' + base_image])
    command.append(str(context))
    subprocess.run(command, env=environment, check=True, timeout=180)
    return image


def main() -> None:
    """命令行入口：构建镜像并经真实 API 建立 GPU 池、项目、实验与环境版本。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--host', required=True)
    parser.add_argument('--image-only', action='store_true')
    parser.add_argument('--image-suffix', default='')
    arguments = parser.parse_args()
    path = arguments.state.absolute()
    state = read_state(path)
    directory = path.parent
    if (directory / 'job.json').exists() and not arguments.image_only:
        raise RuntimeError('本轮任务环境已准备，禁止覆盖')
    remote = json.loads((directory / 'remote-node.json').read_text())
    if arguments.host != remote['host']:
        raise RuntimeError('GPU 测试机与本轮节点不一致')
    image = build_training_image(directory, state, remote, suffix=arguments.image_suffix)
    if not arguments.image_suffix:
        build_training_image(directory, state, remote, suffix='recovery')
    if arguments.image_only:
        return
    client = ApiClient(network_for(path).panel_url)
    try:
        account = Account.parse(json.loads((directory / 'accounts.json').read_text())['admin'])
        client.login(account)
        client.request('POST', f'/api/plugins/training-core/pools/users/{account.user_id}/update',
            body={'total_gpu_hours_per_month': '2', 'gpu_cards_limit': 1, 'training_concurrency_limit': 1}).success()
        project = record(client.request('POST', '/api/plugins/training-core/projects/create',
            body={'name': '独立GPU验收', 'slug': 'gpu-acceptance', 'pool_total_gpu_hours': '10'},
            headers={'Idempotency-Key': 'disposable-platform-project'}).success(201))
        project_id = project['id']
        node = json.loads((directory / 'node.json').read_text())
        pool_slug = 'acceptance-gpu'
        client.request('POST', '/api/plugins/training-core/gpu-pools/upsert', body={
            'slug': pool_slug, 'name': '验收GPU', 'node_uuids': [node['uuid']]}).success()
        client.request('POST', f'/api/plugins/training-core/projects/{project_id}/resource-pool',
            body={'slug': pool_slug}).success()
        experiment = record(client.request('POST', f'/api/plugins/training-core/projects/{project_id}/experiments/create',
            body={'name': '独立训练验收', 'description': ''},
            headers={'Idempotency-Key': 'disposable-platform-experiment'}).success(201))
        version = record(client.request('POST', f'/api/plugins/training-core/projects/{project_id}/env-presets/create',
            body={'name': 'YOLO GPU 验收', 'kind': 'docker', 'spec_json': {'docker_image': image,
                'memory_limit_bytes': 2 * 1024**3, 'cpu_limit_cores': 2, 'framework': 'ultralytics'}},
            headers={'Idempotency-Key': 'disposable-platform-environment'}).success(201))
        payload = {'env_preset_version_id': version['id'], 'gpu_request': {'count': 1, 'kind': 'gpu',
            'vendor': 'nvidia', 'min_memory_gb': 0}, 'max_runtime_seconds': 300, 'timeout_seconds': 300,
            'repro_bundle': {'seed': 0}, 'entrypoint': 'yolo', 'args': ['detect', 'train', 'model=yolov8n.yaml',
                'data=placeholder', 'imgsz=64', 'batch=1', 'epochs=1', 'device=0', 'amp=False', 'workers=0',
                'plots=False', 'val=False', 'pretrained=False', 'mosaic=0', 'mixup=0', 'project=${SM_WORKSPACE_ROOT}/checkpoints']}
        private_write(directory / 'job.json', json.dumps({'project_id': project_id, 'experiment_id': experiment['id'],
            'payload': payload, 'image': image}))
        print('GPU 资源池、项目绑定、实验和环境版本已通过真实 API 建立')
    finally:
        client.close()


if __name__ == '__main__':
    main()
