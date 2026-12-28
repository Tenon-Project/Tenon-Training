from __future__ import annotations

import json
import re
from pathlib import Path


_CONTEXT_FILE_NAME = "context.json"
_CONTEXT_TEMPORARY_FILE_NAME = "context.json.tmp"
_PHASES = frozenset(("gitea", "ide", "stopped"))


class BrowserHandoff:
    """Atomically publish the browser task context for a real E2E phase.

    The test itself observes the resulting Panel SSO exchange or Git state.  It
    deliberately does not accept a separate browser-side completion endpoint:
    such an endpoint can be blocked by the embedded browser and would be a
    weaker assertion than the data-plane state it is intended to represent.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def publish(self, phase: str, payload: dict[str, object]) -> Path:
        if phase not in _PHASES:
            raise ValueError(f"unsupported browser phase: {phase}")
        context_path = self.directory / _CONTEXT_FILE_NAME
        temporary_path = self.directory / _CONTEXT_TEMPORARY_FILE_NAME
        context = {"phase": phase, **payload}
        temporary_path.write_text(
            json.dumps(context, ensure_ascii=True),
            encoding="utf-8",
        )
        temporary_path.chmod(0o600)
        temporary_path.replace(context_path)
        return context_path

    def close_phase(self) -> None:
        return

    def close(self) -> None:
        return


_NGINX_GET = re.compile(r'^\S+ - \S+ \[[^\]]+\] "GET ([^ ]+) HTTP/\d(?:\.\d+)?" (\d{3}) ')


def stopped_browser_requests_observed(
    before: str, current: str, *, terminal: str, panel: str, asset: str, listing: str
) -> bool:
    """Require fresh, exact HTTP request proof, including validated SFC cache.

    A 304 on the component confirms the browser conditionally requested the
    identical cached response. It is permitted only for that static component;
    the real ended page, panel navigation, and scoped data request still need
    successful 200 responses after the handoff.
    """
    if not current.startswith(before):
        return False
    status_by_path: dict[str, set[int]] = {}
    for line in current[len(before):].splitlines():
        match = _NGINX_GET.match(line)
        if not match:
            continue
        path, status = match.groups()
        status_by_path.setdefault(path.partition("?")[0], set()).add(int(status))
    return (
        all(200 in status_by_path.get(path, set()) for path in (terminal, panel, listing))
        and bool(status_by_path.get(asset, set()).intersection({200, 304}))
    )
