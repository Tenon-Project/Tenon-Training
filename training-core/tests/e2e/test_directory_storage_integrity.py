"""独立上传验收环境中，通过真实 API 和对象存储核验完整目录。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID

import pytest
from minio import Minio

from .disposable_stack import OWNER_LABEL, docker, read_state, network_for
from .live_http import Account, ApiClient, record

pytestmark = pytest.mark.e2e


def test_uploaded_directory_preserves_every_path_size_and_sha256():
    """验证目录上传后每个路径、大小与 SHA-256 与清单一致且对象可回读。"""
    configured = os.environ.get('TRAINING_DATASET_E2E_STATE')
    if not configured:
        pytest.skip('需要显式配置独立目录上传验收环境')
    assert os.environ.get('TRAINING_E2E_DISPOSABLE') == '1'
    state_path = Path(configured).absolute()
    state = read_state(state_path)
    assert docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}',
        state['owner'] + '-s3') == state['owner']
    project_id = str(UUID(os.environ['TRAINING_DATASET_E2E_PROJECT']))
    dataset_id = str(UUID(os.environ['TRAINING_DATASET_E2E_DATASET']))
    root = os.environ['TRAINING_DATASET_E2E_ROOT']
    assert root and '/' not in root and '\\' not in root and root not in {'.', '..'}
    inventory = json.loads(Path(os.environ['TRAINING_DATASET_E2E_INVENTORY']).read_text())
    assert isinstance(inventory, list) and 1 <= len(inventory) <= 5000
    expected = {root + '/' + row['path']: (row['size'], row['sha256']) for row in inventory}
    assert len(expected) == len(inventory)
    accounts = json.loads((state_path.parent / 'http-accounts.json').read_text())
    client = ApiClient(network_for(state_path).panel_url)
    try:
        client.login(Account.parse(accounts['apiadmin']))
        deadline = monotonic() + 900
        while True:
            detail = record(client.request('GET', '/api/plugins/training-core/datasets/' + dataset_id).success())
            assert detail['project_id'] == project_id
            if detail['latest_version_id']:
                assert detail['counts']['versions'] == 1
                assert detail['latest_version_number'] == os.environ.get('TRAINING_DATASET_E2E_VERSION', 'v1')
                assert detail['latest_file_count'] <= len(expected)
                if detail['latest_file_count'] == len(expected):
                    break
            assert monotonic() < deadline, '目录版本未在时限内提交'
            sleep(2)
        assert detail['counts']['versions'] == 1
        assert detail['latest_version_number'] == os.environ.get('TRAINING_DATASET_E2E_VERSION', 'v1')
        assert detail['latest_file_count'] == len(expected)
        assert detail['total_size_bytes'] == sum(size for size, _ in expected.values())
        version = detail['latest_version_id']
        tree = record(client.request('GET', f'/api/plugins/training-core/projects/{project_id}/datasets/'
            f'{dataset_id}/versions/{version}/tree?recursive=true').success())
        actual = {row['path']: (row['size_bytes'], row['blob_hash']) for row in tree['list']}
        assert actual == expected
    finally:
        client.close()
    storage = Minio(network_for(state_path).storage_endpoint, access_key=state['s3_user'],
        secret_key=state['s3_password'], secure=False)
    unique = {(digest, size) for size, digest in expected.values()}
    def verify(item):
        """从对象存储回读单个内容对象并校验大小与哈希。"""
        digest, expected_size = item
        response = storage.get_object('training-acceptance',
            f'plugin/training-core/cas/{digest[:2]}/{digest}')
        try:
            hasher, size = hashlib.sha256(), 0
            for chunk in response.stream(1024 * 1024):
                hasher.update(chunk)
                size += len(chunk)
            assert size == expected_size
            assert hasher.hexdigest() == digest
        finally:
            response.close()
            response.release_conn()
    with ThreadPoolExecutor(max_workers=8) as executor:
        tuple(executor.map(verify, unique))
