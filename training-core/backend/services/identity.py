"""训练插件展示身份快照规范化服务。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping


def _normalize_user_summary(user_id: int, raw: object) -> dict[str, object]:
    """把宿主用户摘要规范化为插件内部展示结构。

    Args:
        user_id: 用户 ID。
        raw: 宿主返回的原始摘要（可能为 None 或字段不全）。

    Returns:
        含 ``username`` / ``real_name`` / ``display_name`` / ``email`` /
        ``avatar`` 的规范化字典。
    """
    source: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}
    username = str(source.get('userName') or source.get('username') or '').strip()
    real_name = str(source.get('realName') or source.get('real_name') or '').strip()
    email = str(source.get('email') or '').strip()
    # 宿主可能因最终用户权限而不返回跨用户摘要。此时不能把内部数值
    # user_id 当作可见名称回显给前端；由各页面的 i18n fallback 呈现中性名称。
    display_name = str(source.get('display_name') or '').strip() or real_name or username or email
    return {
        'id': int(user_id),
        'username': username,
        'real_name': real_name,
        'display_name': display_name,
        'email': email,
        'avatar': str(source.get('avatar') or '').strip(),
    }


def user_summary(user_id: int) -> dict[str, object]:
    """通过宿主公共用户端口返回稳定的可展示身份快照。"""
    from .. import get_user_summary

    return _normalize_user_summary(int(user_id), get_user_summary(int(user_id)))


def active_user_summaries() -> list[dict[str, object]]:
    """通过宿主通用用户 Port 获取可用用户，不访问宿主 ORM 或 HTTP 内部接口。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        return []
    try:
        rows = plugin.host_list_active_users() or []
    except Exception:
        return []
    summaries: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_id = row.get('id') or row.get('user_id')
        try:
            user_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        summaries.append(_normalize_user_summary(user_id, row))
    return summaries


def user_summary_map(user_ids: Iterable[int], *, include_contact: bool = False) -> dict[int, dict[str, object]]:
    """批量规范化用户快照，并对重复 ID 去重。"""
    from .. import get_user_summaries

    requested = sorted({int(value) for value in user_ids if value is not None})
    if not requested:
        return {}
    summaries = (get_user_summaries(requested, presentation_only=False) if include_contact
                 else get_user_summaries(requested))
    return {
        user_id: _normalize_user_summary(user_id, summaries.get(user_id))
        for user_id in requested
    }


def commit_author_summary_map(user_ids: Iterable[int]) -> dict[int, dict[str, str]]:
    """返回宿主授权的用户名或显式显示名，绝不回退到邮箱。

    用于代码提交作者展示：没有用户名且显示名缺失或形似邮箱时跳过该
    用户，避免把内部邮箱暴露到公共界面。

    Args:
        user_ids: 待解析的用户 ID 集合。

    Returns:
        ``user_id -> {username, avatar}`` 映射。
    """
    from .. import get_user_summaries

    requested = sorted({int(value) for value in user_ids if value is not None})
    if not requested:
        return {}
    summaries = get_user_summaries(requested)
    result = {}
    for user_id in requested:
        raw = summaries.get(user_id)
        if not isinstance(raw, Mapping):
            continue
        username = str(raw.get('userName') or raw.get('username') or '').strip()
        public_name = str(raw.get('display_name') or '').strip()
        if not username and (not public_name or '@' in public_name):
            continue
        result[user_id] = {
            'username': username or public_name,
            'avatar': str(raw.get('avatar') or '').strip() if username else '',
        }
    return result


def node_summary_map(node_uuids: Iterable[str]) -> dict[str, dict[str, object]]:
    """通过宿主公共节点端口解析节点名称和在线状态。"""
    from .. import _get_plugin

    requested = {str(value).strip() for value in node_uuids if str(value).strip()}
    if not requested:
        return {}
    plugin = _get_plugin()
    if plugin is None:
        return {}
    try:
        nodes = plugin.get_nodes(online_only=False)
    except Exception:
        return {}
    result: dict[str, dict[str, object]] = {}
    for node in nodes:
        node_uuid = str(node.node_id or '').strip()
        if node_uuid not in requested:
            continue
        result[node_uuid] = {
            'uuid': node_uuid,
            'name': str(node.name or node_uuid),
            'online': node.status == 'online',
        }
    return result


__all__ = ('active_user_summaries', 'node_summary_map', 'user_summary', 'user_summary_map')
