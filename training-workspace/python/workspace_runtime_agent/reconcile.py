from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .runtime import RuntimeObservation
from .state import AgentRuntimeRecord


@dataclass(frozen=True)
class AgentStartupReconcileReport:
    recovered_runtime_records: tuple[AgentRuntimeRecord, ...]
    removed_runtime_workspace_ids: tuple[str, ...]
    released_writer_workspace_ids: tuple[str, ...]
    removed_staging_directories: int
    recovered_swap_transactions: int
    removed_recovery_temporaries: int
    removed_secret_epochs: int
    removed_ipc_epochs: int
    removed_broker_ipc_epochs: int
    failed_state_workspace_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "recovered_runtime_workspace_ids": tuple(
                record.workspace_id for record in self.recovered_runtime_records
            ),
            "removed_runtime_workspace_ids": self.removed_runtime_workspace_ids,
            "released_writer_workspace_ids": self.released_writer_workspace_ids,
            "removed_staging_directories": self.removed_staging_directories,
            "recovered_swap_transactions": self.recovered_swap_transactions,
            "removed_recovery_temporaries": self.removed_recovery_temporaries,
            "removed_secret_epochs": self.removed_secret_epochs,
            "removed_ipc_epochs": self.removed_ipc_epochs,
            "removed_broker_ipc_epochs": self.removed_broker_ipc_epochs,
            "failed_state_workspace_ids": self.failed_state_workspace_ids,
        }


class AgentStartupReconciler:
    def __init__(
        self,
        *,
        state,
        runtime,
        volumes,
        secrets,
        ipcs,
        broker_ipcs,
        clock,
    ) -> None:
        for dependency in (state, runtime, volumes, secrets, ipcs, broker_ipcs):
            if dependency is None:
                raise TypeError("Agent startup reconciler dependency is unavailable")
        if not callable(clock):
            raise TypeError("Agent startup reconcile clock is invalid")
        self._state = state
        self._runtime = runtime
        self._volumes = volumes
        self._secrets = secrets
        self._ipcs = ipcs
        self._broker_ipcs = broker_ipcs
        self._clock = clock

    async def run(self) -> AgentStartupReconcileReport:
        now = int(self._clock())
        if now < 1:
            raise RuntimeError("Agent startup reconcile timestamp is invalid")
        candidates = tuple(
            await asyncio.to_thread(
                self._state.list_recoverable_runtimes,
                now=now,
            )
        )
        candidate_bindings = {
            record.workspace_id: (
                record.highest_fencing_epoch,
                record.spec_sha256,
            )
            for record in candidates
        }
        removed_runtime = list(await self._runtime.reconcile(candidate_bindings))
        reconciled_candidates: list[AgentRuntimeRecord] = []
        for record in candidates:
            if record.workspace_id in removed_runtime:
                continue
            try:
                observation = await self._runtime.inspect_workspace(record.workspace_id)
            except Exception:
                observation = None
            if self._matches_recoverable_runtime(record, observation):
                reconciled_candidates.append(record)

        recovered_bindings = {
            record.workspace_id: (
                record.highest_fencing_epoch,
                record.spec_sha256,
            )
            for record in reconciled_candidates
        }
        if recovered_bindings != candidate_bindings:
            removed_runtime.extend(await self._runtime.reconcile(recovered_bindings))
        recovered = tuple(
            record
            for record in reconciled_candidates
            if record.workspace_id not in removed_runtime
        )
        valid_writer_epochs = {
            record.workspace_id: record.writer_epoch
            for record in recovered
            if record.writer_epoch is not None
        }
        valid_runtime_epochs = {
            record.workspace_id: record.highest_fencing_epoch
            for record in recovered
        }
        volume_result = await self._volumes.reconcile_orphans(valid_writer_epochs)
        if not isinstance(volume_result, dict) or set(volume_result) != {
            "released_writer_workspace_ids",
            "removed_staging_directories",
            "recovered_swap_transactions",
            "removed_recovery_temporaries",
        }:
            raise RuntimeError("Agent volume reconcile result is invalid")
        released_writers = tuple(volume_result["released_writer_workspace_ids"])
        removed_staging = self._count(
            volume_result["removed_staging_directories"],
            "staging directories",
        )
        recovered_swaps = self._count(
            volume_result["recovered_swap_transactions"],
            "swap transactions",
        )
        removed_recoveries = self._count(
            volume_result["removed_recovery_temporaries"],
            "recovery temporaries",
        )
        removed_secrets = self._count(
            await self._secrets.reconcile_orphans(valid_runtime_epochs),
            "secret epochs",
        )
        removed_ipcs = self._count(
            await self._ipcs.reconcile_orphans(valid_runtime_epochs),
            "IPC epochs",
        )
        removed_broker_ipcs = self._count(
            await self._broker_ipcs.reconcile_orphans(),
            "broker IPC epochs",
        )
        failed_state = tuple(
            await asyncio.to_thread(
                self._state.mark_all_absent,
                now=now,
                keep_workspace_ids=tuple(record.workspace_id for record in recovered),
            )
        )
        return AgentStartupReconcileReport(
            recovered_runtime_records=recovered,
            removed_runtime_workspace_ids=tuple(sorted(set(removed_runtime))),
            released_writer_workspace_ids=released_writers,
            removed_staging_directories=removed_staging,
            recovered_swap_transactions=recovered_swaps,
            removed_recovery_temporaries=removed_recoveries,
            removed_secret_epochs=removed_secrets,
            removed_ipc_epochs=removed_ipcs,
            removed_broker_ipc_epochs=removed_broker_ipcs,
            failed_state_workspace_ids=failed_state,
        )

    @staticmethod
    def _matches_recoverable_runtime(
        record: AgentRuntimeRecord,
        observation: RuntimeObservation | None,
    ) -> bool:
        return (
            isinstance(observation, RuntimeObservation)
            and observation.workspace_id == record.workspace_id
            and observation.container_id == record.container_id
            and observation.runtime_id == record.runtime_id
            and observation.fencing_epoch == record.highest_fencing_epoch
            and observation.placement_version == record.placement_version
            and observation.spec_sha256 == record.spec_sha256
            and observation.managed is True
            and observation.running is True
            and observation.healthy is True
            # A broker sidecar owns an AF_UNIX admission binding in the Agent
            # process.  After an Agent restart that binding cannot be safely
            # reconstructed for a still-running sidecar, so recover it by
            # fencing and letting the control plane start a fresh generation.
            and observation.inference_broker_required is False
            and isinstance(observation.container_port, int)
            and 1 <= observation.container_port <= 65535
            and isinstance(observation.local_port, int)
            and 1 <= observation.local_port <= 65535
        )

    @staticmethod
    def _count(value: object, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RuntimeError(f"Agent reconciled {label} count is invalid")
        return value


__all__ = ["AgentStartupReconcileReport", "AgentStartupReconciler"]
