from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from workspace_runtime_contracts import (
    RuntimeStartCommand,
    RuntimeStopCommand,
)


class AgentStateError(RuntimeError):
    pass


class StaleAgentCommand(AgentStateError):
    pass


class AgentIdempotencyConflict(AgentStateError):
    pass


class AgentStateConflict(AgentStateError):
    pass


class AgentOperationFailed(AgentStateError):
    pass


@dataclass(frozen=True)
class AgentRuntimeRecord:
    workspace_id: str
    highest_fencing_epoch: int
    lease_id: str
    placement_version: int
    spec_sha256: str
    runtime_id: str
    state: str
    container_id: str | None
    writer_epoch: int | None
    lease_expires_at: int
    storage_mode: str
    updated_at: int


@dataclass(frozen=True)
class AgentOperationDecision:
    record: AgentRuntimeRecord
    reused: bool
    previous_fencing_epoch: int
    forced_with_unsaved_risk: bool = False


class AgentStateStore:
    SCHEMA_VERSION = 3

    def __init__(self, database: str | Path) -> None:
        self._database = Path(database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._database,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            metadata_exists = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'agent_schema_metadata'
                """
            ).fetchone()
            if metadata_exists is not None:
                try:
                    version_row = connection.execute(
                        """
                        SELECT schema_version FROM agent_schema_metadata
                        WHERE schema_name = 'workspace_runtime_agent'
                        """
                    ).fetchone()
                except sqlite3.DatabaseError as error:
                    raise AgentStateError(
                        "Agent state schema metadata is invalid"
                    ) from error
                if version_row is None:
                    raise AgentStateError("Agent state schema metadata is missing")
                version = version_row[0]
                if version > self.SCHEMA_VERSION:
                    raise AgentStateError(
                        "Agent state schema is newer than this Agent"
                    )
                if version < 1:
                    raise AgentStateError("Agent state schema version is invalid")
                if version < self.SCHEMA_VERSION:
                    self._migrate(connection, version)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_schema_metadata (
                    schema_name TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL
                );
                INSERT INTO agent_schema_metadata(schema_name, schema_version)
                VALUES ('workspace_runtime_agent', 3)
                ON CONFLICT(schema_name) DO NOTHING;

                CREATE TABLE IF NOT EXISTS agent_runtime_state (
                    workspace_id TEXT PRIMARY KEY,
                    highest_fencing_epoch INTEGER NOT NULL,
                    lease_id TEXT NOT NULL,
                    placement_version INTEGER NOT NULL,
                    spec_sha256 TEXT NOT NULL,
                    runtime_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('fencing', 'starting', 'running', 'stopping', 'stopped', 'failed')
                    ),
                    container_id TEXT,
                    writer_epoch INTEGER,
                    lease_expires_at INTEGER NOT NULL DEFAULT 0,
                    storage_mode TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_operations (
                    idempotency_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('start', 'stop')),
                    request_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    fencing_epoch INTEGER NOT NULL,
                    placement_version INTEGER NOT NULL,
                    spec_sha256 TEXT,
                    forced_with_unsaved_risk INTEGER NOT NULL DEFAULT 0 CHECK (
                        forced_with_unsaved_risk IN (0, 1)
                    ),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS agent_operations_workspace_idx
                    ON agent_operations(workspace_id, fencing_epoch);
                """
            )
            version = connection.execute(
                """
                SELECT schema_version FROM agent_schema_metadata
                WHERE schema_name = 'workspace_runtime_agent'
                """
            ).fetchone()[0]
            if version != self.SCHEMA_VERSION:
                raise AgentStateError("Agent state schema is newer than this Agent")
        finally:
            connection.close()

    @classmethod
    def _migrate(cls, connection: sqlite3.Connection, version: int) -> None:
        try:
            connection.execute("BEGIN IMMEDIATE")
            if version == 1:
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(agent_operations)"
                    ).fetchall()
                }
                if not columns:
                    raise AgentStateError("Agent operation state table is missing")
                if "forced_with_unsaved_risk" not in columns:
                    connection.execute(
                        """
                        ALTER TABLE agent_operations
                        ADD COLUMN forced_with_unsaved_risk INTEGER NOT NULL DEFAULT 0
                        CHECK (forced_with_unsaved_risk IN (0, 1))
                        """
                    )
                version = 2
            if version == 2:
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(agent_runtime_state)"
                    ).fetchall()
                }
                if columns and "lease_expires_at" not in columns:
                    connection.execute(
                        """
                        ALTER TABLE agent_runtime_state
                        ADD COLUMN lease_expires_at INTEGER NOT NULL DEFAULT 0
                        """
                    )
                if columns and "storage_mode" not in columns:
                    connection.execute(
                        """
                        ALTER TABLE agent_runtime_state
                        ADD COLUMN storage_mode TEXT NOT NULL DEFAULT ''
                        """
                    )
                version = 3
            if version != cls.SCHEMA_VERSION:
                raise AgentStateError("Agent state schema migration path is unavailable")
            connection.execute(
                """
                UPDATE agent_schema_metadata SET schema_version = ?
                WHERE schema_name = 'workspace_runtime_agent'
                """,
                (cls.SCHEMA_VERSION,),
            )
            connection.commit()
        except Exception as error:
            if connection.in_transaction:
                connection.rollback()
            if isinstance(error, AgentStateError):
                raise
            raise AgentStateError("Agent state schema migration failed") from error

    @staticmethod
    def _record(row: sqlite3.Row) -> AgentRuntimeRecord:
        return AgentRuntimeRecord(
            workspace_id=row["workspace_id"],
            highest_fencing_epoch=row["highest_fencing_epoch"],
            lease_id=row["lease_id"],
            placement_version=row["placement_version"],
            spec_sha256=row["spec_sha256"],
            runtime_id=row["runtime_id"],
            state=row["state"],
            container_id=row["container_id"],
            writer_epoch=row["writer_epoch"],
            lease_expires_at=row["lease_expires_at"],
            storage_mode=row["storage_mode"],
            updated_at=row["updated_at"],
        )

    def get(self, workspace_id: str) -> AgentRuntimeRecord | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM agent_runtime_state WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else self._record(row)

    def list_volume_usage_candidates(
        self, *, limit: int = 10_000
    ) -> tuple[AgentRuntimeRecord, ...]:
        if type(limit) is not int or not 1 <= limit <= 100_000:
            raise ValueError("Agent Runtime list limit is invalid")
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM agent_runtime_state
                ORDER BY workspace_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        finally:
            connection.close()
        return tuple(self._record(row) for row in rows)

    def list_recoverable_runtimes(
        self, *, now: int, limit: int = 10_000
    ) -> tuple[AgentRuntimeRecord, ...]:
        if (
            isinstance(now, bool)
            or not isinstance(now, int)
            or now < 1
            or type(limit) is not int
            or not 1 <= limit <= 100_000
        ):
            raise ValueError("Agent Runtime recovery boundary is invalid")
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM agent_runtime_state
                WHERE state = 'running'
                  AND container_id IS NOT NULL
                  AND writer_epoch IS NOT NULL
                  AND lease_expires_at > ?
                  AND storage_mode IN ('node_local', 'shared')
                ORDER BY workspace_id
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        finally:
            connection.close()
        return tuple(self._record(row) for row in rows)

    def mark_all_absent(
        self, *, now: int, keep_workspace_ids: tuple[str, ...] = ()
    ) -> tuple[str, ...]:
        if isinstance(now, bool) or not isinstance(now, int) or now < 1:
            raise ValueError("Agent reconcile timestamp is invalid")
        if (
            not isinstance(keep_workspace_ids, tuple)
            or len(set(keep_workspace_ids)) != len(keep_workspace_ids)
        ):
            raise ValueError("Agent reconcile keep set is invalid")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT workspace_id FROM agent_runtime_state
                WHERE state NOT IN ('stopped', 'failed')
                   OR container_id IS NOT NULL
                   OR writer_epoch IS NOT NULL
                ORDER BY workspace_id
                """
            ).fetchall()
            workspace_ids = tuple(
                row["workspace_id"]
                for row in rows
                if row["workspace_id"] not in keep_workspace_ids
            )
            if workspace_ids:
                placeholders = ",".join("?" for _ in workspace_ids)
                connection.execute(
                    f"""
                    UPDATE agent_runtime_state
                    SET state = 'failed', container_id = NULL,
                        writer_epoch = NULL, updated_at = ?
                    WHERE workspace_id IN ({placeholders})
                    """,
                    (now, *workspace_ids),
                )
                connection.execute(
                    f"""
                    UPDATE agent_operations
                    SET status = 'failed', updated_at = ?
                    WHERE status = 'pending'
                      AND workspace_id IN ({placeholders})
                    """,
                    (now, *workspace_ids),
                )
            connection.commit()
            return workspace_ids
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_absent(
        self,
        workspace_id: str,
        *,
        maximum_fencing_epoch: int,
        now: int,
    ) -> AgentRuntimeRecord | None:
        if (
            isinstance(maximum_fencing_epoch, bool)
            or not isinstance(maximum_fencing_epoch, int)
            or maximum_fencing_epoch < 1
            or isinstance(now, bool)
            or not isinstance(now, int)
            or now < 1
        ):
            raise ValueError("Agent Runtime absence boundary is invalid")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM agent_runtime_state WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            record = self._record(row)
            if record.highest_fencing_epoch > maximum_fencing_epoch:
                raise StaleAgentCommand(
                    "Runtime absence command is older than local state"
                )
            state = "stopped" if record.state == "stopped" else "failed"
            connection.execute(
                """
                UPDATE agent_runtime_state
                SET state = ?, container_id = NULL, writer_epoch = NULL,
                    updated_at = ?
                WHERE workspace_id = ?
                """,
                (state, now, workspace_id),
            )
            connection.execute(
                """
                UPDATE agent_operations
                SET status = 'failed', updated_at = ?
                WHERE workspace_id = ? AND status = 'pending'
                  AND fencing_epoch <= ?
                """,
                (now, workspace_id, maximum_fencing_epoch),
            )
            updated = self._required_record(connection, workspace_id)
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def begin_start(
        self,
        command: RuntimeStartCommand,
        *,
        now: int,
    ) -> AgentOperationDecision:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            repeated = connection.execute(
                "SELECT * FROM agent_operations WHERE idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            if repeated is not None:
                self._assert_start_operation(command, repeated)
                record = self._required_record(connection, command.spec.workspace_id)
                if (
                    record.highest_fencing_epoch != command.lease.fencing_epoch
                    or record.lease_id != command.lease.lease_id
                    or record.placement_version != command.lease.placement_version
                    or record.spec_sha256 != command.spec_sha256
                ):
                    raise StaleAgentCommand("start replay is stale")
                if repeated["status"] == "succeeded":
                    if record.state != "running":
                        raise AgentStateConflict("start operation is no longer running")
                    connection.commit()
                    return AgentOperationDecision(
                        record=record,
                        reused=True,
                        previous_fencing_epoch=record.highest_fencing_epoch,
                    )
                if repeated["status"] == "failed":
                    raise AgentOperationFailed("start operation previously failed")
                if record.state not in {"fencing", "starting"}:
                    raise AgentStateConflict("start operation is no longer pending")
                connection.commit()
                return AgentOperationDecision(
                    record=record,
                    reused=False,
                    previous_fencing_epoch=max(
                        0, command.lease.fencing_epoch - 1
                    ),
                )

            current_row = connection.execute(
                "SELECT * FROM agent_runtime_state WHERE workspace_id = ?",
                (command.spec.workspace_id,),
            ).fetchone()
            previous_epoch = 0
            if current_row is not None:
                previous_epoch = current_row["highest_fencing_epoch"]
                if command.lease.fencing_epoch < previous_epoch:
                    raise StaleAgentCommand("start fencing epoch is stale")
                if command.lease.fencing_epoch == previous_epoch:
                    raise AgentStateConflict("fencing epoch was already accepted")
                if command.lease.lease_id == current_row["lease_id"]:
                    raise AgentStateConflict(
                        "a higher fencing epoch requires a new lease"
                    )
                if (
                    command.lease.placement_version
                    < current_row["placement_version"]
                ):
                    raise AgentStateConflict("placement version cannot regress")

            connection.execute(
                """
                INSERT INTO agent_operations(
                    idempotency_key, kind, request_id, workspace_id, lease_id,
                    fencing_epoch, placement_version, spec_sha256, status,
                    created_at, updated_at
                ) VALUES (?, 'start', ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    command.idempotency_key,
                    command.request_id,
                    command.spec.workspace_id,
                    command.lease.lease_id,
                    command.lease.fencing_epoch,
                    command.lease.placement_version,
                    command.spec_sha256,
                    now,
                    now,
                ),
            )
            container_id = None if current_row is None else current_row["container_id"]
            writer_epoch = None if current_row is None else current_row["writer_epoch"]
            connection.execute(
                """
                INSERT INTO agent_runtime_state(
                    workspace_id, highest_fencing_epoch, lease_id, placement_version,
                    spec_sha256, runtime_id, state, container_id, writer_epoch,
                    lease_expires_at, storage_mode, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'fencing', ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    highest_fencing_epoch = excluded.highest_fencing_epoch,
                    lease_id = excluded.lease_id,
                    placement_version = excluded.placement_version,
                    spec_sha256 = excluded.spec_sha256,
                    runtime_id = excluded.runtime_id,
                    lease_expires_at = excluded.lease_expires_at,
                    storage_mode = excluded.storage_mode,
                    state = 'fencing',
                    updated_at = excluded.updated_at
                """,
                (
                    command.spec.workspace_id,
                    command.lease.fencing_epoch,
                    command.lease.lease_id,
                    command.lease.placement_version,
                    command.spec_sha256,
                    command.lease.runtime_id,
                    container_id,
                    writer_epoch,
                    command.lease.expires_at,
                    command.spec.volume.storage_mode,
                    now,
                ),
            )
            record = self._required_record(connection, command.spec.workspace_id)
            connection.commit()
            return AgentOperationDecision(
                record=record,
                reused=False,
                previous_fencing_epoch=previous_epoch,
            )
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_starting(
        self, command: RuntimeStartCommand, *, writer_epoch: int, now: int
    ) -> None:
        self._update_start(
            command,
            state="starting",
            container_id=None,
            writer_epoch=writer_epoch,
            operation_status="pending",
            now=now,
        )

    def mark_running(
        self,
        command: RuntimeStartCommand,
        *,
        container_id: str,
        writer_epoch: int,
        now: int,
    ) -> AgentRuntimeRecord:
        return self._update_start(
            command,
            state="running",
            container_id=container_id,
            writer_epoch=writer_epoch,
            operation_status="succeeded",
            now=now,
        )

    def renew_lease(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        placement_version: int,
        expires_at: int,
        now: int,
    ) -> AgentRuntimeRecord:
        if (
            isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
            or isinstance(now, bool)
            or not isinstance(now, int)
            or expires_at <= now
        ):
            raise ValueError("lease renewal expiry is invalid")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = self._required_record(connection, workspace_id)
            if (
                record.state != "running"
                or record.lease_id != lease_id
                or record.highest_fencing_epoch != fencing_epoch
                or record.placement_version != placement_version
            ):
                raise AgentStateConflict("lease renewal does not match current runtime")
            if expires_at < record.lease_expires_at:
                raise AgentStateConflict("lease renewal expiry regressed")
            if expires_at == record.lease_expires_at:
                connection.commit()
                return record
            connection.execute(
                """
                UPDATE agent_runtime_state
                SET lease_expires_at = ?, updated_at = ?
                WHERE workspace_id = ?
                """,
                (expires_at, now, workspace_id),
            )
            updated = self._required_record(connection, workspace_id)
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_start_failed(
        self,
        command: RuntimeStartCommand,
        *,
        runtime_absent: bool,
        writer_released: bool,
        now: int,
    ) -> AgentRuntimeRecord:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = self._required_record(connection, command.spec.workspace_id)
            if record.highest_fencing_epoch != command.lease.fencing_epoch:
                raise StaleAgentCommand("start failure completion is stale")
            connection.execute(
                """
                UPDATE agent_runtime_state
                SET state = 'failed',
                    container_id = CASE WHEN ? THEN NULL ELSE container_id END,
                    writer_epoch = CASE WHEN ? THEN NULL ELSE writer_epoch END,
                    updated_at = ?
                WHERE workspace_id = ?
                """,
                (
                    runtime_absent,
                    writer_released,
                    now,
                    command.spec.workspace_id,
                ),
            )
            connection.execute(
                """
                UPDATE agent_operations SET status = 'failed', updated_at = ?
                WHERE idempotency_key = ?
                """,
                (now, command.idempotency_key),
            )
            updated = self._required_record(connection, command.spec.workspace_id)
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _update_start(
        self,
        command: RuntimeStartCommand,
        *,
        state: str,
        container_id: str | None,
        writer_epoch: int | None,
        operation_status: str,
        now: int,
    ) -> AgentRuntimeRecord:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = self._required_record(connection, command.spec.workspace_id)
            if (
                record.highest_fencing_epoch != command.lease.fencing_epoch
                or record.lease_id != command.lease.lease_id
                or record.spec_sha256 != command.spec_sha256
            ):
                raise StaleAgentCommand("start completion is stale")
            if state == "running" and record.lease_expires_at <= now:
                raise AgentStateConflict("lease expired during runtime start")
            connection.execute(
                """
                UPDATE agent_runtime_state
                SET state = ?, container_id = ?, writer_epoch = ?, updated_at = ?
                WHERE workspace_id = ?
                """,
                (state, container_id, writer_epoch, now, command.spec.workspace_id),
            )
            connection.execute(
                """
                UPDATE agent_operations SET status = ?, updated_at = ?
                WHERE idempotency_key = ?
                """,
                (operation_status, now, command.idempotency_key),
            )
            updated = self._required_record(connection, command.spec.workspace_id)
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def validate_stop(command: RuntimeStopCommand, record: AgentRuntimeRecord) -> None:
        if command.fencing_epoch < record.highest_fencing_epoch:
            raise StaleAgentCommand("stop fencing epoch is stale")
        if (
            command.fencing_epoch != record.highest_fencing_epoch
            or command.lease_id != record.lease_id
            or command.placement_version != record.placement_version
        ):
            raise AgentStateConflict("stop command does not match current runtime")

    def begin_stop(
        self,
        command: RuntimeStopCommand,
        *,
        now: int,
    ) -> AgentOperationDecision:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            repeated = connection.execute(
                "SELECT * FROM agent_operations WHERE idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            if repeated is not None:
                self._assert_stop_operation(command, repeated)
                record = self._required_record(connection, command.workspace_id)
                self.validate_stop(command, record)
                if repeated["status"] == "succeeded" or record.state == "stopped":
                    connection.commit()
                    return AgentOperationDecision(
                        record=record,
                        reused=True,
                        previous_fencing_epoch=record.highest_fencing_epoch,
                        forced_with_unsaved_risk=bool(
                            repeated["forced_with_unsaved_risk"]
                        ),
                    )
                connection.execute(
                    """
                    UPDATE agent_operations SET status = 'pending', updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (now, command.idempotency_key),
                )
                connection.execute(
                    """
                    UPDATE agent_runtime_state SET state = 'stopping', updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (now, command.workspace_id),
                )
                updated = self._required_record(connection, command.workspace_id)
                connection.commit()
                return AgentOperationDecision(
                    record=updated,
                    reused=False,
                    previous_fencing_epoch=updated.highest_fencing_epoch,
                )

            record = self._required_record(connection, command.workspace_id)
            self.validate_stop(command, record)
            connection.execute(
                """
                INSERT INTO agent_operations(
                    idempotency_key, kind, request_id, workspace_id, lease_id,
                    fencing_epoch, placement_version, spec_sha256, status,
                    created_at, updated_at
                ) VALUES (?, 'stop', ?, ?, ?, ?, ?, NULL, 'pending', ?, ?)
                """,
                (
                    command.idempotency_key,
                    command.request_id,
                    command.workspace_id,
                    command.lease_id,
                    command.fencing_epoch,
                    command.placement_version,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE agent_runtime_state SET state = 'stopping', updated_at = ?
                WHERE workspace_id = ?
                """,
                (now, command.workspace_id),
            )
            updated = self._required_record(connection, command.workspace_id)
            connection.commit()
            return AgentOperationDecision(
                record=updated,
                reused=False,
                previous_fencing_epoch=updated.highest_fencing_epoch,
            )
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_stopped(
        self,
        command: RuntimeStopCommand,
        *,
        forced_with_unsaved_risk: bool,
        now: int,
    ) -> AgentRuntimeRecord:
        if not isinstance(forced_with_unsaved_risk, bool):
            raise TypeError("forced_with_unsaved_risk must be a bool")
        return self._finish_stop(
            command,
            succeeded=True,
            forced_with_unsaved_risk=forced_with_unsaved_risk,
            now=now,
        )

    def mark_stop_failed(
        self, command: RuntimeStopCommand, *, now: int,
        runtime_absent: bool = False, writer_released: bool = False,
    ) -> AgentRuntimeRecord:
        return self._finish_stop(
            command,
            succeeded=False,
            runtime_absent=runtime_absent,
            writer_released=writer_released,
            forced_with_unsaved_risk=False,
            now=now,
        )

    def _finish_stop(
        self,
        command: RuntimeStopCommand,
        *,
        succeeded: bool,
        runtime_absent: bool = False,
        writer_released: bool = False,
        forced_with_unsaved_risk: bool,
        now: int,
    ) -> AgentRuntimeRecord:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = self._required_record(connection, command.workspace_id)
            if (
                command.fencing_epoch != record.highest_fencing_epoch
                or command.lease_id != record.lease_id
            ):
                raise StaleAgentCommand("stop completion is stale")
            if not succeeded and runtime_absent:
                connection.execute(
                    """
                    UPDATE agent_runtime_state SET container_id = NULL,
                        writer_epoch = CASE WHEN ? THEN NULL ELSE writer_epoch END,
                        updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (writer_released, now, command.workspace_id),
                )
            if succeeded:
                connection.execute(
                    """
                    UPDATE agent_runtime_state
                    SET state = 'stopped', container_id = NULL,
                        writer_epoch = NULL, updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (now, command.workspace_id),
                )
            connection.execute(
                """
                UPDATE agent_operations
                SET status = ?, forced_with_unsaved_risk = ?, updated_at = ?
                WHERE idempotency_key = ?
                """,
                (
                    "succeeded" if succeeded else "failed",
                    int(forced_with_unsaved_risk),
                    now,
                    command.idempotency_key,
                ),
            )
            updated = self._required_record(connection, command.workspace_id)
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _required_record(
        connection: sqlite3.Connection, workspace_id: str
    ) -> AgentRuntimeRecord:
        row = connection.execute(
            "SELECT * FROM agent_runtime_state WHERE workspace_id = ?",
            (workspace_id,),
        ).fetchone()
        if row is None:
            raise AgentStateConflict("Workspace runtime state is unavailable")
        return AgentStateStore._record(row)

    @staticmethod
    def _assert_start_operation(
        command: RuntimeStartCommand, row: sqlite3.Row
    ) -> None:
        if (
            row["kind"] != "start"
            or row["request_id"] != command.request_id
            or row["workspace_id"] != command.spec.workspace_id
            or row["lease_id"] != command.lease.lease_id
            or row["fencing_epoch"] != command.lease.fencing_epoch
            or row["placement_version"] != command.lease.placement_version
            or row["spec_sha256"] != command.spec_sha256
        ):
            raise AgentIdempotencyConflict(
                "start idempotency key was reused with different input"
            )

    @staticmethod
    def _assert_stop_operation(
        command: RuntimeStopCommand, row: sqlite3.Row
    ) -> None:
        if (
            row["kind"] != "stop"
            or row["request_id"] != command.request_id
            or row["workspace_id"] != command.workspace_id
            or row["lease_id"] != command.lease_id
            or row["fencing_epoch"] != command.fencing_epoch
            or row["placement_version"] != command.placement_version
        ):
            raise AgentIdempotencyConflict(
                "stop idempotency key was reused with different input"
            )
