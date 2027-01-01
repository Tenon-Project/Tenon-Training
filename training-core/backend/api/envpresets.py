"""环境预设（EnvPreset）与 wheel 缓存的 HTTP 视图。"""
from __future__ import annotations

import re

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import (
    NotFound,
    TrainingCoreError,
    UnknownFieldError,
    ValidationError,
)
from ..serializers import parse_bool, parse_int, parse_json_object, parse_optional_str, parse_str
from ..services import envpreset as envpreset_service
from . import _helpers as H


_ENV_PRESET_ENV_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _wheelhouse_summary(actor, version_id: str, *, preset_id: str = ''):
    """返回版本对应的 wheel 缓存摘要，取不到时返回 None。"""
    try:
        from ..services import wheelhouse as wheelhouse_service
        build = wheelhouse_service.get_wheelhouse_for_version(
            actor,
            str(version_id),
            preset_id=str(preset_id or ''),
        )
        if build is None:
            return None
        return wheelhouse_service.build_to_response(build, include_presigned=False)
    except Exception:
        return None


def _version_to_response(dto, actor=None):
    """把环境预设版本 DTO 序列化为响应字典，venv 版本附带 wheel 缓存摘要。"""
    data = {
        'id': dto.id,
        'preset_id': dto.preset_id,
        'project_id': dto.project_id,
        'version': dto.version,
        'kind': dto.kind,
        'spec_json': dto.spec_json,
        'created_by_id': dto.created_by_id,
        'created_at': dto.created_at.isoformat() if dto.created_at else None,
    }
    if actor is not None and dto.kind == 'venv':
        data['wheelhouse'] = _wheelhouse_summary(actor, dto.id, preset_id=dto.preset_id)
    return data


def list_presets(request: HttpRequest, project_id) -> JsonResponse:
    """分页列出项目环境预设，支持搜索、框架与构建状态过滤。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(
            request,
            allowed={'page', 'pageSize', 'search', 'framework', 'status'},
        )
        page, page_size = H.parse_pagination(request)
        search = parse_str(
            request.GET.get('search', ''),
            'search',
            max_length=100,
            allow_blank=True,
        )
        status = parse_str(
            request.GET.get('status', 'all'),
            'status',
            max_length=16,
            allow_blank=False,
        )
        framework = parse_str(
            request.GET.get('framework', ''),
            'framework',
            max_length=80,
            allow_blank=True,
        )
        status_filters = {
            'all': (None, ''),
            'available': (None, 'available'),
            'archived': (True, ''),
            'building': (None, 'building'),
            'failed': (None, 'failed'),
            'not_built': (None, 'not_built'),
        }
        if status not in status_filters:
            raise ValidationError('status 不受支持')
        archived, runtime_status = status_filters[status]
        result = envpreset_service.list_presets(
            actor,
            str(project_id),
            page=page,
            page_size=page_size,
            search=search,
            framework=framework,
            archived=archived,
            status=runtime_status,
            data=get_context().data,
        )
        payload = H.paginated_payload(
            [
                _preset_row_to_response(
                    row, result.latest_versions, result.version_counts, result.job_counts,
                    result.statuses, result.other_version_status_counts,
                )
                for row in result.records
            ],
            total=result.total, page=result.page, page_size=result.page_size,
        )
        payload['project_name'] = result.project_name
        payload['available_runner_kinds'] = envpreset_service.available_runner_kinds()
        return H.json_response(payload)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _clean_spec_text(value: object) -> str | None:
    """把 spec 文本字段归一为去空白字符串，空值归一为 None。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _latest_spec_display(latest) -> dict[str, object]:
    """从最新版本 spec_json 解析列表可展示字段。

    所有字段都必须来自版本快照；未知或缺失字段一律不投影，不做猜测。
    """
    if latest is None or not isinstance(latest.spec_json, dict):
        return {
            'cuda_version': None,
            'python_version': None,
            'docker_image': None,
            'framework': None,
            'image_source_type': None,
            'image_name': None,
            'image_tag': None,
            'description': None,
            'environment_variable_names': [],
        }
    spec = latest.spec_json
    names = spec.get('environment_variable_names')
    safe_names = [item.strip() for item in names
                  if isinstance(item, str) and _ENV_PRESET_ENV_NAME_RE.fullmatch(item.strip())] \
        if isinstance(names, list) else []
    return {
        'cuda_version': _clean_spec_text(spec.get('cuda_version')) if latest.kind == 'venv'
            else _clean_spec_text(spec.get('runtime')),
        'python_version': _clean_spec_text(spec.get('python_version')),
        'docker_image': _clean_spec_text(spec.get('docker_image'))
            or _clean_spec_text(spec.get('image')),
        'framework': _clean_spec_text(spec.get('framework')),
        'image_source_type': _clean_spec_text(spec.get('image_source_type')),
        'image_name': _clean_spec_text(spec.get('image_name')),
        'image_tag': _clean_spec_text(spec.get('image_tag')),
        'description': _clean_spec_text(spec.get('description')),
        'environment_variable_names': safe_names,
    }


def _preset_row_to_response(row, latest_versions, version_counts, job_counts, statuses=None, other_version_status_counts=None) -> dict:
    """把预设记录与其最新版本、版本数、任务数和状态合并为列表行。"""
    latest = (latest_versions or {}).get(str(row.id))
    display = _latest_spec_display(latest)
    fallback_status = 'archived' if row.archived else 'available'
    return {
        'id': str(row.id),
        'project_id': str(row.project_id),
        'name': row.name,
        'archived': bool(row.archived),
        'status': (statuses or {}).get(str(row.id), fallback_status),
        'other_version_status_counts': (other_version_status_counts or {}).get(str(row.id), {}),
        'kind': latest.kind if latest is not None else None,
        'latest_version': latest.version if latest is not None else None,
        'latest_version_at': (
            latest.created_at.isoformat() if latest is not None and latest.created_at else None
        ),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'version_count': int((version_counts or {}).get(str(row.id), 0) or 0),
        'job_count': int((job_counts or {}).get(str(row.id), 0) or 0),
        'latest_cuda_version': display['cuda_version'],
        'latest_python_version': display['python_version'],
        'latest_docker_image': display['docker_image'],
        'latest_framework': display['framework'],
        'latest_image_source_type': display['image_source_type'],
        'latest_image_name': display['image_name'],
        'latest_image_tag': display['image_tag'],
        'latest_description': display['description'],
        'latest_environment_variable_names': display['environment_variable_names'],
    }


def _assert_single_value_query_params(request: HttpRequest, *, allowed: set[str]) -> None:
    """拒绝未知查询字段与重复键。

    Args:
        request: HTTP 请求。
        allowed: 允许的查询键集合。

    Raises:
        UnknownFieldError: 存在未知键。
        ValidationError: 某个允许键重复出现。
    """
    unknown = set(request.GET.keys()) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    for name in allowed:
        values = request.GET.getlist(name)
        if len(values) > 1:
            raise ValidationError(f'{name} 只能出现一次')


def _parse_container_image_query(request: HttpRequest) -> tuple[str, str, int]:
    """校验镜像目录查询参数并返回 search / architecture / limit。"""
    _assert_single_value_query_params(
        request,
        allowed={'search', 'architecture', 'limit'},
    )
    search = parse_str(
        request.GET.get('search', ''),
        'search',
        max_length=100,
        allow_blank=True,
    )
    architecture = parse_str(
        request.GET.get('architecture', ''),
        'architecture',
        max_length=32,
        allow_blank=True,
    )
    if architecture and architecture not in {'x86_64', 'arm64', 'loongarch64', 'multi', 'other'}:
        raise ValidationError('architecture 不受支持')
    limit = parse_int(request.GET.get('limit', 100), 'limit', minimum=1, maximum=100)
    return search, architecture, limit


def list_container_images(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目可选用的就绪容器镜像。"""
    try:
        actor = H.require_actor(request)
        search, architecture, limit = _parse_container_image_query(request)
        items = envpreset_service.list_ready_container_images(
            actor,
            str(project_id),
            search=search,
            architecture=architecture,
            limit=limit,
            data=get_context().data,
        )
        return H.json_response({'list': items})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_catalog_container_images(request: HttpRequest) -> JsonResponse:
    """返回项目创建前可选的已发布容器镜像目录。"""
    try:
        actor = H.require_actor(request)
        search, architecture, limit = _parse_container_image_query(request)
        items = envpreset_service.list_catalog_container_images(
            actor,
            search=search,
            architecture=architecture,
            limit=limit,
        )
        return H.json_response({'list': items})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_preset(request: HttpRequest, project_id) -> JsonResponse:
    """在项目中创建环境预设及其首个版本。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'kind', 'spec_json'},
            required={'name'},
        )
        name = parse_str(body['name'], 'name', max_length=200)
        kind = parse_optional_str(body, 'kind', max_length=20) or 'docker'
        spec_json = parse_json_object(body.get('spec_json'), 'spec_json')
        dto = envpreset_service.create_env_preset(
            actor,
            project_id=str(project_id),
            name=name,
            kind=kind,
            spec_json=spec_json,
            idempotency_key=str(request.headers.get('Idempotency-Key') or '').strip(),
            data=get_context().data,
        )
        return H.json_response(_version_to_response(dto, actor), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_preset_version(request: HttpRequest, preset_id) -> JsonResponse:
    """为环境预设申请新的不可变版本；需审批时返回 202。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'kind', 'spec_json'},
            required={'kind', 'spec_json'},
        )
        kind = parse_str(body['kind'], 'kind', max_length=20)
        spec_json = parse_json_object(body['spec_json'], 'spec_json')
        result = envpreset_service.request_env_preset_version(
            actor,
            preset_id=str(preset_id),
            kind=kind,
            spec_json=spec_json,
            idempotency_key=str(request.headers.get('Idempotency-Key') or '').strip(),
            data=get_context().data,
        )
        if not result['modified']:
            return H.json_response(result, status=202)
        return H.json_response(_version_to_response(result['version'], actor), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_preset_version(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """读取指定环境预设下的单个版本。"""
    try:
        actor = H.require_actor(request)
        dto = envpreset_service.resolve_version(actor, str(version_id), data=get_context().data)
        if dto.preset_id != str(preset_id):
            raise ValidationError('version_id 不属于指定环境预设')
        return H.json_response(_version_to_response(dto, actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_preset_versions(request: HttpRequest, project_id, preset_id) -> JsonResponse:
    """列出指定环境预设的所有版本。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(request, allowed={'page', 'pageSize'})
        page, page_size = H.parse_pagination(request)
        result = envpreset_service.list_preset_versions(
            actor, str(preset_id), page=page, page_size=page_size,
            project_id=str(project_id),
            data=get_context().data,
        )
        items = []
        for row in result.records:
            item = {
                'id': str(row.id),
                'preset_id': str(row.preset_id),
                'project_id': str(row.project_id),
                'version': row.version,
                'kind': row.kind,
                'spec_json': row.spec_json,
                'created_by_id': row.created_by_id,
                'created_at': row.created_at.isoformat() if row.created_at else None,
            }
            if row.kind == 'venv':
                item['wheelhouse'] = _wheelhouse_summary(actor, str(row.id), preset_id=str(row.preset_id))
            items.append(item)
        return H.paginated_response(
            items, total=result.total, page=result.page, page_size=result.page_size,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_preset(request: HttpRequest, preset_id) -> JsonResponse:
    """删除环境预设及其全部版本；需审批时返回 202。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = envpreset_service.delete_env_preset(
            actor, str(preset_id), approval_token=token, data=get_context().data,
        )
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_preset_version(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """删除环境预设的单个版本；需审批时返回 202。"""
    try:
        actor = H.require_actor(request)
        dto = envpreset_service.resolve_version(actor, str(version_id), data=get_context().data)
        if dto.preset_id != str(preset_id):
            raise ValidationError('version_id 不属于指定环境预设')
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = envpreset_service.delete_env_preset_version(
            actor, str(version_id), approval_token=token, data=get_context().data,
        )
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_wheelhouse(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """列出该版本的 wheel 缓存构建记录，含预签名下载地址。"""
    try:
        actor = H.require_actor(request)
        from ..services import wheelhouse as wheelhouse_service
        builds = list(wheelhouse_service.list_wheelhouses_for_version(
            actor,
            str(version_id),
            preset_id=str(preset_id),
        ))
        return H.paginated_response(
            [
                wheelhouse_service.build_to_response(row, include_presigned=True)
                for row in builds
            ],
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def build_wheelhouse(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """为该版本触发或复用 wheel 缓存构建，返回 202 受理结果。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'force'})
        force = parse_bool(body.get('force', False), 'force') if 'force' in body else False
        from ..services import wheelhouse as wheelhouse_service
        build = wheelhouse_service.ensure_wheelhouse_build(
            actor,
            env_preset_version_id=str(version_id),
            preset_id=str(preset_id),
            force=force,
        )
        return H.json_response(wheelhouse_service.build_to_response(build, include_presigned=True), status=202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_wheelhouse_log(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """读取该版本最新一次构建的完整日志快照。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(request, allowed=set())
        from ..services import wheelhouse as wheelhouse_service
        from ..services import wheelhouse_log as wheelhouse_log_service
        build = wheelhouse_service.get_wheelhouse_for_version(
            actor,
            str(version_id),
            preset_id=str(preset_id),
        )
        if build is None:
            raise NotFound('该版本还没有 wheel 缓存构建记录')
        plugin = wheelhouse_service.resolve_runtime_plugin()
        return H.json_response(wheelhouse_log_service.read_build_log(plugin, build))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_wheelhouse_log_stream_ticket(request: HttpRequest, preset_id, version_id) -> JsonResponse:
    """签发构建日志实时流的一次性 SSE 订阅票据。"""
    try:
        actor = H.require_actor(request)
        _assert_single_value_query_params(request, allowed=set())
        from ..services import wheelhouse as wheelhouse_service
        from ..services import wheelhouse_log as wheelhouse_log_service
        build = wheelhouse_service.get_wheelhouse_for_version(
            actor,
            str(version_id),
            preset_id=str(preset_id),
        )
        if build is None:
            raise NotFound('该版本还没有 wheel 缓存构建记录')
        plugin = wheelhouse_service.resolve_runtime_plugin()
        return H.json_response(
            wheelhouse_log_service.issue_log_stream_ticket(plugin, actor, build),
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_presets',
    'list_container_images',
    'list_catalog_container_images',
    'list_preset_versions',
    'create_preset',
    'create_preset_version',
    'get_preset_version',
    'delete_preset',
    'delete_preset_version',
    'get_wheelhouse',
    'get_wheelhouse_log',
    'get_wheelhouse_log_stream_ticket',
    'build_wheelhouse',
)
