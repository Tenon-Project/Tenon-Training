"""浏览器交接上下文发布与 Nginx 访问日志取证辅助。

以原子写方式把当前 E2E 阶段的浏览器任务上下文发布到共享目录，并从 Nginx
访问日志中核验交接后确实产生了真实的面板与终端 HTTP 请求。
"""
from __future__ import annotations

import json
import re
from pathlib import Path


_CONTEXT_FILE_NAME = "context.json"
_CONTEXT_TEMPORARY_FILE_NAME = "context.json.tmp"
_PHASES = frozenset(("gitea", "ide", "stopped"))


class BrowserHandoff:
    """以原子方式发布某一真实 E2E 阶段的浏览器任务上下文。

    测试本身通过观察由此产生的面板 SSO 交换或 Git 状态来做断言，刻意不
    提供独立的浏览器侧完成回调端点：这类端点可能被内嵌浏览器拦截，且其
    断言强度弱于它所试图代表的真实数据面状态。
    """

    def __init__(self, directory: Path) -> None:
        """记录上下文文件的发布目录。

        Args:
            directory: 存放 context.json 的目录。
        """
        self.directory = directory

    def publish(self, phase: str, payload: dict[str, object]) -> Path:
        """把指定阶段的上下文写入共享文件并返回其路径。

        Args:
            phase: 阶段名称，仅接受 gitea、ide、stopped。
            payload: 附加到上下文中的字段。

        Returns:
            最终 context.json 的路径。

        Raises:
            ValueError: 阶段名称不受支持时。
        """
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
        """结束当前阶段；上下文以文件形式留存，此处无需额外清理。"""
        return

    def close(self) -> None:
        """关闭发布器；无资源需要释放，保留接口以便调用方统一收尾。"""
        return


_NGINX_GET = re.compile(r'^\S+ - \S+ \[[^\]]+\] "GET ([^ ]+) HTTP/\d(?:\.\d+)?" (\d{3}) ')


def stopped_browser_requests_observed(
    before: str, current: str, *, terminal: str, panel: str, asset: str, listing: str
) -> bool:
    """要求出现全新的、精确匹配的 HTTP 请求证据，并允许已校验的 SFC 缓存。

    组件返回 304 说明浏览器确实条件性请求了同一份缓存响应，因此只对该静态
    组件放行；真实的结束页、面板导航与限定范围的数据请求仍必须在交接之后
    拿到 200 成功响应。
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
