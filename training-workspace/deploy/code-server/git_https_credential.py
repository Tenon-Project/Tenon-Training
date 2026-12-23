#!/usr/bin/env python3
"""为当前项目的 HTTPS Git remote 按需派生短期凭据。"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from git_http_protocol import USERNAME, credential_fields, issue_token


def main() -> int:
    """实现 credential helper 的 get/store/erase 接口，不持久化任何凭据。"""
    if len(sys.argv) != 2 or sys.argv[1] not in {"get", "store", "erase"}:
        return 1
    if sys.argv[1] != "get":
        return 0
    try:
        remote = os.environ.get("SM_WORKSPACE_GIT_HTTPS_REMOTE_URL", "")
        if not remote:
            return 0
        raw = sys.stdin.read(4097)
        if len(raw) > 4096:
            return 1
        target = credential_fields(raw.splitlines(), remote)
        if target is None:
            return 0
        capability = Path("/run/secrets/workspace-capability").read_text(encoding="utf-8").strip()
        token = issue_token(capability, target, int(time.time()))
        print(f"username={USERNAME}\npassword={token}\n")
    except (OSError, ValueError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
