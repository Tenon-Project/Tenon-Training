"""用户额度 HTTP 边界必须在解析阶段拒绝越界查询。"""
from __future__ import annotations

from types import SimpleNamespace

from django.test import RequestFactory

from backend.api.pools import get_quota_catalog, get_quota_overview


def _request(path: str, query: dict[str, str]):
    request = RequestFactory().get(path, query)
    request.context = SimpleNamespace(
        principal=SimpleNamespace(
            is_anonymous=False, user_id=9, username='admin', is_superuser=True,
        ),
    )
    return request


def test_catalog_rejects_unknown_query_fields_before_aggregation():
    response = get_quota_catalog(_request('/quota-catalog', {'unexpected': '1'}))
    assert response.status_code == 400


def test_overview_requires_both_typed_scope_fields():
    response = get_quota_overview(_request('/quota-overview', {'userId': '7'}))
    assert response.status_code == 400


def test_overview_rejects_unknown_query_fields():
    response = get_quota_overview(_request('/quota-overview', {
        'userId': '7',
        'projectId': '11111111-1111-4111-8111-111111111111',
        'admin': 'true',
    }))
    assert response.status_code == 400
