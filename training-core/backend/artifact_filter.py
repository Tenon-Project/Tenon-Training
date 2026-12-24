"""Bounded output-path filters shared by Panel and Node implementations."""
from __future__ import annotations

import fnmatch
import re


def compile_path_filter(kind: object, value: object) -> re.Pattern[str] | None:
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
    # One unbounded atom repeat, two optional atoms, at most four
    # alternations; no repeated groups, lookarounds, backreferences or
    # counted repetitions. Relative names and enumeration are bounded too.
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
