"""Agent 数据根到 Docker 守护进程挂载点换算的测试。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace


def _docker_inspect(mounts):
    """构造返回固定挂载清单的假 docker inspect 执行器。

    Args:
        mounts: 模拟的挂载条目列表。

    Returns:
        接收任意参数并返回固定 JSON 标准输出的可调用对象。
    """
    def run(*_args, **_kwargs):
        return SimpleNamespace(stdout=json.dumps(mounts))

    return run


def test_agent_maps_its_named_data_volume_to_the_daemon_mountpoint():
    """验证在容器内运行时把配置的数据根映射为具名卷在守护进程侧的路径。"""
    from workspace_runtime_agent.main import _docker_daemon_data_root

    data_root = Path("/var/lib/workspace-runtime")
    result = _docker_daemon_data_root(
        data_root,
        "/usr/bin/docker",
        container_id="a" * 64,
        run=_docker_inspect([{
            "Type": "volume",
            "Source": "/var/lib/docker/volumes/agent-state/_data",
            "Destination": str(data_root),
        }]),
    )

    assert result == Path("/var/lib/docker/volumes/agent-state/_data")


def test_agent_keeps_configured_root_when_not_running_in_a_container():
    """验证不在容器内运行时保持配置的数据根不变。"""
    from workspace_runtime_agent.main import _docker_daemon_data_root

    data_root = Path("/srv/tenon/workspace-runtime")
    assert _docker_daemon_data_root(
        data_root,
        "/usr/bin/docker",
        container_id="host-agent",
        run=lambda *_args, **_kwargs: SimpleNamespace(stdout=""),
    ) == data_root
