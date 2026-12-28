"""数据集命令引用：绑定所选不可变版本，绝不进行 shell 求值。"""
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
    """判断入口命令或参数中是否出现数据集占位符标记。"""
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
    """构造数据集占位符校验失败的统一异常。"""
    return ValidationError(
        "数据集命令变量无效：请插入本任务已选择的数据集版本，必要时使用引号保护路径",
        code="training.invalid_dataset_placeholder",
    )


def _valid_suffix(suffix: str) -> bool:
    """校验占位符后缀路径段安全：禁止穿越、控制字符与特殊符号。"""
    if not suffix:
        return True
    return suffix.startswith("/") and all(
        part not in ("", ".", "..") and not part.endswith((" ", ".")) and not any(
            ord(character) < 32 or ord(character) == 127 or character in "\\{}$:"
            for character in part
        ) for part in suffix[1:].split("/")
    )


def bind_dataset_command(entrypoint: str, args, selected_versions):
    """返回仅面向派发器的已绑定命令；原始保存命令保持不变。

    提交命令中的保留内部标记会被拒绝。只有项目仓库已授权的精确
    已选版本记录才能绑定，未选的占位符一律校验失败。

    Args:
        entrypoint: 入口命令字符串。
        args: 命令参数元组。
        selected_versions: 已选数据集版本记录集合。

    Returns:
        绑定版本 ID 后的命令与参数字典元组；无引用时原样返回。

    Raises:
        ValidationError: 占位符非法、版本未选或结果超长。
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
        """将单个命令 token 中的数据集占位符绑定为已选版本 ID。"""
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
        # 除百分号十六进制大小写外做规范编码；不做别名或二次解码。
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
    # 确认原始标记未被 shell 词法转义丢失（反斜杠拆分片段）。
    if _PUBLIC_START in bound_command or any(_PUBLIC_START in token for token in bound_args):
        raise _invalid()
    return bound_command, bound_args
