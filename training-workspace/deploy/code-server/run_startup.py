"""容器启动脚本守护入口：以受限环境在超时约束内执行 startup.sh。"""
import os
import signal
import subprocess
import sys
from pathlib import Path


def run(script: Path, seconds: int) -> int:
    """以非 root 身份、净化环境变量运行启动脚本并强制超时终止。

    Args:
        script: 要执行的启动脚本路径。
        seconds: 超时秒数，须位于 1 至 3600 之间。

    Returns:
        脚本退出码；root 身份或参数非法时返回 126，超时被强杀时返回 124。
    """
    if os.geteuid() == 0 or not 1 <= seconds <= 3600:
        return 126
    allowed = (
        "HOME", "LANG", "PATH", "USER", "TZ",
        "TMPDIR", "TMP", "TEMP",
        "PIP_CACHE_DIR", "UV_CACHE_DIR",
        "NPM_CONFIG_CACHE", "YARN_CACHE_FOLDER", "GOCACHE", "CCACHE_DIR",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    with subprocess.Popen(
        ["/bin/sh", str(script)], start_new_session=True, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as child:
        try:
            return child.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            return 124


if __name__ == "__main__":
    folder = Path("/opt/tenon/environment")
    script = folder / "startup.sh"
    if script.is_file():
        sys.exit(run(script, int((folder / "timeout_seconds").read_text().strip())))
