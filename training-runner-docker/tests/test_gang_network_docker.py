"""Gang 网络预检与真实 Docker 分布式训练的端到端测试（需本地 Docker，默认跳过）。"""
import json
import os
import subprocess
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

import pytest


pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.getenv("TRAINING_DOCKER_NETWORK_E2E") != "1", reason="需要本地 Docker"),
]


def _docker(*args, daemon=""):
    """在指定 Docker 守护进程上执行 docker 命令并返回标准输出。

    Args:
        args: docker 子命令及其参数。
        daemon: docker 上下文名，非空时经 `docker exec <daemon> docker` 转发到远端节点。

    Returns:
        str: 去除首尾空白后的命令输出。

    Raises:
        subprocess.CalledProcessError: 命令返回非零退出码。
    """
    command = ["docker", "exec", daemon, "docker"] if daemon else ["docker"]
    return subprocess.run(
        [*command, *args], check=True, text=True, capture_output=True, timeout=35,
    ).stdout.strip()


def _run_distributed_training(network, gang, nodes, image, docker_by_node):
    """在预检建成的网络上拉起真实 DDP 训练并校验 all_reduce 与梯度结果。

    Args:
        network: 预检创建的 Docker 网络名。
        gang: gang 标识。
        nodes: 参与训练的两个节点 UUID。
        image: 本地已存在的 CPU 训练镜像。
        docker_by_node: 节点到 docker 执行函数的映射。

    Raises:
        AssertionError: 容器非零退出或日志中缺少期望的 rank 结果。
    """
    from _docker_helpers import make_job_spec
    from backend.services.docker_spec import build_docker_run_spec
    from src.plugin_sdk.workload import GpuAllocationForRunner, NodeGpuAssignment, RendezvousSpec

    workload = """
import os
import torch
import torch.distributed as dist
import torch.multiprocessing as mp
from datetime import timedelta

def train(local_rank):
    rank = int(os.environ["RANK"]) + local_rank
    os.environ["RANK"] = str(rank)
    torch.set_num_threads(1)
    dist.init_process_group("gloo", timeout=timedelta(seconds=20))
    try:
        value = torch.tensor([rank + 1])
        dist.all_reduce(value)
        assert value.item() == 6
        model = torch.nn.parallel.DistributedDataParallel(torch.nn.Linear(1, 1, bias=False))
        model(torch.tensor([[float(rank + 1)]])).sum().backward()
        assert torch.equal(next(model.parameters()).grad, torch.tensor([[2.0]]))
        print(f"rank={rank} all_reduce={value.item()} gradient=2", flush=True)
    finally:
        dist.destroy_process_group()

mp.start_processes(train, nprocs=int(os.environ["LOCAL_WORLD_SIZE"]), start_method="fork")
"""
    names = []
    for index, (offset, local_world_size) in enumerate(((0, 1), (1, 2))):
        job = make_job_spec(
            entrypoint="python", args=("-c", workload), env_vars=(("GLOO_SOCKET_IFNAME", "eth0"),),
            env_preset_version_spec={"docker_image": image, "cpu_limit_cores": local_world_size,
                                     "memory_limit_bytes": 1024**3},
        )
        rendezvous = RendezvousSpec(
            master_addr=f"{network}-0", master_port=29500, world_size=3,
            rank=offset, node_rank=index, rdzv_secret="test", gang_id=gang,
        )
        assignment = NodeGpuAssignment(nodes[index], tuple(range(local_world_size)), rendezvous)
        spec = build_docker_run_spec(job, GpuAllocationForRunner(job.job_id, (assignment,)))
        payload = spec.to_node_payload()
        env = [argument for pair in payload["env"] for argument in ("-e", f'{pair["key"]}={pair["value"]}')]
        names.append(payload["name"])
        docker_by_node[nodes[index]]("run", "-d", "--pull=never", "--network", payload["network"], "--name", payload["name"],
                "--cpus", str(payload["cpu_limit"]), "--memory", str(payload["memory"]),
                *env, "--entrypoint", payload["entrypoint"][0], payload["image"], *payload["command"])
    for node, name, ranks in zip(nodes, names, ((0,), (1, 2)), strict=True):
        docker = docker_by_node[node]
        assert docker("wait", name) == "0", docker("logs", name)
        logs = docker("logs", name)
        for rank in ranks:
            assert f"rank={rank} all_reduce=6 gradient=2" in logs
        print(logs)
        docker("rm", name)


def test_runner_preflight_and_ddp_on_a_real_docker_network(monkeypatch):
    """预检创建隔离网络、探测双向链路吞吐，并在清理后移除空网络。"""
    from backend import event_handlers
    from backend.services import gang_network

    monkeypatch.setattr(gang_network, "get_actor_user_id", lambda **_: 11)
    monkeypatch.setattr(gang_network, "get_caller_plugin_id", lambda: "training-core")
    monkeypatch.setattr(event_handlers, "_build_lifecycle_deps", lambda *_: object())
    gang = str(uuid4())
    expected_network = f"sm-training-{gang}"
    nodes = [str(uuid4()), str(uuid4())]
    daemons = os.getenv("TRAINING_DOCKER_OVERLAY_DAEMONS")
    docker_by_node = {
        node: partial(_docker, daemon=daemon)
        for node, daemon in zip(nodes, daemons.split(",") if daemons else ("", ""), strict=True)
    }
    master = docker_by_node[nodes[0]]

    def execute(_deps, node, resource, operation, payload):
        """用真实 docker CLI 替换 gang 网络的底层调用，并顺带断言安全选项。"""
        assert node in nodes
        docker = docker_by_node[node]
        try:
            if (resource, operation) == ("system", "info"):
                return json.loads(docker("info", "--format", "{{json .}}"))
            if resource == "network":
                assert payload["name"] == expected_network
                if operation == "inspect":
                    return json.loads(docker("network", "inspect", payload["name"]))[0]
                if operation == "create":
                    assert payload["options"]["internal"] is True
                    driver = payload["options"]["driver"]
                    assert driver == ("overlay" if daemons else "bridge")
                    attachable = ("--attachable",) if payload["options"].get("attachable") else ()
                    return {"id": docker("network", "create", "--internal", "--driver", driver,
                                         *attachable, "--label", f"tenon.training.gang={gang}", payload["name"])}
                if operation == "remove":
                    return {"removed": docker("network", "rm", payload["name"])}
            if operation == "create":
                assert payload["network"] == expected_network
                assert payload["user"] == "nobody"
                assert payload["read_only"] is True
                assert payload["cap_drop"] == ["ALL"]
                assert payload["security_opt"] == ["no-new-privileges:true"]
                labels = [argument for key, value in payload["labels"].items()
                          for argument in ("--label", f"{key}={value}")]
                return {"id": docker("create", "--pull=never", "--network", payload["network"],
                                      "--name", payload["name"], "--user", payload["user"],
                                      "--read-only", "--cap-drop=ALL",
                                      "--security-opt", payload["security_opt"][0],
                                      "--cpus", str(payload["cpu_limit"]),
                                      "--memory", str(payload["memory"]), *labels, payload["image"],
                                      *payload["entrypoint"], *payload["command"])}
            if operation == "inspect":
                return json.loads(docker("container", "inspect", payload["container"]))[0]
            if operation == "start":
                return {"id": docker("start", payload["container"])}
            if operation == "exec":
                return {"exit_code": 0, "output": docker("exec", payload["container"], *payload["command"])}
            if operation == "remove":
                return {"removed": docker("rm", "-f", payload["container"])}
        except subprocess.CalledProcessError as exc:
            raise gang_network.DockerDispatchError("Docker test operation failed") from exc
        raise AssertionError((resource, operation))

    monkeypatch.setattr(gang_network, "_call", execute)
    try:
        plugin = SimpleNamespace(call_plugin_api=lambda *_args, **_kwargs: sorted(nodes))
        result = gang_network.prepare_network(plugin, {
            "job_id": str(uuid4()), "gang_id": gang, "nodes": nodes, "port": 29500,
        })
        master = docker_by_node[result["owner_node"]]
        if os.getenv("TRAINING_DOCKER_EXPECT_UNREACHABLE") == "1":
            assert not result["ready"], result
            assert expected_network not in master("network", "ls", "--format", "{{.Name}}").splitlines()
            for docker in docker_by_node.values():
                assert not docker("ps", "-aq", "--filter", f"label=tenon.training.gang={gang}")
            return
        assert result["ready"], result
        assert {(link["source"], link["target"]) for link in result["links"]} == {
            (nodes[0], nodes[1]), (nodes[1], nodes[0]),
        }
        assert all(link["throughput_kbps"] > 0 and link["connect_us"] > 0 for link in result["links"])
        for docker in docker_by_node.values():
            assert not docker("ps", "-aq", "--filter", "label=tenon.training.network-probe=1",
                              "--filter", f"network={expected_network}")
        print(json.dumps(result["links"]))
        if image := os.getenv("TRAINING_DOCKER_DDP_CPU_IMAGE"):
            _run_distributed_training(expected_network, gang, nodes, image, docker_by_node)
        for docker in docker_by_node.values():
            for container in docker("ps", "-aq", "--filter", f"network={expected_network}").splitlines():
                docker("rm", "-f", container)
        gang_network.remove_network_if_empty(object(), result["owner_node"], gang)
        assert expected_network not in master("network", "ls", "--format", "{{.Name}}").splitlines()
    finally:
        for docker in docker_by_node.values():
            for container in docker("ps", "-aq", "--filter", f"network={expected_network}").splitlines():
                docker("rm", "-f", container)
        if expected_network in master("network", "ls", "--format", "{{.Name}}").splitlines():
            master("network", "rm", expected_network)
