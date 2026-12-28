"""Runtime Agent 的本地 SQLite 状态存储：运行时事实、租约与操作幂等。

Agent 私有状态只存在于本节点。启动/停止流程都以「围栏代次 + 租约 + 放置版本 +
规格摘要」四元组做乐观并发控制，幂等键落在 agent_operations 表上，重复请求要么
复用结论要么按冲突拒绝，绝不重复产生副作用。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from workspace_runtime_contracts import (
    RuntimeStartCommand,
    RuntimeStopCommand,
)


class AgentStateError(RuntimeError):
    """Agent 本地状态操作失败时抛出的基类错误。"""

    pass


class StaleAgentCommand(AgentStateError):
    """命令的围栏代次或租约落后于本地状态，属于过期命令。"""

    pass


class AgentIdempotencyConflict(AgentStateError):
    """同一幂等键被用于不同输入时抛出的冲突错误。"""

    pass


class AgentStateConflict(AgentStateError):
    """命令与当前运行时状态不一致时抛出的冲突错误。"""

    pass


class AgentOperationFailed(AgentStateError):
    """重放一个此前已失败的操作时抛出的错误。"""

    pass


@dataclass(frozen=True)
class AgentRuntimeRecord:
    """单个工作区的运行时状态事实。

    这是 Agent 侧判断「该不该 fence、该不该复用容器、租约是否还有效」的唯一依据。
    """

    workspace_id: str
    # 已接受过的最大围栏代次，用于拒绝过期命令。
    highest_fencing_epoch: int
    lease_id: str
    placement_version: int
    # 启动规格的 SHA-256，用于识别规格漂移。
    spec_sha256: str
    runtime_id: str
    # fencing / starting / running / stopping / stopped / failed 之一。
    state: str
    # 承载运行时的容器 ID；未创建或已释放时为 None。
    container_id: str | None
    # 卷写入者代次；用于卷独占判定，未持有时为 None。
    writer_epoch: int | None
    # 租约到期时间戳（毫秒）。
    lease_expires_at: int
    # 卷存储模式，仅 node_local 与 shared 参与启动恢复。
    storage_mode: str
    updated_at: int


@dataclass(frozen=True)
class AgentOperationDecision:
    """一次启动/停止操作的裁决结果。"""

    # 裁决后读到的运行时事实。
    record: AgentRuntimeRecord
    # True 表示本次是复用既有结论，不产生新副作用。
    reused: bool
    # 本次操作之前的围栏代次，供调用方决定是否需要 fence。
    previous_fencing_epoch: int
    # True 表示这是一次带未保存数据风险的强制停止。
    forced_with_unsaved_risk: bool = False


class AgentStateStore:
    """Agent 本地状态存储，封装建表、迁移与全部状态变更事务。"""

    # 当前 schema 版本；比它更高的库会被拒绝启动。
    SCHEMA_VERSION = 3

    def __init__(self, database: str | Path) -> None:
        """打开（必要时创建）状态库并完成 schema 初始化或迁移。

        Args:
            database: SQLite 数据库文件路径。
        """
        self._database = Path(database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        """建立一条带忙等待超时与行工厂的短连接。

        Returns:
            已设置 busy_timeout 与 Row 行工厂的连接。
        """
        connection = sqlite3.connect(
            self._database,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        """切换到 WAL 模式，按已有版本号决定迁移或建表，并核对最终版本。

        Raises:
            AgentStateError: schema 元数据不可读或缺失、库版本高于本 Agent、版本
                小于 1，或建表后版本仍与 SCHEMA_VERSION 不一致。
        """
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
        """在单事务内把旧版本库逐级迁移到当前版本。

        1 → 2 为 agent_operations 补 forced_with_unsaved_risk；2 → 3 为
        agent_runtime_state 补 lease_expires_at 与 storage_mode。任一步失败即整体
        回滚。

        Args:
            connection: 已开启的数据库连接。
            version: 库当前的 schema 版本。

        Raises:
            AgentStateError: 目标表缺失、迁移路径不存在，或迁移过程本身失败。
        """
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
        """把一行数据库记录转为不可变的运行时事实对象。

        Args:
            row: agent_runtime_state 表的一行。

        Returns:
            对应的运行时记录对象。
        """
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
        """读取单个工作区的运行时事实。

        Args:
            workspace_id: 工作区 ID。

        Returns:
            对应的运行时记录；尚无记录时返回 None。
        """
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
        """按工作区 ID 顺序列出卷使用情况的候选记录。

        Args:
            limit: 返回条数上限，取值 1 到 100000。

        Returns:
            运行时记录元组，按 workspace_id 升序。

        Raises:
            ValueError: limit 不是 1 到 100000 之间的整数。
        """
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
        """列出 Agent 重启后可安全恢复的运行时。

        只返回仍处于 running、持有容器与写入者代次、租约未过期且存储模式属于
        node_local 或 shared 的记录；其余一律不纳入恢复范围。

        Args:
            now: 当前毫秒时间戳。
            limit: 返回条数上限，取值 1 到 100000。

        Returns:
            可恢复的运行时记录元组，按 workspace_id 升序。

        Raises:
            ValueError: now 或 limit 不合规。
        """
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
        """把除保留集合之外的全部运行时标记为 failed，并作废其待处理操作。

        用于 Agent 重启后的一次性对账：任何仍持有容器或写入者代次的记录都必须在
        没有真实容器支撑时被判定为失败。

        Args:
            now: 当前毫秒时间戳。
            keep_workspace_ids: 需要保留、不参与本次标记的工作区 ID 元组。

        Returns:
            实际被标记的工作区 ID 元组。

        Raises:
            ValueError: now 非正整数，或保留集合不是无重复的元组。
        """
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
        """把单个工作区标记为容器已消失。

        原本就是 stopped 的记录落为 stopped，其余落为 failed；同时清空容器与写入者
        代次，并作废该代次上限之内的待处理停止操作。

        Args:
            workspace_id: 工作区 ID。
            maximum_fencing_epoch: 命令所声明的最大围栏代次。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录；该工作区尚无记录时返回 None。

        Raises:
            ValueError: 代次或时间戳不合规。
            StaleAgentCommand: 本地最高围栏代次高于命令声明值，命令已过期。
        """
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
        """受理一次启动命令：命中幂等键则复用结论，否则写入 fencing 状态。

        首次受理时校验代次严格递增、提高代次必须换新租约、放置版本不得回退，然后
        在同事务内插入待处理操作并把运行时置为 fencing。

        Args:
            command: 启动命令。
            now: 当前毫秒时间戳。

        Returns:
            操作裁决结果，含是否复用与先前的围栏代次。

        Raises:
            StaleAgentCommand: 重放已过期，或代次落后于本地状态。
            AgentStateConflict: 代次已被接受、提高代次沿用旧租约、放置版本回退，
                或重放时运行时已不在预期状态。
            AgentStateError: 幂等键被用于不同输入，或重放的操作此前已失败。
        """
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
        """把运行时置为 starting 并记下卷写入者代次。

        Args:
            command: 对应的启动命令。
            writer_epoch: 已取得的卷写入者代次。
            now: 当前毫秒时间戳。
        """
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
        """把运行时置为 running，记录容器与写入者代次并把操作标记为成功。

        Args:
            command: 对应的启动命令。
            container_id: 已创建的容器 ID。
            writer_epoch: 已取得的卷写入者代次。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录。
        """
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
        """续租：只允许在代次、租约与放置版本都吻合时把到期时间前推。

        Args:
            workspace_id: 工作区 ID。
            lease_id: 租约 ID。
            fencing_epoch: 围栏代次。
            placement_version: 放置版本。
            expires_at: 新的租约到期时间戳（毫秒）。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录；到期时间相同则原样返回。

        Raises:
            ValueError: 到期时间或当前时间不合规。
            AgentStateConflict: 与当前运行时不匹配，或到期时间发生回退。
        """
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
        """把一次失败的启动落为 failed，并按事实清理容器与写入者代次。

        Args:
            command: 对应的启动命令。
            runtime_absent: True 表示容器确实已不存在，可清空 container_id。
            writer_released: True 表示写入者已释放，可清空 writer_epoch。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录。

        Raises:
            StaleAgentCommand: 本地最高围栏代次已与命令不符。
        """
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
        """启动流程共用的状态推进：校验命令仍有效后写入新状态与操作结论。

        Args:
            command: 对应的启动命令。
            state: 要写入的运行时状态。
            container_id: 要记录的容器 ID，None 表示清空。
            writer_epoch: 要记录的写入者代次，None 表示清空。
            operation_status: 要写入的操作状态。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录。

        Raises:
            StaleAgentCommand: 代次、租约或规格摘要已与命令不符。
            AgentStateConflict: 进入 running 时租约已过期。
        """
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
        """校验停止命令与当前运行时是否匹配。

        Args:
            command: 停止命令。
            record: 当前的运行时事实。

        Raises:
            StaleAgentCommand: 命令代次落后于本地最高代次。
            AgentStateConflict: 代次、租约或放置版本与当前运行时不一致。
        """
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
        """受理一次停止命令：命中幂等键则复用结论，否则写入 stopping 状态。

        已成功的停止按复用返回，并保留当时的强制停止风险标记；尚未完成的重复请求
        则把操作复位为 pending 并重新置为 stopping。

        Args:
            command: 停止命令。
            now: 当前毫秒时间戳。

        Returns:
            操作裁决结果，含是否复用与先前的围栏代次。

        Raises:
            AgentStateConflict: 命令与当前运行时不匹配。
            AgentIdempotencyConflict: 幂等键被用于不同输入。
        """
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
        """把一次成功的停止落为 stopped，并记录是否带未保存数据风险。

        Args:
            command: 对应的停止命令。
            forced_with_unsaved_risk: 是否为带未保存数据风险的强制停止。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录。

        Raises:
            TypeError: forced_with_unsaved_risk 不是 bool。
        """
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
        """把一次失败的停止落为 failed，并按事实清理容器与写入者代次。

        Args:
            command: 对应的停止命令。
            now: 当前毫秒时间戳。
            runtime_absent: True 表示容器确实已不存在。
            writer_released: True 表示写入者已释放。

        Returns:
            更新后的运行时记录。
        """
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
        """停止流程共用的收尾：校验命令仍有效后写入终态与操作结论。

        Args:
            command: 对应的停止命令。
            succeeded: 本次停止是否成功。
            runtime_absent: 容器是否确实已不存在。
            writer_released: 写入者是否已释放。
            forced_with_unsaved_risk: 是否为带未保存数据风险的强制停止。
            now: 当前毫秒时间戳。

        Returns:
            更新后的运行时记录。

        Raises:
            StaleAgentCommand: 代次或租约已与命令不符。
        """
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
        """在既有事务内读取必需记录，缺失即视为状态冲突。

        Args:
            connection: 当前事务连接。
            workspace_id: 工作区 ID。

        Returns:
            对应的运行时记录。

        Raises:
            AgentStateConflict: 该工作区尚无运行时状态。
        """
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
        """确认命中的幂等记录描述的确实是同一次启动请求。

        Args:
            command: 本次启动命令。
            row: agent_operations 中按幂等键命中的行。

        Raises:
            AgentIdempotencyConflict: 幂等键被用于不同类型的操作或不同的输入。
        """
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
        """确认命中的幂等记录描述的确实是同一次停止请求。

        Args:
            command: 本次停止命令。
            row: agent_operations 中按幂等键命中的行。

        Raises:
            AgentIdempotencyConflict: 幂等键被用于不同类型的操作或不同的输入。
        """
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
