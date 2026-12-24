"""Dataset command references: selected immutable version binding, never shell evaluation."""
from __future__ import annotations

import re
import shlex
from urllib.parse import unquote_to_bytes, quote

from ..exceptions import ValidationError
from ..uuid_identifiers import canonical_uuid_text

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_LABEL = r"(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+"
_PREFIX = r"(?:[A-Za-z0-9_.-]+\=)?"
_PUBLIC = re.compile(rf"({_PREFIX})\{{dataset:({_UUID}):({_LABEL})\}}(.*)", re.ASCII)
_INTERNAL = "{@d"
_PUBLIC_START = "{dataset"


def has_dataset_reference(entrypoint: str, args) -> bool:
    tokens = (entrypoint, *args)
    if any(_PUBLIC_START in value or _INTERNAL in value for value in tokens):
        return True
    if "{" in entrypoint:
        try:
            return any(_PUBLIC_START in token or _INTERNAL in token for token in shlex.split(entrypoint))
        except ValueError:
            return False
    return False


def _invalid() -> ValidationError:
    return ValidationError(
        "数据集命令变量无效：请插入本任务已选择的数据集版本，必要时使用引号保护路径",
        code="training.invalid_dataset_placeholder",
    )


def _valid_suffix(suffix: str) -> bool:
    if not suffix:
        return True
    return suffix.startswith("/") and all(
        part not in ("", ".", "..") and not part.endswith((" ", ".")) and not any(
            ord(character) < 32 or ord(character) == 127 or character in "\\{}$:"
            for character in part
        ) for part in suffix[1:].split("/")
    )


def bind_dataset_command(entrypoint: str, args, selected_versions):
    """Return dispatcher-only command with bound IDs; original saved command is unchanged.

    The reserved internal marker is rejected in submitted commands. Only exact
    selected records, already authorized by the project's repository, can bind.
    """
    args = tuple(args)
    if not has_dataset_reference(entrypoint, args):
        return entrypoint, args
    if any(_INTERNAL in token for token in (entrypoint, *args)):
        raise _invalid()
    try:
        command = shlex.split(entrypoint)
    except ValueError as exc:
        raise _invalid() from exc
    if not command or _PUBLIC_START in command[0] or _INTERNAL in command[0]:
        raise _invalid()
    bindings = {}
    for record in selected_versions:
        key = (canonical_uuid_text(record.dataset_id), record.version)
        value = canonical_uuid_text(record.id)
        if key in bindings and bindings[key] != value:
            raise _invalid()
        bindings[key] = value

    def bind(token: str) -> str:
        if _INTERNAL in token:
            raise _invalid()
        if _PUBLIC_START not in token:
            return token
        match = _PUBLIC.fullmatch(token)
        if not match:
            raise _invalid()
        prefix, dataset_id, encoded, suffix = match.groups()
        if len(encoded) > 1200 or not _valid_suffix(suffix) or _PUBLIC_START in suffix:
            raise _invalid()
        try:
            label = unquote_to_bytes(encoded).decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise _invalid() from exc
        if not label or len(label) > 100:
            raise _invalid()
        # Canonical encoding except percent hex case. No aliases or double decoding.
        canonical = quote(label, safe="-._~")
        normalize = lambda text: re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group(0).upper(), text)
        if normalize(encoded) != normalize(canonical):
            raise _invalid()
        version_id = bindings.get((dataset_id, label))
        if version_id is None:
            raise _invalid()
        return f"{prefix}{{@d:{version_id}}}{suffix}"

    bound_command = shlex.join([command[0], *(bind(token) for token in command[1:])])
    bound_args = tuple(bind(token) for token in args)
    if len(bound_command) > 500:
        raise _invalid()
    # Ensure raw marker is not lost by shell lexical escaping (backslash fragments).
    if _PUBLIC_START in bound_command or any(_PUBLIC_START in token for token in bound_args):
        raise _invalid()
    return bound_command, bound_args
