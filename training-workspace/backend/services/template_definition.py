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
    """Validate the signed, displayable facts for a Runtime template.

    The definition is intentionally separate from ``runtime_defaults``.  The
    latter is consumed by the Runtime control path and has a different strict
    schema; these fields describe the release package shown by the admin UI.
    An empty mapping is the explicit legacy value for packages published
    before this metadata was added.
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
