"""在独立本地服务验证真实输入边界及拒绝请求后的业务状态。"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from urllib.parse import urlencode
import uuid

from project_feature_roles_http import PROJECT, data, login, record, request


@dataclass(frozen=True)
class BoundaryCase:
    """只包含预期拒绝的公开请求，不触发业务创建。"""

    name: str
    path: str
    body: object = None
    method: str = 'POST'
    expected_status: int = 400
    expected_code: str = 'training.validation_error'


def verify(accounts: dict[str, object]) -> list[dict[str, object]]:
    """检查真实 API 字段校验、错误契约、重复请求及拒绝后状态。"""

    administrator = record(accounts['apiadmin'])
    if administrator.get('username') != 'codex_uiux_1025_api_admin':
        raise ValueError('Dedicated local acceptance administrator required')
    token = login(administrator)
    root = '/api/plugins/training-core/'
    project_path = root + 'projects/' + PROJECT
    project_before = record(data(project_path, token))
    if project_before.get('id') != PROJECT:
        raise ValueError('Local project differs from the acceptance fixture')
    project_fields = ('id', 'name', 'slug', 'pool_total_gpu_hours', 'pool_used_gpu_hours', 'pool_reserved_gpu_hours', 'updated_at')
    if any(not isinstance(project_before.get(field), str) or (field != 'slug' and not project_before[field]) for field in project_fields):
        raise ValueError('Project snapshot fields unavailable')
    jobs_path = root + 'jobs?' + urlencode({'project_id': PROJECT, 'page': 1, 'pageSize': 200})
    jobs_before = record(data(jobs_path, token))
    projects_before = record(data(root + 'projects?' + urlencode({'page': 1, 'pageSize': 200}), token))
    for snapshot in (jobs_before, projects_before):
        if not isinstance(snapshot.get('list'), list) or type(snapshot.get('maxPage')) is not int or snapshot['maxPage'] not in (0, 1):
            raise ValueError('Complete single-page fixture snapshot required')
    missing_id = str(uuid.uuid4())
    invalid_name = 'UI验收-拒绝请求-' + uuid.uuid4().hex[:12]
    submit_path = root + f'experiments/{missing_id}/jobs/submit'
    submission = {
        'env_preset_version_id': missing_id,
        'gpu_request': {'vendor': 'nvidia', 'count': 1, 'min_memory_gb': 0},
        'max_runtime_seconds': 60,
        'entrypoint': 'train.py',
        'repro_bundle': {},
    }
    cases = [
        BoundaryCase('project-missing-fields', root + 'projects/create', {}, expected_code='training.missing_fields'),
        BoundaryCase('project-unknown-field', root + 'projects/create', {'name': invalid_name, 'pool_total_gpu_hours': '0', 'extra': True}, expected_code='training.unknown_fields'),
        BoundaryCase('project-name-type', root + 'projects/create', {'name': True, 'pool_total_gpu_hours': '0'}),
        BoundaryCase('project-name-empty', root + 'projects/create', {'name': ' ', 'pool_total_gpu_hours': '0'}),
        BoundaryCase('project-negative-quota', root + 'projects/create', {'name': invalid_name, 'pool_total_gpu_hours': '-1'}),
        BoundaryCase('project-detail-unknown-query', project_path + '?extra=1', method='GET', expected_code='training.unknown_fields'),
        BoundaryCase('job-submit-missing-fields', submit_path, {}, expected_code='training.missing_fields'),
        BoundaryCase('job-submit-unknown-field', submit_path, {**submission, 'extra': True}, expected_code='training.unknown_fields'),
        BoundaryCase('job-submit-gpu-shape', submit_path, {**submission, 'gpu_request': []}),
        BoundaryCase('job-submit-gpu-count-type', submit_path, {**submission, 'gpu_request': {'vendor': 'nvidia', 'count': True}}),
        BoundaryCase('job-submit-gpu-vendor-type', submit_path, {**submission, 'gpu_request': {'vendor': True, 'count': 1}}),
        BoundaryCase('job-state-enum', root + 'jobs?state=unknown', method='GET'),
        BoundaryCase('job-page-range', root + 'jobs?page=0', method='GET'),
        BoundaryCase('job-page-size-type', root + 'jobs?pageSize=wrong', method='GET'),
        BoundaryCase('job-unknown-query', root + 'jobs?extra=1', method='GET', expected_code='training.unknown_fields'),
        BoundaryCase('project-not-found', root + 'projects/' + missing_id, method='GET', expected_status=404, expected_code='training.not_found'),
    ]
    results: list[dict[str, object]] = []
    for case in cases:
        for attempt in (1, 2):
            status, envelope = request(case.path, token, method=case.method, body=case.body)
            if status != case.expected_status or envelope.get('code') != case.expected_code or type(envelope.get('status')) is not int or envelope['status'] != 0:
                raise AssertionError(f'{case.name} attempt {attempt}: HTTP {status}, code={envelope.get("code")}')
            if not isinstance(envelope.get('message'), str) or not envelope['message'].strip():
                raise AssertionError(f'{case.name}: error message unavailable')
        results.append({'name': case.name, 'status': case.expected_status, 'code': case.expected_code, 'attempts': 2})
    project_after = record(data(project_path, token))
    for field in project_fields:
        if field not in project_after or project_before[field] != project_after[field]:
            raise AssertionError(f'Rejected requests changed project field {field}')
    if jobs_before != data(jobs_path, token) or projects_before != data(root + 'projects?' + urlencode({'page': 1, 'pageSize': 200}), token):
        raise AssertionError('Rejected requests changed project or job listings')
    return results


def main() -> None:
    """从本地私有账号文件读取凭据，仅输出无敏感内容的验证结果。"""

    parser = argparse.ArgumentParser()
    parser.add_argument('--accounts', type=Path, required=True)
    arguments = parser.parse_args()
    accounts = record(json.loads(arguments.accounts.read_text(encoding='utf-8')))
    print(json.dumps({'cases': verify(accounts), 'checked_project_and_list_snapshots_unchanged': True}, ensure_ascii=False))


if __name__ == '__main__':
    main()
