"""TensorBoard 会话 HTTP API。

提供会话创建、查询、停止、延长、访问时间更新等操作。
权限：``tensorboard.read`` / ``tensorboard.admin``。
所有写操作要求项目成员；路径前缀严格校验，禁止路径穿越。
"""
from __future__ import annotations

import uuid
from urllib.parse import parse_qsl, urlencode

from src.plugin_sdk.http import HttpRequest, HttpResponse, JsonResponse

from ..exceptions import TrainingCoreError
from ..serializers import parse_int, parse_optional_str, parse_optional_uuid
from .. import _require_plugin
from ..services import tensorboard_http_live_v3 as session_live
from . import _helpers as H


def create_tensorboard_session(request: HttpRequest, project_id) -> JsonResponse:
    """为 run/job 创建一个 TensorBoard 会话。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'run_id', 'job_id', 'logdir_object_prefix',
                'expires_seconds',
            },
            required={'logdir_object_prefix'},
        )
        return H.json_response(
            session_live.service(_require_plugin()).create(
                actor,
                project_id=str(project_id),
                run_id=parse_optional_uuid(body.get('run_id'), 'run_id'),
                job_id=parse_optional_uuid(body.get('job_id'), 'job_id'),
                logdir_object_prefix=parse_optional_str(body, 'logdir_object_prefix', max_length=500) or '',
                expires_seconds=(
                    parse_int(body.get('expires_seconds'), 'expires_seconds', minimum=60)
                    if body.get('expires_seconds') is not None
                    else 4 * 3600
                ),
                idempotency_key=str(
                    request.META.get('HTTP_IDEMPOTENCY_KEY') or uuid.uuid4()
                ),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_tensorboard_sessions(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目内 TensorBoard 会话。"""
    try:
        actor = H.require_actor(request)
        run_id = request.GET.get('run_id') or None
        job_id = request.GET.get('job_id') or None
        status = request.GET.get('status') or None
        limit_param = request.GET.get('limit') or '100'
        limit = 100
        try:
            limit = int(limit_param)
        except (TypeError, ValueError):
            pass
        return H.json_response(
            session_live.service(_require_plugin()).list(
                actor,
                project_id=str(project_id),
                run_id=run_id,
                job_id=job_id,
                status=status,
                limit=limit,
            )["items"]
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_tensorboard_session(request: HttpRequest, session_id) -> JsonResponse:
    """读取单个 TensorBoard 会话详情。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(
            session_live.service(_require_plugin()).get(actor, str(session_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_tensorboard_session_proxy_info(request: HttpRequest, session_id) -> JsonResponse:
    """获取 TensorBoard 会话访问状态与摄取摘要。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(
            session_live.service(_require_plugin()).proxy_info(actor, str(session_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_tensorboard_proxy_ticket(request: HttpRequest, session_id) -> JsonResponse:
    """为已授权 iframe 访问签发短期代理票据。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(
            session_live.service(_require_plugin()).issue_proxy_ticket(actor, str(session_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _proxy_request_headers(request: HttpRequest) -> tuple[tuple[str, str], ...]:
    """提取允许转发给 TensorBoard 的浏览器请求头。"""
    names = (
        ('HTTP_ACCEPT', 'Accept'),
        ('HTTP_ACCEPT_ENCODING', 'Accept-Encoding'),
        ('HTTP_ACCEPT_LANGUAGE', 'Accept-Language'),
        ('CONTENT_TYPE', 'Content-Type'),
        ('HTTP_IF_MODIFIED_SINCE', 'If-Modified-Since'),
        ('HTTP_IF_NONE_MATCH', 'If-None-Match'),
        ('HTTP_RANGE', 'Range'),
        ('HTTP_USER_AGENT', 'User-Agent'),
    )
    return tuple(
        (header_name, str(request.META[meta_name]))
        for meta_name, header_name in names
        if request.META.get(meta_name)
    )


def proxy_tensorboard_session(
    request: HttpRequest,
    session_id: object,
    proxy_path: str = '',
) -> HttpResponse | JsonResponse:
    """使用短期票据或路径限定 Cookie 代理 TensorBoard。"""
    safe_session_id = str(session_id)
    cookie_name = session_live.proxy_cookie_name(safe_session_id)
    query_token = str(request.GET.get('proxy_token') or '').strip()
    raw_token = query_token or str(request.COOKIES.get(cookie_name) or '').strip()
    query_pairs = tuple(
        (key, value)
        for key, value in parse_qsl(
            str(request.META.get('QUERY_STRING') or ''),
            keep_blank_values=True,
        )
        if key != 'proxy_token'
    )
    try:
        upstream = session_live.proxy_request(
            _require_plugin(),
            session_id=safe_session_id,
            raw_token=raw_token,
            method=request.method,
            proxy_path=str(proxy_path or ''),
            query_string=urlencode(query_pairs, doseq=True),
            headers=_proxy_request_headers(request),
            body=request.body if request.method not in {'GET', 'HEAD'} else b'',
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)

    response = HttpResponse(
        content=bytes(upstream.content or b''),
        status=int(upstream.status_code),
    )
    for name, value in tuple(upstream.headers or ()):
        response[str(name)] = str(value)
    if raw_token:
        cookie_path = f'{session_live.tensorboard_proxy_base_path(safe_session_id)}/'
        response.set_cookie(
            cookie_name,
            raw_token,
            max_age=session_live.PROXY_GRANT_TTL_SECONDS,
            path=cookie_path,
            secure=bool(request.is_secure()),
            httponly=True,
            samesite='Strict',
        )
    return response


def touch_tensorboard_session(request: HttpRequest, session_id) -> JsonResponse:
    """更新会话最近访问时间。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(
            session_live.service(_require_plugin()).touch(actor, str(session_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def stop_tensorboard_session(request: HttpRequest, session_id) -> JsonResponse:
    """停止 TensorBoard 会话。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(
            session_live.service(_require_plugin()).stop(actor, str(session_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def extend_tensorboard_session(request: HttpRequest, session_id) -> JsonResponse:
    """延长会话过期时间。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'expires_seconds'},
            required={'expires_seconds'},
        )
        return H.json_response(
            session_live.service(_require_plugin()).extend(
                actor,
                str(session_id),
                expires_seconds=parse_int(body['expires_seconds'], 'expires_seconds', minimum=60),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)
