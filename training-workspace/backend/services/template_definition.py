"""运行时模板可展示定义的校验。

集中校验发行包在管理界面展示的元信息，与运行时默认值 schema 相互独立。
"""
from __future__ import annotations

import re
from collections.abc import Mapping

from ..exceptions import WorkspaceProtocolError


_FIELDS = frozenset({
    "lifecycle",
    "startup_command",
    "health_check_path",
    "editor",
    "code_repository_integration",
})
_LIFECYCLES = frozenset({"persistent", "ephemeral"})
_EDITOR = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_HEALTH_PATH = re.compile(
    r"^/(?:[A-Za-z0-9._~-]+/)*[A-Za-z0-9._~-]+/?$"
)
_MAX_STARTUP_COMMAND_LENGTH = 512


def validate_template_definition(value: object) -> dict[str, object]:
    """校验运行时模板已签名、可展示的定义事实。

    该定义有意与 ``runtime_defaults`` 分离：后者由运行时控制路径消费，采用
    不同的严格 schema；这里的字段描述的是管理界面展示的发行包元信息。
    空映射是本元信息引入之前发布的发行包的显式旧值。

    Args:
        value: 待校验的定义映射。

    Returns:
        校验并归一后的定义字典；输入为空映射时返回空字典。

    Raises:
        WorkspaceProtocolError: 定义非映射、字段集合、生命周期、启动命令、
            健康检查路径、编辑器标识或仓库集成标志不合法时抛出。
    """
    if not isinstance(value, Mapping):
        raise WorkspaceProtocolError("Workspace Runtime template definition is invalid")
    if not value:
        return {}
    if set(value) != _FIELDS:
        raise WorkspaceProtocolError(
            "Workspace Runtime template definition fields are invalid"
        )

    lifecycle = value["lifecycle"]
    startup_command = value["startup_command"]
    health_check_path = value["health_check_path"]
    editor = value["editor"]
    repository_integration = value["code_repository_integration"]
    if lifecycle not in _LIFECYCLES:
        raise WorkspaceProtocolError("Workspace Runtime template lifecycle is invalid")
    if (
        type(startup_command) is not str
        or not startup_command.strip()
        or len(startup_command) > _MAX_STARTUP_COMMAND_LENGTH
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in startup_command)
    ):
        raise WorkspaceProtocolError(
            "Workspace Runtime template startup command is invalid"
        )
    if (
        type(health_check_path) is not str
        or not _HEALTH_PATH.fullmatch(health_check_path)
        or len(health_check_path) > 256
    ):
        raise WorkspaceProtocolError(
            "Workspace Runtime template health check path is invalid"
        )
    if type(editor) is not str or not _EDITOR.fullmatch(editor):
        raise WorkspaceProtocolError("Workspace Runtime template editor is invalid")
    if type(repository_integration) is not bool:
        raise WorkspaceProtocolError(
            "Workspace Runtime template repository integration is invalid"
        )
    return {
        "lifecycle": lifecycle,
        "startup_command": startup_command,
        "health_check_path": health_check_path,
        "editor": editor,
        "code_repository_integration": repository_integration,
    }


__all__ = ["validate_template_definition"]
