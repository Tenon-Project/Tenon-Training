import argparse
import inspect
import itertools
import json
import statistics
import subprocess
import time
from pathlib import Path
from uuid import uuid4


BYTES = 32 * 1024 * 1024


def server():
    import socket
    import struct

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", 29831))
        listener.listen()
        while True:
            peer, _ = listener.accept()
            with peer, peer.makefile("rb") as stream:
                peer.settimeout(4)
                received = 0
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    received += len(chunk)
                peer.sendall(struct.pack("!Q", received))


def probe():
    import json
    import socket
    import struct
    import sys
    import time

    host, count = sys.argv[1], int(sys.argv[2])
    started = time.monotonic_ns()
    try:
        with socket.create_connection((host, 29831), timeout=2) as peer:
            connected = time.monotonic_ns()
            chunk = bytes(1024 * 1024)
            for _ in range(count // len(chunk)):
                peer.sendall(chunk)
            peer.shutdown(socket.SHUT_WR)
            with peer.makefile("rb") as stream:
                confirmed = struct.unpack("!Q", stream.read(8))[0]
            elapsed = time.monotonic_ns() - connected
            assert confirmed == count
        print(json.dumps({
            "reachable": True,
            "connect_ms": (connected - started) / 1e6,
            "throughput_mbps": confirmed * 8000 / elapsed,
        }))
    except OSError as error:
        print(json.dumps({"reachable": False, "error": type(error).__name__}))


def docker(*args, timeout=25):
    return subprocess.run(
        ["docker", *args], stdout=subprocess.PIPE, text=True, check=True, timeout=timeout,
    ).stdout.strip()


def ip(name):
    return docker("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name)


def python_code(function):
    return inspect.getsource(function) + f"\n{function.__name__}()"


def run_probe(source, target):
    return json.loads(docker("exec", source, "python", "-c", python_code(probe), target, str(BYTES)))


def run_training(prefix, network, image, containers):
    script = Path(__file__).with_name("docker_ddp_workload.py").resolve(strict=True)
    for suffix, offset, processes in (("train-a", 0, 1), ("train-b", 1, 2)):
        name = f"{prefix}-{suffix}"
        master = ("-e", f"MASTER_ADDR={ip(containers[-1])}") if offset else ()
        docker(
            "run", "-d", "--pull=never", "--name", name, "--network", network,
            "--cpus", str(processes), "--memory", f"{processes}g",
            "--mount", f"type=bind,src={script},dst=/ddp.py,readonly",
            "-e", "WORLD_SIZE=3", "-e", f"RANK_OFFSET={offset}",
            "-e", f"LOCAL_PROCESSES={processes}", "-e", "GLOO_SOCKET_IFNAME=eth0",
            *master, "--entrypoint", "python", image, "/ddp.py",
        )
        containers.append(name)
    for name in containers[-2:]:
        try:
            assert docker("wait", name, timeout=75) == "0"
        finally:
            print(docker("logs", name))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe-image", default="python:3.12-slim")
    parser.add_argument("--training-image")
    args = parser.parse_args()
    prefix = "sm-placement-probe-" + uuid4().hex[:8]
    shared, isolated = prefix + "-shared", prefix + "-isolated"
    containers, networks = [], []
    try:
        for network in (shared, isolated):
            docker("network", "create", "--internal", network)
            networks.append(network)
        for suffix, network in (("a", shared), ("b", shared), ("isolated", isolated)):
            name = f"{prefix}-{suffix}"
            docker(
                "run", "-d", "--pull=never", "--name", name, "--network", network,
                "--cpus", "1", "--memory", "128m", "--entrypoint", "python",
                args.probe_image, "-c", python_code(server),
            )
            containers.append(name)
        for name in containers:
            for attempt in range(20):
                try:
                    docker("exec", name, "python", "-c",
                           "import socket; socket.create_connection(('127.0.0.1', 29831), 0.2).close()")
                    break
                except subprocess.CalledProcessError:
                    if attempt == 19:
                        raise
                    time.sleep(0.25)
        ips = {name: ip(name) for name in containers}
        print(json.dumps({"container_ips": ips, "bytes_per_sample": BYTES}), flush=True)
        for source, target in itertools.permutations(containers[:2], 2):
            samples = [run_probe(source, ips[target]) for _ in range(5)]
            assert all(result["reachable"] for result in samples)
            print(json.dumps({
                "from": ips[source], "to": ips[target], "reachable": True,
                "connect_ms_median": round(statistics.median(x["connect_ms"] for x in samples), 3),
                "throughput_mbps_median": round(statistics.median(x["throughput_mbps"] for x in samples), 1),
            }))
        for source, target in ((containers[0], containers[2]), (containers[2], containers[0])):
            sample = run_probe(source, ips[target])
            assert not sample["reachable"]
            print(json.dumps({"from": ips[source], "to": ips[target], **sample}))
        if args.training_image:
            run_training(prefix, shared, args.training_image, containers)
    finally:
        for name in reversed(containers):
            docker("rm", "-f", name)
        for network in reversed(networks):
            docker("network", "rm", network)


if __name__ == "__main__":
    main()
