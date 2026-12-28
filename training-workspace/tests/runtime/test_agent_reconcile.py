"""Agent 启动时对账测试：孤儿运行时/卷/密钥/IPC 清理与健康运行时保留。"""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_agent_startup_reconcile_cleans_runtime_volume_secret_ipc_and_state():
    """验证无存活运行时时候选、运行时、卷、密钥与各类 IPC 依次对账并汇总报告。"""
    from workspace_runtime_agent.reconcile import AgentStartupReconciler

    calls = []

    class Runtime:
        async def reconcile(self, valid_bindings):
            calls.append(("runtime", valid_bindings))
            return ("123e4567-e89b-12d3-a456-426614174031",)

        async def inspect_workspace(self, workspace_id):
            raise AssertionError("no Runtime should be recovered")

    class Volumes:
        async def reconcile_orphans(self, valid_writer_epochs):
            calls.append(("volumes", valid_writer_epochs))
            return {
                "released_writer_workspace_ids": (
                    "123e4567-e89b-12d3-a456-426614174032",
                ),
                "removed_staging_directories": 2,
                "recovered_swap_transactions": 1,
                "removed_recovery_temporaries": 1,
            }

    class Secrets:
        async def reconcile_orphans(self, valid_epochs):
            calls.append(("secrets", valid_epochs))
            return 3

    class Ipcs:
        async def reconcile_orphans(self, valid_epochs):
            calls.append(("ipcs", valid_epochs))
            return 4

    class BrokerIpcs:
        async def reconcile_orphans(self):
            calls.append(("broker_ipcs",))
            return 5

    class State:
        def list_recoverable_runtimes(self, *, now):
            calls.append(("candidates", now))
            return ()

        def mark_all_absent(self, *, now, keep_workspace_ids):
            calls.append(("state", now, keep_workspace_ids))
            return (
                "123e4567-e89b-12d3-a456-426614174031",
                "123e4567-e89b-12d3-a456-426614174032",
            )

    report = await AgentStartupReconciler(
        state=State(),
        runtime=Runtime(),
        volumes=Volumes(),
        secrets=Secrets(),
        ipcs=Ipcs(),
        broker_ipcs=BrokerIpcs(),
        clock=lambda: 1_752_355_200,
    ).run()

    assert report.to_dict() == {
        "recovered_runtime_workspace_ids": (),
        "removed_runtime_workspace_ids": (
            "123e4567-e89b-12d3-a456-426614174031",
        ),
        "released_writer_workspace_ids": (
            "123e4567-e89b-12d3-a456-426614174032",
        ),
        "removed_staging_directories": 2,
        "recovered_swap_transactions": 1,
        "removed_recovery_temporaries": 1,
        "removed_secret_epochs": 3,
        "removed_ipc_epochs": 4,
        "removed_broker_ipc_epochs": 5,
        "failed_state_workspace_ids": (
            "123e4567-e89b-12d3-a456-426614174031",
            "123e4567-e89b-12d3-a456-426614174032",
        ),
    }
    assert calls == [
        ("candidates", 1_752_355_200),
        ("runtime", {}),
        ("volumes", {}),
        ("secrets", {}),
        ("ipcs", {}),
        ("broker_ipcs",),
        ("state", 1_752_355_200, ()),
    ]


@pytest.mark.asyncio
async def test_agent_startup_reconcile_retains_matching_healthy_runtime():
    """验证观测到匹配且健康的运行时被保留，并按其纪元放行卷/密钥/IPC。"""
    from workspace_runtime_agent.reconcile import AgentStartupReconciler
    from workspace_runtime_agent.runtime import RuntimeObservation
    from workspace_runtime_agent.state import AgentRuntimeRecord

    workspace_id = "123e4567-e89b-12d3-a456-426614174031"
    record = AgentRuntimeRecord(
        workspace_id=workspace_id,
        highest_fencing_epoch=7,
        lease_id="123e4567-e89b-12d3-a456-426614174032",
        placement_version=3,
        spec_sha256="a" * 64,
        runtime_id="runtime-0007",
        state="running",
        container_id="b" * 64,
        writer_epoch=7,
        lease_expires_at=1_752_355_380,
        storage_mode="node_local",
        updated_at=1_752_355_200,
    )
    calls = []

    class Runtime:
        async def reconcile(self, valid_bindings):
            calls.append(("runtime", valid_bindings))
            return ()

        async def inspect_workspace(self, actual_workspace_id):
            assert actual_workspace_id == workspace_id
            return RuntimeObservation(
                workspace_id=workspace_id,
                container_id=record.container_id,
                runtime_id=record.runtime_id,
                fencing_epoch=record.highest_fencing_epoch,
                placement_version=record.placement_version,
                spec_sha256=record.spec_sha256,
                healthy=True,
                managed=True,
                container_port=8080,
                local_port=56015,
            )

    class Volumes:
        async def reconcile_orphans(self, valid_writer_epochs):
            calls.append(("volumes", valid_writer_epochs))
            return {
                "released_writer_workspace_ids": (),
                "removed_staging_directories": 0,
                "recovered_swap_transactions": 0,
                "removed_recovery_temporaries": 0,
            }

    class Secrets:
        async def reconcile_orphans(self, valid_epochs):
            calls.append(("secrets", valid_epochs))
            return 0

    class Ipcs:
        async def reconcile_orphans(self, valid_epochs):
            calls.append(("ipcs", valid_epochs))
            return 0

    class BrokerIpcs:
        async def reconcile_orphans(self):
            calls.append(("broker_ipcs",))
            return 0

    class State:
        def list_recoverable_runtimes(self, *, now):
            assert now == 1_752_355_200
            return (record,)

        def mark_all_absent(self, *, now, keep_workspace_ids):
            calls.append(("state", now, keep_workspace_ids))
            return ()

    report = await AgentStartupReconciler(
        state=State(),
        runtime=Runtime(),
        volumes=Volumes(),
        secrets=Secrets(),
        ipcs=Ipcs(),
        broker_ipcs=BrokerIpcs(),
        clock=lambda: 1_752_355_200,
    ).run()

    assert report.recovered_runtime_records == (record,)
    assert report.failed_state_workspace_ids == ()
    assert calls == [
        ("runtime", {workspace_id: (7, "a" * 64)}),
        ("volumes", {workspace_id: 7}),
        ("secrets", {workspace_id: 7}),
        ("ipcs", {workspace_id: 7}),
        ("broker_ipcs",),
        ("state", 1_752_355_200, (workspace_id,)),
    ]


@pytest.mark.asyncio
async def test_startup_reconcile_shared_ipc_root_keeps_unrelated_entries(caplog):
    """验证共享 IPC 根目录下只清理本 Agent 命名空间，保留无关条目且日志不泄漏路径。"""
    import asyncio
    import logging
    import shutil
    import socket
    import uuid
    from pathlib import Path

    from workspace_runtime_agent.broker_ipc import AgentBrokerIpcManager
    from workspace_runtime_agent.ipc import AgentRuntimeIpcManager
    from workspace_runtime_agent.reconcile import AgentStartupReconciler

    root = Path("/tmp") / f"ipcns-{uuid.uuid4().hex[:10]}"
    workspace_id = str(uuid.uuid4())
    stale_runtime = root / workspace_id / "7"
    stale_broker = root / "b-0123456789abcdef0123456789abcdef"
    calls = []

    class Runtime:
        async def reconcile(self, bindings):
            assert bindings == {}
            return (workspace_id,)

    class Volumes:
        async def reconcile_orphans(self, epochs):
            assert epochs == {}
            return {
                "released_writer_workspace_ids": (workspace_id,),
                "removed_staging_directories": 0,
                "recovered_swap_transactions": 0,
                "removed_recovery_temporaries": 0,
            }

    class Secrets:
        async def reconcile_orphans(self, epochs):
            assert epochs == {}
            return 0

    class State:
        def list_recoverable_runtimes(self, *, now):
            return ()

        def mark_all_absent(self, *, now, keep_workspace_ids):
            calls.append(keep_workspace_ids)
            return (workspace_id,)

    try:
        stale_runtime.mkdir(parents=True)
        stale_broker.mkdir()
        unknown = root / "private-unowned-name"
        unknown.mkdir()
        marker = unknown / "marker"
        marker.write_text("preserve")
        symlink = root / "noncanonical-uuid-link"
        symlink.symlink_to(unknown, target_is_directory=True)
        (root / "b-NOT-OWNED").symlink_to(unknown / "missing")
        for socket_path in (stale_runtime / "control.sock", stale_broker / "admit.sock"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind(str(socket_path))
        runtime_ipcs = AgentRuntimeIpcManager(
            root=root,
            event_handler=lambda *_: asyncio.sleep(0),
            clock_milliseconds=lambda: 1_752_355_200_000,
        )
        broker_ipcs = AgentBrokerIpcManager(
            root=root,
            handler=lambda *_: asyncio.sleep(0),
            clock_milliseconds=lambda: 1_752_355_200_000,
        )
        # broker 扫描器即使先于运行时扫描器执行，也必须放过真实存活的运行时
        # 控制套接字。
        assert await broker_ipcs.reconcile_orphans() == 1
        assert (stale_runtime / "control.sock").exists()
        stale_broker.mkdir()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(stale_broker / "admit.sock"))
        startup = AgentStartupReconciler(
            state=State(), runtime=Runtime(), volumes=Volumes(),
            secrets=Secrets(), ipcs=runtime_ipcs, broker_ipcs=broker_ipcs,
            clock=lambda: 1_752_355_200,
        )
        with caplog.at_level(logging.DEBUG):
            report = await startup.run()
            assert report.removed_ipc_epochs == report.removed_broker_ipc_epochs == 1
            assert report.failed_state_workspace_ids == (workspace_id,)
            assert calls == [()]
            second = await startup.run()
            assert second.removed_ipc_epochs == second.removed_broker_ipc_epochs == 0
        assert not stale_runtime.exists()
        assert not stale_broker.exists()
        assert marker.read_text() == "preserve"
        assert symlink.is_symlink()
        assert (root / "b-NOT-OWNED").is_symlink()
        assert "outside workspace IPC namespace" in caplog.text
        assert "outside broker IPC namespace" in caplog.text
        for private in (str(root), workspace_id, unknown.name, symlink.name):
            assert private not in caplog.text
    finally:
        shutil.rmtree(root)
