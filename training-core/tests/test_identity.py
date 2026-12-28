"""用户摘要缺失时的隐私安全 fallback。"""

from __future__ import annotations

import pytest


def test_user_summary_does_not_turn_internal_id_into_display_name():
    """摘要缺失时展示名留空，不得把内部用户编号当作展示名。"""
    from backend.services.identity import _normalize_user_summary

    result = _normalize_user_summary(190732, {})

    assert result['display_name'] == ''
    assert result['id'] == 190732


def test_user_summary_map_uses_one_scoped_batch_and_keeps_denied_users_redacted(monkeypatch) -> None:
    """重复用户仅请求一次，宿主未授权的用户不回显内部编号。"""
    import backend
    from backend.services.identity import user_summary_map

    calls = []

    def summaries(ids: list[int]) -> dict[int, dict[str, object]]:
        """返回宿主允许展示的身份子集。"""
        calls.append(tuple(ids))
        return {7: {'userName': 'owner'}, 99: {'userName': 'unrequested'}}

    monkeypatch.setattr(backend, 'get_user_summaries', summaries)
    result = user_summary_map([7, 7, 8])
    assert calls == [(7, 8)]
    assert set(result) == {7, 8}
    assert result[7]['display_name'] == 'owner'
    assert result[8]['display_name'] == ''


def test_commit_author_summary_uses_explicit_display_name_but_never_email(monkeypatch):
    """提交作者摘要只取显式展示名，邮箱与未请求的用户一律不返回。"""
    import backend
    from backend.services.identity import commit_author_summary_map

    calls = []
    def summaries(ids):
        """记录被请求的用户标识并返回可控的用户摘要。

        Args:
            ids: 待查询的用户标识列表。

        Returns:
            dict[int, dict[str, object]]: 按用户标识索引的摘要字典。
        """
        calls.extend(ids)
        return {
            7: {'username': 'alice', 'email': 'private@example.invalid', 'avatar': '/avatar/alice'},
            8: {'display_name': 'Admin'},
            9: {'email': 'hidden@example.invalid'},
            10: {'display_name': 'hidden@example.invalid'},
            99: {'display_name': 'unrequested'},
        }

    monkeypatch.setattr(backend, 'get_user_summaries', summaries)
    result = commit_author_summary_map([7, 8, 9, 10, 11])
    assert calls == [7, 8, 9, 10, 11]
    assert result == {
        7: {'username': 'alice', 'avatar': '/avatar/alice'},
        8: {'username': 'Admin', 'avatar': ''},
    }
    assert 'email' not in str(result)


@pytest.mark.unit
def test_project_detail_batches_distinct_identity_summaries(monkeypatch):
    """与列表一致，项目详情用一次同权限宿主批量读；未返回身份仍不展示内部编号。"""
    from datetime import datetime, timezone
    from decimal import Decimal
    import backend
    from backend.api.projects import _project_dto_to_response
    from backend.dtos import ProjectDTO

    calls = []

    def summaries(ids):
        """记录被请求的用户标识并返回仅含归属人的摘要。

        Args:
            ids: 待查询的用户标识序列。

        Returns:
            dict[int, dict[str, object]]: 按用户标识索引的摘要字典。
        """
        calls.append(tuple(ids))
        return {7: {'userName': 'owner'}}

    monkeypatch.setattr(backend, 'get_user_summaries', summaries)
    # 未调用单个摘要 Port；它仍会走宿主审计，且不应重复读。
    monkeypatch.setattr(backend, 'get_user_summary', lambda user_id: summaries([user_id]).get(user_id))
    now = datetime.now(timezone.utc)
    dto = ProjectDTO(
        id='p', name='project', slug='project', description='', owner_user_id=7,
        group_id=None, budget_source_user_id=8, pool_total_gpu_hours=Decimal(2),
        pool_used_gpu_hours=Decimal(0), pool_reserved_gpu_hours=Decimal(0),
        agent_auto_approve_threshold_gpu_hours=None, archived=False, over_committed=False,
        default_image='', created_by_id=7, created_at=now, updated_at=now,
    )
    response = _project_dto_to_response(dto)
    assert calls == [(7, 8)]
    assert response['created_by']['display_name'] == 'owner'
    assert response['budget_source']['display_name'] == ''
    assert response['budget_source_username'] == ''
