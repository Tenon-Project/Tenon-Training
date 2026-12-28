"""管理员专用的可信基础镜像目录与脱敏后的增量构建反馈路由。"""
from src.plugin_sdk.optional_member import has_optional_member
import json
import re
from uuid import UUID

from ..exceptions import (
    TrainingWorkspaceError, WorkspaceDependencyUnavailable, WorkspaceForbidden,
    WorkspaceProtocolError, WorkspaceValidationError,
)
from ..repositories.environment_build import EnvironmentBuildRepository
from ..repositories.environment import EnvironmentRepository
from ..services.environment_worker import STAGES, builder_request
from . import _helpers as H


# 受支持的构建架构，以及 BuildKit 步骤行与三段式版本号的白名单正则。
_ARCHES = ("x86_64", "arm64", "loongarch64")
_STEP = re.compile(r"BuildKit #[0-9]{1,5} (?:DONE(?: [0-9.]+s)?|CACHED|ERROR)")
_VERSION = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}")


def _admin(request):
    """校验请求方为已登录的系统管理员。"""
    actor = H.require_actor(request)
    if not actor.is_superuser:
        raise WorkspaceForbidden("仅系统管理员可以查看工作区构建")


def _number(value, minimum, maximum):
    """把查询参数解析为限定区间内的整数，非法取值一律拒绝。"""
    if type(value) is not str or not value.isascii() or not value.isdigit() or len(value) > 3:
        raise WorkspaceValidationError("构建查询参数无效")
    value = int(value)
    if not minimum <= value <= maximum:
        raise WorkspaceValidationError("构建查询参数无效")
    return value


def _build_id(value):
    """把构建标识规范化为 UUID 字符串，非法取值拒绝。"""
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        raise WorkspaceValidationError("构建标识无效")


def environment_build_detail(request, build_id, *args, **kwargs):
    """返回单次构建的详情，与当前草稿配置对照展示。"""
    try:
        _admin(request)
        if request.GET:
            raise WorkspaceValidationError("构建详情不接受查询参数")
        bid = _build_id(build_id)
        plugin = H.plugin_service()
        data = plugin.ctx.data
        draft = EnvironmentRepository(data).read()["draft"]
        return H.success(EnvironmentBuildRepository(data).detail(bid, draft=draft))
    except TrainingWorkspaceError as error:
        return H.failure(error)


def environment_build_logs(request, build_id, *args, **kwargs):
    """按架构与尝试序号增量拉取脱敏后的构建日志行。

    Args:
        request: 须携带 arch、attempt、cursor 三个查询参数的 GET 请求。
        build_id: 构建标识。

    Returns:
        含日志行、下一游标与是否结束的响应；行内容受白名单正则约束。

    Raises:
        WorkspaceValidationError: 查询参数缺失、重复或越界时抛出。
        WorkspaceDependencyUnavailable: 构建日志服务不可用时抛出。
        WorkspaceProtocolError: 构建任务标识不一致或日志格式非法时抛出。
    """
    try:
        _admin(request)
        bid = _build_id(build_id)
        query = request.GET
        names = {"arch", "attempt", "cursor"}
        if set(query) != names or (has_optional_member(query, lambda member: member.getlist) and any(len(query.getlist(k)) != 1 for k in names)):
            raise WorkspaceValidationError("构建查询参数无效")
        arch = query["arch"]
        if arch not in _ARCHES:
            raise WorkspaceValidationError("构建架构无效")
        number = _number(query["attempt"], 1, 30)
        cursor = _number(query["cursor"], 0, 128)
        plugin = H.plugin_service()
        task = EnvironmentBuildRepository(plugin.ctx.data).attempt(bid, arch, number)
        job = f"{bid}:{arch}:{number}"
        if job != task.fields.get("builder_job_id"):
            raise WorkspaceProtocolError("构建任务标识不一致")
        response = builder_request(plugin, method="GET", path=f"/jobs/{job}/logs",
                                   params=(("cursor", str(cursor)),))
        terminal = task.fields["state"] in ("succeeded", "failed")
        if response.status_code == 404 and cursor == 0:
            # 已入队的尝试可能尚未抵达构建器。
            return H.success({"lines": [], "next_cursor": 0, "done": terminal})
        if response.status_code == 409:
            raise WorkspaceValidationError("日志位置已变化，请重新读取")
        if response.status_code != 200:
            raise WorkspaceDependencyUnavailable("构建日志暂不可用")
        try:
            result = json.loads(response.text)
            lines, next_cursor, done = result["lines"], result["next_cursor"], result["done"]
            if (result["job_id"] != job or type(lines) is not list or len(lines) > 32
                    or type(next_cursor) is not int or cursor + len(lines) != next_cursor or next_cursor > 128
                    or type(done) is not bool or any(type(line) is not str or len(line) > 128
                    or (line not in STAGES and not _STEP.fullmatch(line)) for line in lines)):
                raise ValueError()
        except (TypeError, KeyError, ValueError):
            raise WorkspaceProtocolError("构建日志格式无效")
        return H.success({"lines": lines, "next_cursor": next_cursor, "done": done})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def environment_catalog(request, *args, **kwargs):
    """列出可信基础镜像目录，可按架构与版本号关键字过滤并分页。

    Args:
        request: GET 请求，可选 arch、kind、q、page 查询参数且不可重复。

    Returns:
        含各架构版本清单的响应；带查询参数时额外返回过滤后的分页条目。

    Raises:
        WorkspaceValidationError: 查询参数非法或重复时抛出。
        WorkspaceDependencyUnavailable: 镜像目录服务不可用时抛出。
        WorkspaceProtocolError: 目录响应结构或版本号格式非法时抛出。
    """
    try:
        _admin(request)
        query = request.GET
        if (set(query) - {"arch", "kind", "q", "page"}
                or any(len(query.getlist(key)) != 1 for key in query)):
            raise WorkspaceValidationError("版本目录查询参数无效")
        arch, kind, keyword = query.get("arch"), query.get("kind", "code_server"), query.get("q", "")
        if (arch is not None and arch not in _ARCHES or kind != "code_server"
                or type(keyword) is not str or len(keyword) > 32 or not re.fullmatch(r"[0-9.]*", keyword)):
            raise WorkspaceValidationError("版本目录查询参数无效")
        page = _number(query.get("page", "1"), 1, 100)
        response = builder_request(H.plugin_service(), method="GET", path="/catalog")
        if response.status_code != 200:
            raise WorkspaceDependencyUnavailable("可信基础镜像目录暂不可用")
        try:
            result = json.loads(response.text)["architectures"]
            if type(result) is not dict or set(result) != set(_ARCHES):
                raise ValueError()
            for items in result.values():
                if (type(items) is not list or len(items) > 256 or len(set(items)) != len(items)
                        or any(type(item) is not str or not _VERSION.fullmatch(item) for item in items)):
                    raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise WorkspaceProtocolError("可信基础镜像目录格式无效")
        if not query:
            return H.success({"architectures": result})
        arches = (arch,) if arch else _ARCHES
        items = [{"arch": target, "version": version} for target in arches
                 for version in result[target] if keyword in version]
        return H.success({"architectures": result, "items": items[(page - 1)*50:page*50],
                          "page": page, "total": len(items)})
    except TrainingWorkspaceError as error:
        return H.failure(error)
