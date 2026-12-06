from src.plugin_sdk.runtime import get_invocation_delegation_id, get_invocation_project_ids

from .exceptions import IDORError


def require_project_scope(project_id: str) -> None:
    """校验当前宿主委托中的项目范围。"""
    if get_invocation_delegation_id() and str(project_id) not in get_invocation_project_ids():
        raise IDORError('项目不在调用委托范围内')
