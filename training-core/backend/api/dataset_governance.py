"""数据治理与 Lineage HTTP 视图。

提供 Profile、Schema、Quality、Slice 和 Lineage 的 RESTful API 端点。
所有视图通过 ``_helpers`` 统一解析请求体、构建响应和处理异常。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..serializers import parse_int, parse_optional_str, parse_str
from ..schemas.dataset_schema import parse_schema_fields
from ..services import dataset_governance as gov
from . import _helpers as H


def get_latest_profile(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """获取数据集版本的最新画像。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        画像 dict 或空。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        profile = gov.get_latest_profile(actor, str(version_id))
        if profile is None:
            return H.json_response(None)
        return H.json_response(profile)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_profiles(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """列出数据集版本的所有画像历史。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        画像列表。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        profiles = gov.list_profiles(actor, str(version_id))
        return H.json_response({'list': profiles})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_profile_by_id(request: HttpRequest, profile_id) -> JsonResponse:
    """按 ID 获取画像详情。

    Args:
        request: HTTP 请求。
        profile_id: 画像 ID。

    Returns:
        画像 dict。
    """
    try:
        actor = H.require_actor(request)
        profile = gov.get_profile_by_id(actor, str(profile_id))
        return H.json_response(profile)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def build_profile(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """触发数据集版本的画像构建。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 profile_id 和 status。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        result = gov.build_profile(actor, str(version_id))
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_latest_schema(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """获取数据集版本的最新 Schema。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        Schema dict 或空。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        schema = gov.get_latest_schema(actor, str(version_id))
        if schema is None:
            return H.json_response(None)
        return H.json_response(schema)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def infer_schema(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """触发 Schema 推断。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 status。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        result = gov.infer_schema(actor, str(version_id))
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_schema(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """手动设置数据集版本 Schema。

    Args:
        request: HTTP 请求，body 含 fields_json。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        Schema dict。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        body = H.parse_request_body(
            request,
            allowed={'fields_json'},
            required={'fields_json'},
        )
        fields_json = parse_schema_fields(body['fields_json'], max_fields=gov.MAX_COLUMNS_PER_PROFILE)
        schema = gov.set_schema(actor, str(version_id), fields_json)
        return H.json_response(schema, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_quality_rules(request: HttpRequest, dataset_id) -> JsonResponse:
    """列出数据集的质量规则。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。

    Returns:
        规则列表。
    """
    try:
        actor = H.require_actor(request)
        rules = gov.list_quality_rules(actor, str(dataset_id))
        return H.json_response({'list': rules})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_quality_rule(request: HttpRequest, dataset_id) -> JsonResponse:
    """创建数据集质量规则。

    Args:
        request: HTTP 请求，body 含 name/rule_type/scope/config_json/severity/enabled。
        dataset_id: 数据集 ID。

    Returns:
        规则 dict。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'rule_type', 'scope', 'config_json', 'severity', 'enabled'},
            required={'name', 'rule_type'},
        )
        rule = gov.create_quality_rule(
            actor,
            dataset_id=str(dataset_id),
            name=parse_str(body['name'], 'name', max_length=200),
            rule_type=parse_str(body['rule_type'], 'rule_type', max_length=40),
            scope=body.get('scope', 'all'),
            config_json=body.get('config_json', {}),
            severity=body.get('severity', 'warning'),
            enabled=bool(body.get('enabled', True)),
        )
        return H.json_response(rule, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_quality_rule(request: HttpRequest, rule_id) -> JsonResponse:
    """更新质量规则。

    Args:
        request: HTTP 请求，body 含可选更新字段。
        rule_id: 规则 ID。

    Returns:
        更新后的规则 dict。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'scope', 'config_json', 'severity', 'enabled'},
            required=set(),
        )
        rule = gov.update_quality_rule(
            actor,
            str(rule_id),
            name=body.get('name'),
            scope=body.get('scope'),
            config_json=body.get('config_json'),
            severity=body.get('severity'),
            enabled=body.get('enabled'),
        )
        return H.json_response(rule)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_quality_rule(request: HttpRequest, rule_id) -> JsonResponse:
    """删除质量规则。

    Args:
        request: HTTP 请求。
        rule_id: 规则 ID。

    Returns:
        dict 包含 deleted=True。
    """
    try:
        actor = H.require_actor(request)
        result = gov.delete_quality_rule(actor, str(rule_id))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def run_quality_check(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """触发数据集版本的质量检查。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 status。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        result = gov.run_quality_check(actor, str(version_id))
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_quality_results(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """列出数据集版本的质量检查结果。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        结果列表。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        results = gov.list_quality_results(actor, str(version_id))
        return H.json_response({'list': results})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_slices(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """列出数据集版本的切片。

    Args:
        request: HTTP 请求。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        切片列表。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        slices = gov.list_slices(actor, str(version_id))
        return H.json_response({'list': slices})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_slice(request: HttpRequest, dataset_id, version_id) -> JsonResponse:
    """创建数据集版本切片。

    Args:
        request: HTTP 请求，body 含 name/filter_expr/description/sample_count。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        切片 dict。
    """
    try:
        actor = H.require_actor(request)
        gov.require_version_dataset(actor, str(dataset_id), str(version_id))
        body = H.parse_request_body(
            request,
            allowed={'name', 'filter_expr', 'description', 'sample_count'},
            required={'name'},
        )
        sl = gov.create_slice(
            actor,
            str(version_id),
            name=parse_str(body['name'], 'name', max_length=200),
            filter_expr=body.get('filter_expr', ''),
            description=body.get('description', ''),
            sample_count=body.get('sample_count', 0),
        )
        return H.json_response(sl, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_slice(request: HttpRequest, slice_id) -> JsonResponse:
    """删除数据切片。

    Args:
        request: HTTP 请求。
        slice_id: 切片 ID。

    Returns:
        dict 包含 deleted=True。
    """
    try:
        actor = H.require_actor(request)
        result = gov.delete_slice(actor, str(slice_id))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_lineage_graph(request: HttpRequest, project_id) -> JsonResponse:
    """查询项目级血缘图。

    Args:
        request: HTTP 请求，支持 query 参数 source_type/source_id/depth。
        project_id: 项目 ID。

    Returns:
        dict 包含 nodes 和 edges。
    """
    try:
        actor = H.require_actor(request)
        source_type = request.GET.get('sourceType') or None
        source_id = request.GET.get('sourceId') or None
        depth_str = request.GET.get('depth') or '3'
        depth = parse_int(depth_str, 'depth', minimum=1, maximum=10)
        graph = gov.get_lineage_graph(
            actor,
            str(project_id),
            source_type=source_type,
            source_id=source_id,
            depth=depth,
        )
        return H.json_response(graph)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_dataset_lineage(request: HttpRequest, dataset_version_id) -> JsonResponse:
    """从数据集版本出发的下游血缘。

    Args:
        request: HTTP 请求，支持 query 参数 depth。
        dataset_version_id: 数据集版本 ID。

    Returns:
        dict 包含 nodes 和 edges。
    """
    try:
        actor = H.require_actor(request)
        depth_str = request.GET.get('depth') or '3'
        depth = parse_int(depth_str, 'depth', minimum=1, maximum=10)
        graph = gov.get_dataset_lineage(actor, str(dataset_version_id), depth=depth)
        return H.json_response(graph)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_model_lineage(request: HttpRequest, model_version_id) -> JsonResponse:
    """从模型版本追溯上游血缘。

    Args:
        request: HTTP 请求，支持 query 参数 depth。
        model_version_id: 模型版本 ID。

    Returns:
        dict 包含 nodes 和 edges。
    """
    try:
        actor = H.require_actor(request)
        depth_str = request.GET.get('depth') or '3'
        depth = parse_int(depth_str, 'depth', minimum=1, maximum=10)
        graph = gov.get_model_lineage(actor, str(model_version_id), depth=depth)
        return H.json_response(graph)
    except TrainingCoreError as exc:
        return H.from_exception(exc)
