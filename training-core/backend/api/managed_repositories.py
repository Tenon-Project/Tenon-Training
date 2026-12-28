"""项目托管代码仓库的 HTTP 视图：能力查询、操作详情、操作列表与重试。"""

from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..managed_repository_contracts import canonical_id, positive
from ..services import managed_repositories as service
from . import _helpers as H


def _query(request: HttpRequest) -> None:
    """拒绝任何查询参数，保证这些端点只接受路径参数。

    Raises:
        UnknownFieldError: 请求携带了未知查询参数。
    """
    if request.GET:
        raise UnknownFieldError(set(request.GET.keys()))


def capabilities(request: HttpRequest, project_id: object) -> JsonResponse:
    """查询项目的托管代码仓库能力。

    Args:
        request: 当前 HTTP 请求。
        project_id: 目标项目 ID。

    Returns:
        项目托管仓库能力快照；参数非法或无权限时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        _query(request)
        project_id = canonical_id(str(project_id))
        return H.json_response(service.capabilities(actor, project_id=project_id))
    except TrainingCoreError as error:
        return H.from_exception(error)


def detail(request: HttpRequest, project_id: object, operation_id: object):
    """读取单个托管仓库操作的详情。

    Args:
        request: 当前 HTTP 请求。
        project_id: 目标项目 ID。
        operation_id: 托管仓库操作 ID。

    Returns:
        操作详情；参数非法或无权限时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        _query(request)
        return H.json_response(service.read(actor, project_id=canonical_id(str(project_id)), operation_id=canonical_id(str(operation_id))))
    except TrainingCoreError as error:
        return H.from_exception(error)


def operations(request: HttpRequest, project_id: object):
    """分页列出项目的托管仓库操作。

    Args:
        request: 当前 HTTP 请求，仅允许 ``page`` 查询参数。
        project_id: 目标项目 ID。

    Returns:
        操作分页列表；页码非法、含未知参数或无权限时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        if set(request.GET.keys()) - {'page'}:
            raise UnknownFieldError(set(request.GET.keys()) - {'page'})
        values = request.GET.getlist('page')
        raw = values[0] if len(values) == 1 else '1' if not values else ''
        if not raw.isascii() or not raw.isdecimal() or raw.startswith('0') or len(raw) > 5 or not 1 <= int(raw) <= 10_000:
            raise ValidationError(code='training.repository.invalid_page')
        return H.json_response(service.list_operations(actor, project_id=canonical_id(str(project_id)), page=int(raw)))
    except TrainingCoreError as error:
        return H.from_exception(error)


def retry(request: HttpRequest, project_id: object, operation_id: object):
    """按乐观锁版本号重试失败的托管仓库操作。

    Args:
        request: 当前 HTTP 请求，请求体必须携带 ``expected_version``。
        project_id: 目标项目 ID。
        operation_id: 待重试的操作 ID。

    Returns:
        202 受理响应；版本号非法或无权限时返回错误响应。
    """
    try:
        actor = H.require_actor(request)
        _query(request)
        body = H.parse_request_body(request, allowed={'expected_version'}, required={'expected_version'})
        return H.json_response(service.retry(actor, project_id=canonical_id(str(project_id)), operation_id=canonical_id(str(operation_id)),
            expected_version=positive(body['expected_version'])), status=202)
    except TrainingCoreError as error:
        return H.from_exception(error)
