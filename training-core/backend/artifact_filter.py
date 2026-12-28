"""Panel 与 Node 共享的有界输出路径匹配过滤器。"""
from __future__ import annotations

import fnmatch
import re


def compile_path_filter(kind: object, value: object) -> re.Pattern[str] | None:
    """把声明的匹配规则编译为有界的正则表达式。

    Args:
        kind: 规则类型，glob 或 regex。
        value: 规则文本，最长 128 字符。

    Returns:
        编译后的正则；regex 类型且规则为空时返回 ``None``。

    Raises:
        ValueError: 规则类型未知、含控制字符或超出安全复杂度上限。
    """
    if type(value) is not str or len(value) > 128 or any(
        ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value
    ):
        raise ValueError("invalid artifact filter")
    if kind == "glob":
        if (not value or value.startswith("/") or any(c in value for c in "\\:")
                or any(p in {"", ".", ".."} for p in value.split("/"))
                or value.count("*") > 4 or value.count("?") > 8):
            raise ValueError("invalid artifact glob filter")
        return re.compile(fnmatch.translate(value))
    if kind != "regex":
        raise ValueError("invalid artifact filter kind")
    if not value:
        return None
    # 只允许一个无界原子重复、两个可选原子和至多四个分支；
    # 禁止重复分组、环视、反向引用与计数重复，相对名与枚举同样受限。
    escaped = in_class = atom = False
    repeats = optional = alternatives = depth = 0
    index = 0
    while index < len(value):
        char = value[index]
        if escaped:
            if char not in r"dDsSwW\.^$*+?{}[]()|-/":
                raise ValueError("unsupported artifact filter escape")
            escaped = False
            atom = not in_class
        elif char == "\\":
            escaped = True
        elif in_class:
            if char == "]":
                in_class = False
                atom = True
        elif char == "[":
            in_class = True
            atom = False
        elif char == "(":
            if value[index + 1:index + 2] == "?":
                if value[index + 1:index + 3] != "?:":
                    raise ValueError("unsupported artifact filter group")
                index += 2
            depth += 1
            if depth > 3:
                raise ValueError("artifact filter nesting exceeded")
            atom = False
        elif char == ")":
            depth -= 1
            atom = False
        elif char in "*+?":
            if not atom:
                raise ValueError("artifact filter repetition needs a single atom")
            if char == "?":
                optional += 1
            else:
                repeats += 1
            if repeats > 1 or optional > 2:
                raise ValueError("artifact filter repetition limit exceeded")
            atom = False
        elif char == "|":
            alternatives += 1
            if alternatives > 4:
                raise ValueError("artifact filter alternative limit exceeded")
            atom = False
        elif char in "{}":
            raise ValueError("counted artifact filter repetitions unsupported")
        else:
            atom = char not in "^$"
        index += 1
    if escaped or in_class or depth != 0:
        raise ValueError("invalid artifact filter syntax")
    try:
        return re.compile(value)
    except re.error as exc:
        raise ValueError("invalid artifact filter syntax") from exc
