import json
from time import sleep
from uuid import UUID

from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id

from .lifecycle import DockerDispatchError, _dispatch_and_wait


_LABEL = "tenon.training.gang"
_PROBE_LABEL = "tenon.training.network-probe"
_IMAGE = "python:3.12-slim"
_PROBE_BYTES = 4 * 1024 * 1024
_LISTENER = """
import socket
import struct
import sys

with socket.socket() as server:
    server.bind(("0.0.0.0", int(sys.argv[1])))
    server.listen()
    while True:
        connection, _ = server.accept()
        try:
            with connection:
                connection.settimeout(4)
                count = 0
                while count < 4194304:
                    block = connection.recv(min(262144, 4194304 - count))
                    if not block:
                        break
                    count += len(block)
                connection.sendall(struct.pack("!Q", count))
        except OSError:
            continue
"""
_CLIENT = """
import json
import socket
import struct
import sys
import time

started = time.monotonic_ns()
with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3) as peer:
    connected = time.monotonic_ns()
    block = bytes(262144)
    for _ in range(16):
        peer.sendall(block)
    with peer.makefile("rb") as stream:
        received = struct.unpack("!Q", stream.read(8))[0]
    if received != 4194304:
        raise ValueError("incorrect probe byte count")
    print(json.dumps({"connect_ns": connected - started, "transfer_ns": time.monotonic_ns() - connected}))
"""


def _uuid(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("分布式网络标识无效")
    return value


def _call(deps, node, resource, operation, payload):
    from ..event_handlers import _unwrap_docker_data

    result = _dispatch_and_wait(deps, deps.actor_context, node, (resource, operation), payload)
    return _unwrap_docker_data(result)


def _inspect_network(deps, node, name, gang_id):
    result = _call(deps, node, "network", "inspect", {"name": name})
    if (result.get("Name") != name or result.get("Internal") is not True
            or (result.get("Labels") or {}).get(_LABEL) != gang_id
            or result.get("Driver") not in {"bridge", "overlay"}
            or (result["Driver"] == "overlay" and result.get("Attachable") is not True)):
        raise ValueError("分布式任务网络不匹配")
    return result


def remove_network_if_empty(deps, node, gang_id) -> bool:
    name = f"sm-training-{_uuid(gang_id)}"
    for delay in (0, 0.25, 0.5, 1, 2):
        if delay:
            sleep(delay)
        try:
            network = _inspect_network(deps, node, name, gang_id)
        except DockerDispatchError:
            return True
        containers = network.get("Containers")
        if containers is None and "Containers" in network:
            containers = {}
        is_overlay = network["Driver"] == "overlay"
        system_endpoints = {f"lb-{name}"} if is_overlay else set()
        if type(containers) is not dict or set(containers) - system_endpoints:
            if not is_overlay:
                return False
            continue
        try:
            _call(deps, node, "network", "remove", {"name": name})
            return True
        except DockerDispatchError as exc:
            if "active endpoints" in str(exc).lower() or "in use" in str(exc).lower():
                continue
            try:
                _inspect_network(deps, node, name, gang_id)
            except DockerDispatchError:
                return True
            raise
    return False


def _network_owner(deps, nodes, gang_id):
    options = {"driver": "bridge", "internal": True, "labels": {_LABEL: gang_id}}
    for node in nodes:
        info = _call(deps, node, "system", "info", {})
        swarm = info.get("Swarm") or {}
        if swarm.get("LocalNodeState") == "active" and swarm.get("ControlAvailable") is True:
            return node, {**options, "driver": "overlay", "attachable": True}
    return nodes[0], options


def _remove_stale_probe(deps, node, name, gang_id):
    try:
        container = _call(deps, node, "container", "inspect", {"container": name})
    except DockerDispatchError:
        return
    labels = (container.get("Config") or {}).get("Labels") or {}
    container_id = container.get("Id")
    if labels.get(_LABEL) != gang_id or labels.get(_PROBE_LABEL) != "1" or not container_id:
        raise ValueError("分布式探测容器名称已占用")
    _call(deps, node, "container", "remove", {"container": container_id, "force": True})


def prepare_network(plugin, payload):
    user_id = get_actor_user_id(default=None)
    if get_caller_plugin_id() != "training-scheduler" or type(user_id) is not int or user_id <= 0:
        raise PermissionError("分布式网络预检需要可信的调度委托")
    if type(payload) is not dict or set(payload) != {"job_id", "gang_id", "nodes", "port"}:
        raise ValueError("分布式网络请求字段无效")
    job_id = _uuid(payload["job_id"])
    gang_id = _uuid(payload["gang_id"])
    port = payload["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("分布式网络预检端口无效")
    raw_nodes = payload["nodes"]
    if type(raw_nodes) is not list or not 2 <= len(raw_nodes) <= 8:
        raise ValueError("分布式网络预检支持 2 至 8 个节点")
    nodes = tuple(_uuid(node) for node in raw_nodes)
    if len(set(nodes)) != len(nodes):
        raise ValueError("分布式网络预检节点重复")
    authorized_nodes = plugin.call_plugin_api(
        "training-core", "training.runner.gang.network.members", job_id=job_id, gang_id=gang_id,
    )
    if type(authorized_nodes) is not list or sorted(nodes) != authorized_nodes:
        raise PermissionError("分布式网络预检节点超出任务范围")

    from ..event_handlers import _build_lifecycle_deps
    deps = _build_lifecycle_deps(plugin, {"user_id": user_id, "is_superuser": False,
                                         "service_caller_plugin_id": "training-scheduler"})
    name = f"sm-training-{gang_id}"
    network = None
    probes = []
    links = []
    ready = False
    owner = nodes[0]
    try:
        owner, options = _network_owner(deps, nodes, gang_id)
        try:
            network = _inspect_network(deps, owner, name, gang_id)
        except DockerDispatchError:
            _call(deps, owner, "network", "create", {"name": name, "options": options})
            network = _inspect_network(deps, owner, name, gang_id)
        network_id = network.get("Id")
        if type(network_id) is not str or not network_id:
            raise ValueError("分布式任务网络身份无效")
        for index, node in enumerate(nodes):
            if network["Driver"] == "bridge" and _inspect_network(deps, node, name, gang_id).get("Id") != network_id:
                raise ValueError("所选节点无法访问同一个 Docker 训练网络")
            probe_name = f"{name}-probe-{index}"
            _remove_stale_probe(deps, node, probe_name, gang_id)
            probe = _call(deps, node, "container", "create", {
                "name": probe_name, "image": _IMAGE, "network": name,
                "entrypoint": ["python", "-c"], "command": [_LISTENER, str(port)],
                "labels": {_LABEL: gang_id, _PROBE_LABEL: "1"}, "user": "nobody", "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"], "read_only": True,
                "cpu_limit": 1, "memory": 64 * 1024**2,
            })
            container_id = probe.get("id")
            if type(container_id) is not str or not container_id:
                raise ValueError("分布式网络探测容器身份无效")
            probes.append((node, container_id, probe_name))
            _call(deps, node, "container", "start", {"container": container_id})
            inspected = _call(deps, node, "container", "inspect", {"container": container_id})
            networks = (inspected.get("NetworkSettings") or {}).get("Networks") or {}
            if (networks.get(name) or {}).get("NetworkID") != network_id:
                raise ValueError("探测容器未加入当前任务的 Docker 网络")

        for source, container_id, _ in probes:
            for target, _, address in probes:
                if source == target:
                    continue
                result = _call(deps, source, "container", "exec", {
                    "container": container_id, "command": ["python", "-c", _CLIENT, address, str(port)],
                })
                if result.get("exit_code") != 0:
                    raise ValueError("分布式任务节点之间不可达")
                sample = json.loads(result["output"])
                connect_ns, transfer_ns = sample["connect_ns"], sample["transfer_ns"]
                if type(connect_ns) is not int or type(transfer_ns) is not int or min(connect_ns, transfer_ns) <= 0:
                    raise ValueError("分布式网络探测结果无效")
                links.append({
                    "source": source, "target": target, "connect_us": max(1, connect_ns // 1000),
                    "throughput_kbps": max(1, _PROBE_BYTES * 8_000_000 // transfer_ns),
                })
        ready = True
        return {"ready": True, "links": links, "port": port, "owner_node": owner}
    except (DockerDispatchError, ValueError, KeyError, TypeError):
        return {"ready": False, "links": links, "port": port, "owner_node": owner}
    finally:
        cleanup_failed = False
        for node, container_id, _ in reversed(probes):
            try:
                _call(deps, node, "container", "remove", {"container": container_id, "force": True})
            except DockerDispatchError:
                cleanup_failed = True
        if ready and cleanup_failed:
            raise DockerDispatchError("分布式网络探测容器清理失败")
        if not ready and network is not None:
            remove_network_if_empty(deps, owner, gang_id)
