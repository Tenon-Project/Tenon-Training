from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_agent_startup_reconcile_cleans_runtime_volume_secret_ipc_and_state():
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
