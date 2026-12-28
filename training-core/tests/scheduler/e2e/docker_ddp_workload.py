"""跨容器 Gloo DDP 工作负载：验证多节点分布式训练的参数聚合与权重一致性。"""
import os
import socket
from datetime import timedelta

import torch
import torch.distributed as dist
import torch.multiprocessing as mp
from torch.nn.parallel import DistributedDataParallel


def train(local_rank):
    """以 local_rank 派生全局 rank，建立 gloo 进程组并跑一小段 DDP 训练。"""
    rank = int(os.environ["RANK_OFFSET"]) + local_rank
    world = int(os.environ["WORLD_SIZE"])
    local_ip = socket.gethostbyname(socket.gethostname())
    master_ip = os.environ.get("MASTER_ADDR") or local_ip
    torch.set_num_threads(1)
    dist.init_process_group(
        backend="gloo",
        init_method=f"tcp://{master_ip}:29471",
        rank=rank,
        world_size=world,
        timeout=timedelta(seconds=45),
    )
    try:
        total = torch.tensor([rank + 1])
        dist.all_reduce(total)
        assert total.item() == world * (world + 1) // 2
        torch.manual_seed(71)
        model = DistributedDataParallel(torch.nn.Linear(1, 1, bias=False))
        optimizer = torch.optim.SGD(model.parameters(), lr=0.02)
        x = torch.tensor([[rank + 1.0]])
        for _ in range(20):
            optimizer.zero_grad()
            (model(x) - 3 * x).square().mean().backward()
            optimizer.step()
        weight = next(model.parameters()).detach()
        weights = [torch.zeros_like(weight) for _ in range(world)]
        dist.all_gather(weights, weight)
        assert all(torch.equal(value, weight) for value in weights)
        assert abs(weight.item() - 3) < 0.1
        print(
            f"rank={rank} world={world} node_ip={local_ip} master_ip={master_ip} "
            f"all_reduce={total.item()} weight={weight.item():.6f}",
            flush=True,
        )
    finally:
        dist.destroy_process_group()


if __name__ == "__main__":
    mp.start_processes(train, nprocs=int(os.environ["LOCAL_PROCESSES"]), start_method="fork")
