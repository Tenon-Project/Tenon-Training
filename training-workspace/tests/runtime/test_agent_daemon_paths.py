from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace


def _docker_inspect(mounts):
    def run(*_args, **_kwargs):
        return SimpleNamespace(stdout=json.dumps(mounts))

    return run


def test_agent_maps_its_named_data_volume_to_the_daemon_mountpoint():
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
    from workspace_runtime_agent.main import _docker_daemon_data_root

    data_root = Path("/srv/tenon/workspace-runtime")
    assert _docker_daemon_data_root(
        data_root,
        "/usr/bin/docker",
        container_id="host-agent",
        run=lambda *_args, **_kwargs: SimpleNamespace(stdout=""),
    ) == data_root
