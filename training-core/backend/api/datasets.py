"""数据集 HTTP 视图：数据集 CRUD、版本、上传、分支、标签与详情。"""
from __future__ import annotations

from datetime import date, datetime

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..dtos import DatasetUploadFileSpec
from ..exceptions import TrainingCoreError
from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import enforce_field_shape, parse_int, parse_optional_str, parse_optional_uuid, parse_str
from ..services import dataset as dataset_service
from . import _helpers as H


_DIRECTORY_FILE_ALLOWED = {'path', 'size_bytes', 'content_type', 'sha256'}


def _serialize_time(value):
    """把时间对象序列化为 ISO 8601 字符串；字符串原样返回，其他类型抛错。"""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise ValidationError('created_at 类型无效')


def _version_to_response(dto):
    """把数据集版本 DTO 序列化为响应 dict。"""
    return {
        'id': dto.id,
        'dataset_id': dto.dataset_id,
        'project_id': dto.project_id,
        'version': dto.version,
        'content_hash': dto.content_hash,
        'manifest_object_key': dto.manifest_object_key,
        'total_size_bytes': dto.total_size_bytes,
        'source_uri': dto.source_uri,
        'branch_id': dto.branch_id or '',
        'parent_version_id': dto.parent_version_id or '',
        'created_by_id': dto.created_by_id,
        'created_at': dto.created_at.isoformat() if dto.created_at else None,
        'sample_count': dto.sample_count,
    }


def _file_to_response(item: dict) -> dict:
    """把文件树条目规范化为响应 dict。"""
    return {
        'path': item.get('path', ''),
        'type': item.get('type', 'file'),
        'size_bytes': int(item.get('size_bytes', 0)),
        'blob_hash': item.get('blob_hash', ''),
        'mime_type': item.get('mime_type', ''),
        'created_at': _serialize_time(item.get('created_at')),
        'is_symlink': bool(item.get('is_symlink', False)),
        'link_target': item.get('link_target', ''),
    }


def list_datasets(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目下的数据集摘要（分页）。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'page', 'pageSize'}
        if unknown:
            raise UnknownFieldError(unknown)
        if any(len(request.GET.getlist(field)) > 1 for field in ('page', 'pageSize')):
            raise ValidationError('分页参数只能出现一次')
        page, page_size = H.parse_pagination(request)
        datasets = dataset_service.list_dataset_summaries(actor, str(project_id))
        total = len(datasets)
        rows = datasets[(page - 1) * page_size:page * page_size]
        return H.paginated_response(
            [
                {
                    'id': row.id,
                    'project_id': row.project_id,
                    'name': row.name,
                    'archived': bool(row.archived),
                    'created_at': row.created_at.isoformat() if row.created_at else None,
                    'updated_at': row.updated_at.isoformat() if row.updated_at else None,
                    'default_branch_name': row.default_branch_name,
                    'latest_version_id': row.latest_version_id,
                    'latest_version': row.latest_version,
                    'version_count': row.version_count,
                    'latest_file_count': row.latest_file_count,
                    'latest_size_bytes': row.latest_size_bytes,
                    'latest_source_uri': row.latest_source_uri,
                    'referenced_job_count': row.referenced_job_count,
                    'governance': {
                        'schema': row.schema_status,
                        'profile': row.profile_status,
                        'quality': row.quality_status,
                    },
                }
                for row in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def check_upload_availability(request: HttpRequest, project_id) -> JsonResponse:
    """检查数据集名称与版本号是否可用于上传。"""
    try:
        actor = H.require_actor(request)
        allowed = {'name', 'version', 'dataset_id'}
        unknown = set(request.GET.keys()) - allowed
        if unknown:
            raise UnknownFieldError(unknown)
        if any(len(request.GET.getlist(field)) > 1 for field in allowed):
            raise ValidationError('查询参数只能出现一次')
        dataset_id = parse_optional_uuid(request.GET.get('dataset_id'), 'dataset_id')
        name = parse_str(request.GET.get('name', ''), 'name', max_length=200, allow_blank=bool(dataset_id)).strip()
        version = parse_str(request.GET.get('version'), 'version', max_length=100).strip()
        return H.json_response(dataset_service.check_upload_availability(
            actor, project_id=str(project_id), name=name, version=version, dataset_id=dataset_id,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_dataset(request: HttpRequest, project_id) -> JsonResponse:
    """创建数据集及其首个版本（201）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'version', 'content_hash', 'manifest_object_key', 'total_size_bytes', 'source_uri'},
            required={'name', 'version', 'content_hash'},
        )
        name = parse_str(body['name'], 'name', max_length=200)
        version = parse_str(body['version'], 'version', max_length=100)
        content_hash = parse_str(body['content_hash'], 'content_hash', max_length=64)
        manifest_object_key = parse_optional_str(body, 'manifest_object_key', max_length=500) or ''
        total_size_bytes = 0
        if 'total_size_bytes' in body and body['total_size_bytes'] is not None:
            total_size_bytes = parse_int(body['total_size_bytes'], 'total_size_bytes', minimum=0)
        source_uri = parse_optional_str(body, 'source_uri', max_length=500)
        dto = dataset_service.create_dataset(
            actor,
            project_id=str(project_id),
            name=name,
            version=version,
            content_hash=content_hash,
            manifest_object_key=manifest_object_key,
            total_size_bytes=total_size_bytes,
            source_uri=source_uri,
        )
        return H.json_response(_version_to_response(dto), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def reserve_dataset(request: HttpRequest, project_id) -> JsonResponse:
    """预留零版本数据集名称，供后续上传流程使用（201）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name'},
            required={'name'},
        )
        name = parse_str(body['name'], 'name', max_length=200)
        result = dataset_service.reserve_dataset(
            actor,
            project_id=str(project_id),
            name=name,
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def abandon_dataset(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """放弃零版本预留数据集（上传失败/取消路径的即时回收）。"""
    try:
        actor = H.require_actor(request)
        result = dataset_service.abandon_reserved_dataset(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_dataset_version(request: HttpRequest, dataset_id) -> JsonResponse:
    """为已有数据集创建新版本（201）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'content_hash', 'manifest_object_key', 'total_size_bytes', 'source_uri', 'branch_id'},
            required={'version', 'content_hash'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        content_hash = parse_str(body['content_hash'], 'content_hash', max_length=64)
        manifest_object_key = parse_optional_str(body, 'manifest_object_key', max_length=500) or ''
        total_size_bytes = 0
        if 'total_size_bytes' in body and body['total_size_bytes'] is not None:
            total_size_bytes = parse_int(body['total_size_bytes'], 'total_size_bytes', minimum=0)
        source_uri = parse_optional_str(body, 'source_uri', max_length=500)
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)
        dto = dataset_service.create_dataset_version(
            actor,
            dataset_id=str(dataset_id),
            version=version,
            content_hash=content_hash,
            manifest_object_key=manifest_object_key,
            total_size_bytes=total_size_bytes,
            source_uri=source_uri,
            branch_id=branch_id,
        )
        return H.json_response(_version_to_response(dto), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def edit_dataset_file(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """通过保存单个常规 UTF-8 文本文件追加数据集版本。"""
    from ..services.dataset_file_edit import edit_dataset_file as edit_service

    try:
        actor = H.require_actor(request)
        if request.GET:
            raise UnknownFieldError(set(request.GET.keys()))
        body = H.parse_request_body(request, allowed={'path', 'content', 'version', 'branch_id'},
                                    required={'path', 'version'})
        if 'content' not in body:
            raise ValidationError('content 必填')
        result = edit_service(
            actor, dataset_id=str(dataset_id), version_id=str(version_id),
            branch_id=parse_optional_uuid(body.get('branch_id'), 'branch_id') or '',
            path=parse_str(body['path'], 'path', max_length=500),
            content=parse_str(body['content'], 'content', max_length=1024 * 1024, allow_blank=True),
            version=parse_str(body['version'], 'version', max_length=100),
        )
        return H.json_response(_version_to_response(result), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_dataset_version(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """获取指定数据集的某个版本详情。"""
    try:
        actor = H.require_actor(request)
        dto = dataset_service.resolve_version(actor, str(version_id))
        if dto.dataset_id != str(dataset_id):
            raise ValidationError('version_id 不属于指定数据集')
        return H.json_response(_version_to_response(dto))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def resolve_revision(request: HttpRequest, dataset_id) -> JsonResponse:
    """把 revision 解析为具体数据集版本。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        版本详情响应。
    """
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'revision'}
        if unknown:
            raise UnknownFieldError(unknown)
        if len(request.GET.getlist('revision')) > 1:
            raise ValidationError('revision 只能提供一次')
        dto = dataset_service.resolve_revision(
            actor,
            str(dataset_id),
            parse_str(
                request.GET.get('revision', ''), 'revision',
                max_length=100, allow_blank=False,
            ),
        )
        return H.json_response(_version_to_response(dto))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_consumption_profiles(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """列出数据集版本的数据消费档案（消费方插件、模板与校验摘要）。"""
    try:
        actor = H.require_actor(request)
        version = dataset_service.resolve_version(actor, str(version_id))
        if version.dataset_id != str(dataset_id):
            raise ValidationError('version_id 不属于指定数据集')
        from ..services.dataset_consumption import list_consumption_profiles as list_profiles
        items = []
        for profile in list_profiles(get_context().data, actor, str(version_id)):
            items.append({
                'id': profile.id,
                'dataset_version_id': profile.dataset_version_id,
                'provider_plugin_id': profile.provider_plugin_id,
                'template_id': profile.template_id,
                'display_name': profile.display_name,
                'data_entry_path': profile.data_entry_path,
                'entrypoint': profile.entrypoint,
                'args': list(profile.args),
                'environment_requirement': profile.environment_requirement,
                'validation_summary': dict(profile.validation_summary),
            })
        return H.paginated_response(items, total=len(items), page=1, page_size=max(len(items), 1))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_dataset_versions(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """列出指定 dataset 的所有版本。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'page', 'pageSize'}
        if unknown:
            raise UnknownFieldError(unknown)
        if any(len(request.GET.getlist(field)) > 1 for field in ('page', 'pageSize')):
            raise ValidationError('分页参数只能出现一次')
        page, page_size = H.parse_pagination(request)
        result = dataset_service.list_dataset_version_page(
            actor,
            str(dataset_id),
            expected_project_id=str(project_id),
            page=page,
            page_size=page_size,
        )
        total = result.total
        rows = result.records
        created_by_names = dataset_service.user_display_names(
            row.created_by_id for row in rows
        )
        return H.paginated_response(
            [
                {
                    'id': str(row.id),
                    'dataset_id': str(row.dataset_id),
                    'project_id': str(row.project_id),
                    'version': row.version,
                    'content_hash': row.content_hash,
                    'manifest_object_key': row.manifest_object_key,
                    'total_size_bytes': row.total_size_bytes,
                    'source_uri': row.source_uri,
                    'branch_id': str(row.branch_id) if row.branch_id else '',
                    'parent_version_id': str(row.parent_version_id) if row.parent_version_id else '',
                    'created_by_id': row.created_by_id,
                    'created_by_name': created_by_names.get(int(row.created_by_id), ''),
                    'created_at': row.created_at.isoformat() if row.created_at else None,
                    'file_count': row.file_count,
                    'sample_count': row.sample_count,
                }
                for row in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _public_origin(request: HttpRequest) -> str:
    """返回控制面生成 Git 推送 URL 使用的公网 origin。"""
    forwarded = str(request.META.get('HTTP_X_FORWARDED_PROTO') or '').split(',')[0].strip().lower()
    scheme = forwarded if forwarded in {'http', 'https'} else request.scheme
    return scheme + '://' + request.get_host()


def prepare_upload(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """生成数据集版本上传凭证（SFTP / Git / Web）。

    流量不走后端：
    - SFTP: 宿主 SFTPGo 临时账号（host/port/username/password），客户端直连上传
    - Git:  宿主 Git 数据面的短期推送 Token 与 git push URL
    - Web:  返回 S3存储 presigned PUT URL，前端直传
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'upload_type', 'file_name', 'content_type', 'branch_id'},
            required={'version', 'upload_type'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        upload_type = parse_str(body['upload_type'], 'upload_type', max_length=10)
        if upload_type not in ('sftp', 'git', 'web'):
            from ..exceptions import ValidationError as _VE
            raise _VE('upload_type 必须是 sftp / git / web 之一')
        file_name = parse_optional_str(body, 'file_name', max_length=255) or f'{version}.tar.gz'
        content_type = parse_optional_str(body, 'content_type', max_length=200) or 'application/octet-stream'
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)

        result = dataset_service.prepare_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            upload_type=upload_type,
            file_name=file_name,
            content_type=content_type,
            branch_id=branch_id,
            public_host=request.get_host(),
            public_origin=_public_origin(request),
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def git_push_status(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """返回 Git 推送状态与成功回执（不含对象 key/S3 信息）。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'version'}
        if unknown:
            raise UnknownFieldError(unknown)
        if len(request.GET.getlist('version')) != 1:
            raise ValidationError('version 必须且只能出现一次')
        version = parse_str(request.GET.get('version'), 'version', max_length=100)
        result = dataset_service.git_push_status(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def sftp_status(request: HttpRequest, project_id) -> JsonResponse:
    """返回当前项目的数据集 SFTP 能力状态。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys())
        if unknown:
            raise UnknownFieldError(unknown)
        result = dataset_service.sftp_status(
            actor,
            project_id=str(project_id),
            public_host=request.get_host(),
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def sftp_commit(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """请求异步索引 SFTP 已上传文件并创建数据集版本（202）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'branch_id'},
            required={'version'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)
        from ..services.dataset_upload_operations import request_sftp_commit

        result = request_sftp_commit(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            branch_id=branch_id,
        )
        return H.json_response(result, status=202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _parse_directory_files(value) -> list[DatasetUploadFileSpec]:
    """解析并校验目录上传的文件列表为类型化 spec。"""
    if not isinstance(value, list):
        raise ValidationError('files 必须是数组')
    files: list[DatasetUploadFileSpec] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValidationError(f'files[{index}] 必须是对象')
        try:
            enforce_field_shape(item, allowed=_DIRECTORY_FILE_ALLOWED, required={'path', 'size_bytes'})
        except UnknownFieldError as exc:
            raise UnknownFieldError({f'files[{index}].{field}' for field in exc.fields}) from exc
        files.append(DatasetUploadFileSpec(
            path=parse_str(item.get('path'), f'files[{index}].path', max_length=500),
            size_bytes=parse_int(item.get('size_bytes'), f'files[{index}].size_bytes', minimum=0),
            content_type=parse_str(
                item.get('content_type') or 'application/octet-stream',
                f'files[{index}].content_type',
                max_length=200,
            ),
            sha256=parse_str(item.get('sha256') or '', f'files[{index}].sha256', max_length=64, allow_blank=True),
        ))
    return files


def prepare_directory_upload(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """准备目录上传：小文件同步返回凭证，大文件转入异步操作（202）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'files', 'branch_id'},
            required={'version', 'files'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        files = _parse_directory_files(body.get('files'))
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)
        if len(files) > 16:
            from ..services.dataset_upload_operations import request as request_operation
            return H.json_response(request_operation(actor, phase='prepare', project_id=str(project_id),
                dataset_id=str(dataset_id), version=version, files=files, branch_id=branch_id), status=202)
        result = dataset_service.prepare_directory_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            files=files,
            branch_id=branch_id,
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def prepare_directory_file_upload(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """为目录上传会话中的单个文件生成上传凭证。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'session_id', 'path', 'size_bytes', 'content_type'},
            required={'version', 'session_id', 'path', 'size_bytes'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        session_id = parse_str(body['session_id'], 'session_id', max_length=64)
        path = parse_str(body['path'], 'path', max_length=500)
        size_bytes = parse_int(body['size_bytes'], 'size_bytes', minimum=0)
        content_type = parse_str(body.get('content_type') or 'application/octet-stream', 'content_type', max_length=200)
        result = dataset_service.prepare_directory_file_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            session_id=session_id,
            path=path,
            size_bytes=size_bytes,
            content_type=content_type,
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def complete_directory_upload(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """完成目录上传并登记版本元数据（大文件/多文件转异步 202）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'session_id', 'files', 'branch_id', 'transport'},
            required={'version', 'session_id', 'files'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        session_id = parse_str(body['session_id'], 'session_id', max_length=64)
        files = _parse_directory_files(body.get('files'))
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)
        transport = parse_optional_str(body, 'transport', max_length=32) or ''
        if transport or len(files) > 16 or sum(item.size_bytes for item in files) > 32 * 1024 * 1024:
            from ..services.dataset_upload_operations import request as request_operation
            return H.json_response(request_operation(actor, phase='complete', project_id=str(project_id),
                dataset_id=str(dataset_id), version=version, files=files, session_id=session_id, branch_id=branch_id, transport=transport), status=202)
        result = dataset_service.complete_directory_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            session_id=session_id,
            files=files,
            branch_id=branch_id,
        )
        return H.json_response(result, status=200)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def prepare_directory_files(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """准备目录文件上传：支持文件列表与整包 pack_id 两条路径。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'version', 'session_id', 'files', 'pack_id'}, required={'version', 'session_id'})
        if 'pack_id' in body:
            if 'files' in body:
                raise ValidationError('上传文件包参数无效')
            from ..services.dataset_upload_operations import prepare_pack
            return H.json_response(prepare_pack(actor, project_id=str(project_id), dataset_id=str(dataset_id),
                version=parse_str(body['version'], 'version', max_length=100),
                session_id=parse_str(body['session_id'], 'session_id', max_length=64),
                pack_id=parse_str(body['pack_id'], 'pack_id', max_length=64)))
        if 'files' not in body:
            raise ValidationError('files 不能为空')
        result = dataset_service.prepare_directory_files_upload(actor, project_id=str(project_id), dataset_id=str(dataset_id),
            version=parse_str(body['version'], 'version', max_length=100),
            session_id=parse_str(body['session_id'], 'session_id', max_length=64), files=_parse_directory_files(body['files']))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def upload_operation(request: HttpRequest, project_id, dataset_id, operation_id) -> JsonResponse:
    """查询异步上传操作的执行状态。"""
    try:
        if request.GET:
            raise UnknownFieldError(set(request.GET.keys()))
        from ..services.dataset_upload_operations import read
        return H.json_response(read(H.require_actor(request), project_id=str(project_id),
            dataset_id=str(dataset_id), operation_id=str(operation_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def commit_upload(request: HttpRequest, project_id, dataset_id) -> JsonResponse:
    """前端/客户端上传完成后调用，记录版本元数据。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version', 'upload_type', 'manifest_object_key', 'total_size_bytes', 'content_hash', 'source_uri', 'branch_id'},
            required={'version', 'upload_type'},
        )
        version = parse_str(body['version'], 'version', max_length=100)
        upload_type = parse_str(body['upload_type'], 'upload_type', max_length=10)
        if upload_type not in ('web', 'sftp', 'git'):
            raise ValidationError('upload_type 必须是 web / sftp / git')
        manifest_object_key = parse_optional_str(body, 'manifest_object_key', max_length=500) or ''
        if upload_type != 'git' and not manifest_object_key:
            raise ValidationError('manifest_object_key 必填')
        total_size_bytes = 0
        if 'total_size_bytes' in body and body['total_size_bytes'] is not None:
            total_size_bytes = parse_int(body['total_size_bytes'], 'total_size_bytes', minimum=0)
        content_hash = parse_optional_str(body, 'content_hash', max_length=64)
        source_uri = parse_optional_str(body, 'source_uri', max_length=500)
        branch_id = parse_optional_str(body, 'branch_id', max_length=64)

        dto = dataset_service.commit_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            upload_type=upload_type,
            manifest_object_key=manifest_object_key,
            total_size_bytes=total_size_bytes,
            content_hash=content_hash,
            source_uri=source_uri,
            branch_id=branch_id,
        )
        return H.json_response(_version_to_response(dto), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_dataset(request: HttpRequest, dataset_id) -> JsonResponse:
    """删除数据集（受审批门控；立即删除返回 200，进入待处理返回 202）。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = dataset_service.delete_dataset(actor, str(dataset_id), approval_token=token)
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_dataset_version(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """删除数据集版本（受审批门控；立即删除返回 200，进入待处理返回 202）。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = dataset_service.delete_dataset_version(actor, str(version_id), approval_token=token)
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def version_tree(request: HttpRequest, project_id, dataset_id, version_id) -> JsonResponse:
    """获取版本文件树，支持前缀过滤、递归、搜索与分页。"""
    try:
        actor = H.require_actor(request)
        allowed = {'prefix', 'recursive', 'page', 'page_size', 'summary', 'search', 'overview', 'path'}
        unknown = set(request.GET.keys()) - allowed
        if unknown:
            raise UnknownFieldError(unknown)
        if any(len(request.GET.getlist(field)) > 1 for field in allowed):
            raise ValidationError('文件树参数只能出现一次')
        prefix = parse_str(request.GET.get('prefix', ''), 'prefix', max_length=500, allow_blank=True)
        recursive_value = request.GET.get('recursive', 'false').strip().lower()
        if recursive_value not in {'1', 'true', 'yes', '0', 'false', 'no'}:
            raise ValidationError('recursive 必须是布尔值')
        recursive = recursive_value in {'1', 'true', 'yes'}
        summary = request.GET.get('summary', 'false').lower()
        overview = request.GET.get('overview', 'false').lower()
        if overview not in {'true', 'false'}:
            raise ValidationError('overview 必须是布尔值')
        if summary not in {'true', 'false'}:
            raise ValidationError('summary 必须是布尔值')
        metadata = {}
        items = dataset_service.list_version_tree(
            actor,
            str(version_id),
            prefix=prefix,
            recursive=recursive, summary=summary == 'true', overview=overview == 'true', metadata=metadata,
            search=parse_str(request.GET.get('search', ''), 'search', max_length=500, allow_blank=True),
            file_path=parse_str(request.GET.get('path', ''), 'path', max_length=500, allow_blank=True),
            page=parse_int(request.GET.get('page', '1'), 'page', minimum=1, maximum=2147483647),
            page_size=parse_int(request.GET.get('page_size', '200'), 'page_size', minimum=1, maximum=500),
            expected_project_id=str(project_id),
            expected_dataset_id=str(dataset_id),
        )
        return H.json_response({
            **metadata, 'list': [_file_to_response(i) for i in items],
            'prefix': prefix,
            'recursive': recursive,
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def version_file(request: HttpRequest, project_id, dataset_id, version_id, file_path) -> JsonResponse:
    """GET /projects/<id>/datasets/<id>/versions/<id>/files/<path>

    返回文件元信息和 S3存储 presigned URL。后端不转发文件内容。
    """
    try:
        actor = H.require_actor(request)
        if request.GET:
            raise UnknownFieldError(set(request.GET.keys()))
        result = dataset_service.get_version_file(actor, str(version_id), str(file_path), expected_project_id=str(project_id), expected_dataset_id=str(dataset_id))
        mode = result.get('mode', 'unavailable')

        if mode == 'presigned':
            return H.json_response({
                'path': result.get('path'),
                'size_bytes': result.get('size_bytes'),
                'blob_hash': result.get('blob_hash'),
                'mime_type': result.get('mime_type'),
                'created_at': _serialize_time(result.get('created_at')),
                'mode': 'presigned',
                'presigned_url': result.get('presigned_url', ''),
                'expires_seconds': 600,
            })

        # mode == 'unavailable'
        return H.json_response({
            'path': result.get('path'),
            'size_bytes': result.get('size_bytes'),
            'blob_hash': result.get('blob_hash'),
            'created_at': _serialize_time(result.get('created_at')),
            'mode': 'unavailable',
            'reason': result.get('reason', 'unknown'),
        }, status=404)

    except TrainingCoreError as exc:
        return H.from_exception(exc)


def version_diff(request: HttpRequest, dataset_id) -> JsonResponse:
    """对比两个数据集版本的差异。"""
    try:
        actor = H.require_actor(request)
        from_id = request.GET.get('from', '') or ''
        to_id = request.GET.get('to', '') or ''
        if not from_id or not to_id:
            return H.json_response({'error': 'from 和 to 参数必填'}, status=400)
        result = dataset_service.diff_versions(
            actor,
            str(dataset_id),
            from_version_id=from_id,
            to_version_id=to_id,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def version_diff_blob(request: HttpRequest, dataset_id) -> JsonResponse:
    """GET /datasets/<id>/diff/blob?from_hash=<sha>&to_hash=<sha>

    返回 unified diff 文本（文本文件）或 mode=binary/too_large（二进制/超大文件）。
    """
    try:
        actor = H.require_actor(request)
        from_hash = request.GET.get('from_hash', '') or ''
        to_hash = request.GET.get('to_hash', '') or ''
        if not from_hash or not to_hash:
            return H.json_response({'error': 'from_hash 和 to_hash 参数必填'}, status=400)
        result = dataset_service.diff_blob(
            actor,
            str(dataset_id),
            from_hash=from_hash,
            to_hash=to_hash,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _branch_to_response(branch) -> dict:
    """把分支对象（dict 或模型实例）序列化为响应 dict。"""
    if isinstance(branch, dict):
        created_at = branch.get('created_at')
        return {
            'id': str(branch.get('id') or ''), 'name': branch.get('name') or '',
            'parent_version_id': str(branch.get('parent_version_id') or '') or None,
            'head_version_id': str(branch.get('head_version_id') or '') or None,
            'is_locked': bool(branch.get('is_locked')),
            'created_by_id': branch.get('created_by_id'),
            'created_at': _serialize_time(created_at),
        }
    return {
        'id': str(branch.id or ''),
        'name': branch.name or '',
        'parent_version_id': str(branch.parent_version_id or '') or None,
        'head_version_id': str(branch.head_version_id or '') or None,
        'is_locked': bool(branch.is_locked),
        'created_by_id': branch.created_by_id,
        'created_at': branch.created_at.isoformat() if branch.created_at else None,
    }


def _tag_to_response(tag) -> dict:
    """把标签对象（dict 或模型实例）序列化为响应 dict。"""
    if isinstance(tag, dict):
        created_at = tag.get('created_at')
        return {
            'id': str(tag.get('id') or ''),
            'dataset_id': str(tag.get('dataset_id') or ''),
            'version_id': str(tag.get('version_id') or ''),
            'name': tag.get('name') or '', 'message': tag.get('message') or '',
            'is_locked': bool(tag.get('is_locked')),
            'created_by_id': tag.get('created_by_id'),
            'created_at': _serialize_time(created_at),
        }
    return {
        'id': str(tag.id or ''),
        'dataset_id': str(tag.dataset_id or ''),
        'version_id': str(tag.version_id or ''),
        'name': tag.name or '',
        'message': tag.message or '',
        'is_locked': bool(tag.is_locked),
        'created_by_id': tag.created_by_id,
        'created_at': tag.created_at.isoformat() if tag.created_at else None,
    }


def list_branches(request: HttpRequest, dataset_id) -> JsonResponse:
    """GET /datasets/<id>/branches —— 列出数据集的所有分支。"""
    try:
        actor = H.require_actor(request)
        page, page_size = H.parse_pagination(request)
        items = dataset_service.list_branches(actor, str(dataset_id))
        total = len(items)
        rows = items[(page - 1) * page_size:page * page_size]
        return H.paginated_response(
            [_branch_to_response(row) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_branch(request: HttpRequest, dataset_id) -> JsonResponse:
    """POST /datasets/<id>/branches —— 创建新分支。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'parent_version_id'},
            required={'name'},
        )
        name = parse_str(body['name'], 'name', max_length=100)
        parent_version_id = parse_optional_str(body, 'parent_version_id', max_length=64)
        branch = dataset_service.create_branch(
            actor,
            str(dataset_id),
            name=name,
            parent_version_id=parent_version_id,
        )
        return H.json_response(_branch_to_response(branch), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_branch(request: HttpRequest, dataset_id, branch_id) -> JsonResponse:
    """POST /datasets/<id>/branches/<branch_id>/delete —— 删除分支。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = dataset_service.delete_branch(actor, str(branch_id), approval_token=token)
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def lock_branch(request: HttpRequest, dataset_id, branch_id) -> JsonResponse:
    """POST /datasets/<id>/branches/<branch_id>/lock —— 锁定/解锁分支。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'locked'})
        locked = bool(body.get('locked', True))
        dataset_service.lock_branch(actor, str(branch_id), locked=locked)
        return H.json_response({'locked': locked})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def merge_branch(request: HttpRequest, dataset_id) -> JsonResponse:
    """POST /datasets/<id>/branches/merge —— 合并分支。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'source_branch_id', 'target_branch_id', 'version', 'allow_conflicts'},
            required={'source_branch_id', 'target_branch_id'},
        )
        source_branch_id = parse_str(body['source_branch_id'], 'source_branch_id', max_length=64)
        target_branch_id = parse_str(body['target_branch_id'], 'target_branch_id', max_length=64)
        version = parse_optional_str(body, 'version', max_length=100) or 'merge'
        allow_conflicts = bool(body.get('allow_conflicts', False))
        result = dataset_service.merge_branch(
            actor,
            str(dataset_id),
            source_branch_id=source_branch_id,
            target_branch_id=target_branch_id,
            version=version,
            allow_conflicts=allow_conflicts,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_tags(request: HttpRequest, dataset_id) -> JsonResponse:
    """GET /datasets/<id>/tags —— 列出数据集的所有标签。"""
    try:
        actor = H.require_actor(request)
        items = dataset_service.list_tags(actor, str(dataset_id))
        rows = list(items) if not isinstance(items, list) else items
        return H.paginated_response([_tag_to_response(row) for row in rows])
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_tag(request: HttpRequest, dataset_id) -> JsonResponse:
    """POST /datasets/<id>/tags —— 创建新标签。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'version_id', 'name', 'message', 'is_locked'},
            required={'version_id', 'name'},
        )
        version_id = parse_str(body['version_id'], 'version_id', max_length=64)
        name = parse_str(body['name'], 'name', max_length=100)
        message = parse_optional_str(body, 'message', max_length=500) or ''
        is_locked = bool(body.get('is_locked', False))
        tag = dataset_service.create_tag(
            actor,
            str(dataset_id),
            version_id=version_id,
            name=name,
            message=message,
            is_locked=is_locked,
        )
        return H.json_response(_tag_to_response(tag), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_tag(request: HttpRequest, dataset_id, tag_id) -> JsonResponse:
    """POST /datasets/<id>/tags/<tag_id>/delete —— 删除标签。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = dataset_service.delete_tag(actor, str(tag_id), approval_token=token)
        return H.json_response(result, status=200 if result.get('deleted') else 202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_dataset_detail(request: HttpRequest, dataset_id) -> JsonResponse:
    """GET /datasets/<id> —— 获取数据集详情。"""
    try:
        actor = H.require_actor(request)
        result = dataset_service.get_dataset_detail(actor, str(dataset_id))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_datasets',
    'create_dataset',
    'reserve_dataset',
    'create_dataset_version',
    'list_dataset_versions',
    'prepare_upload',
    'git_push_status',
    'sftp_status',
    'sftp_commit',
    'prepare_directory_upload',
    'prepare_directory_file_upload',
    'complete_directory_upload',
    'commit_upload',
    'get_dataset_version',
    'get_dataset_detail',
    'delete_dataset',
    'delete_dataset_version',
    'version_tree',
    'version_file',
    'version_diff',
    'version_diff_blob',
    'list_branches',
    'create_branch',
    'delete_branch',
    'lock_branch',
    'merge_branch',
    'list_tags',
    'create_tag',
    'delete_tag',
)
