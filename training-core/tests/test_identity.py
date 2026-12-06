"""用户摘要缺失时的隐私安全 fallback。"""

from __future__ import annotations


def test_user_summary_does_not_turn_internal_id_into_display_name():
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
