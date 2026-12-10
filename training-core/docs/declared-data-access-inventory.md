# Training Scheduler 声明式数据迁移矩阵

本文件记录 `training-scheduler` 从动态 Django 模型和 ORM 迁移到 SDK V3
声明式仓储的执行顺序。插件在所有行完成前保持 API V1；禁止只修改
`plugin.yaml` 来声称已迁移。

## 原子切换条件

- 删除 `backend/models.py`、`backend/services/_models.py` 与 hooks 中的 `@model` 声明。
- 每张表在 V2 清单声明完整字段、`plugin` scope、最小过滤/排序、技术 `version` 与
  `idempotency_key`；保留当前物理表名和业务唯一约束。
- 所有调度、事件、HTTP 和 Plugin API 调用方仅通过 `SchedulerDataRepository` 及
  `ctx.data.transaction()` 访问本插件数据。
- GPU 分配、queue/gang 状态变化必须使用 `expected_version`；Gitea、Runner、通知、
  Redis、实时事件和 Worker 投递全部在数据事务提交后发生。
- `rendezvous.py` 的三类物理 cache key 迁到声明的逻辑 namespace，并保留 TTL、
  冲突与丢失恢复语义。

技术字段前置条件已由 `backend/plugin_migrations/0003_auto_20260714_161301.py` 完成：它依赖
当前 `0002`，只为 7 张表补齐缺失的 `idempotency_key` 与 `version` 字段（`GpuAllocation`
已有 `version`，因此总计 13 个 add-field 操作）。该迁移不切换 API 版本，也不改变物理表名或
既有业务唯一约束。

本切片新增 `backend/plugin_migrations/0004_auto_20260716_003328.py`，依赖 `0003`，只创建
持久化的 `JobAllocationGuard`（`job_id` unique、`version` CAS、非空唯一
`idempotency_key`）。V3 的 QueueEntry 创建入口、GPU 预留入口，以及 requeue、completion、
queue orphan recovery、failure recovery、cancel、release、allocation leak recovery、activate 和
gang abort 都严格按 `JobAllocationGuard -> QueueEntry -> GPU` 的锁顺序；
guard 缺失时使用唯一键幂等创建并随后 CAS，避免两个事务先后观察到“guard/queue 均不存在”后
各自继续。该保证只覆盖 V3 `SchedulerDataRepository`。当前 live V1 仍有三个直接 ORM
Queue/GPU create 入口：
`services/submission_bridge.py:118`、`services/allocator.py:246` 和
`services/allocator.py:378`；`scheduler_tick`、`allocation_reconciler`、
`queue_orphan_reconciler`、`plugin_apis` 等其余 live V1 QueueEntry/GpuAllocation mutation 同样不受
V3 JobAllocationGuard。所有这些路径都是 API V2 原子切换阻断项，不能把三个 create 入口误写成
仅有的 live V1 mutation，也不能把 V3 guard 证据描述为 live V1 已受保护。

`JobAllocationGuardRecord` 对 host raw DTO 做完整冻结校验：字段集合只能包含 job/version/key/timestamps，
字段 version 必须与 `RecordDTO.version` 相等，key 必须精确为
`job-allocation-guard:{job_id}`，created/updated 时间必须带时区且顺序合理，`created` 必须是 exact bool。
missing/extra、bool/float/string version、naive/逆序时间和伪造 key 都在任何 Queue/GPU 访问前拒绝。

宿主 `PluginDataRepository` 的 V3 外键写入边界也已固定：只接受清单中唯一声明的
forward-to-one 关系，使用目标模型的可见 queryset 做 scope/存在性校验，并把关系 ID 写入
Django `field.attname`。ORM 模型实例、reverse/many-to-many、未声明关系和直接 `attname`
绕过均拒绝。可空字段按数据 API 的 `null` 语义处理，但可空外键仍必须先通过关系授权。
幂等 `create/upsert` 的可能冲突 INSERT 使用内层 savepoint。`create` 冲突后读取并严格比较同 key
记录；`upsert` 的预读和 INSERT loser 都通过 `select_for_update()` 锁住同幂等行，再应用本请求的
已验证 writable 非 scope payload，保持既有 upsert 更新语义。不同 key 撞业务唯一约束仍返回冲突。

## 表与调用方

| 模型 | 当前关键调用方 | 固定 V3 访问形状 | 状态 |
| --- | --- | --- | --- |
| `GpuDevice` | `inventory.py`、`allocator.py`、`plugin_apis.py` | `(node_uuid, accelerator_id)` upsert、节点/状态 list、CAS 状态更新 | inventory updated/offline 两种 live payload 的 V3-only parser、严格事务仓储、完整分页 list、单卡状态切换、固定活跃分配批次，以及批量集群/资源池容量投影已完成；live event hook、worker 和其余调用方待原子切换 |
| `GpuAllocation` | `allocator.py`、`completion_handler.py`、`allocation_reconciler.py`、`gpu_alerts.py` | 按 GPU/状态与 job list、创建、CAS release/activate；旧 active 分配连同设备关系读取；禁止重复 active slice | 单卡/批量 reserve（批量冲突全回滚）/activate/release/job list、跨 `QueueEntry` 的终态泄漏原子恢复、V3-only distinct-job 分配泄漏扫描，以及 GPU 低利用率告警读取/意图切片已完成；live 调用方待切换 |
| `JobAllocationGuard` | `repositories.py` 的 QueueEntry/allocation 事务写入口 | `job_id` 幂等 create-or-return，随后同值 CAS 获取真实 host 行锁；CAS 竞争最多严格重读 3 次 | V3 create/reserve/completion/cancel/recovery/gang 等写入口及真实 PostgreSQL 竞争测试已完成；`0004` 生产迁移与 V1 调用方切换仍是阻断项 |
| `QueueEntry` | `submission_bridge.py`、`scheduler_tick.py`、`priority_aging.py`、`queue_alerts.py` | `job_id` 幂等 create、提交事件 upsert、按状态/优先级/提交时间 list、逾期等待与老化候选谓词、CAS claim/requeue/cancel/done/aging | create/list/提交事件 upsert/priority/claim/requeue（含活跃分配保护）/dispatched/done/无 runner 终止/失败恢复、原子取消、gang 原子准备，以及 V3-only 队列等待告警和优先级老化切片已完成；live 调用方待切换 |
| `GangSet` | `scheduler_tick.py`、`completion_handler.py`、`cancellation_handler.py` | root job get/create、member 状态 CAS、queue-entry 关系查询 | create/dispatched/ready/completed/abort、queue+gang 原子准备，以及反向成员+GPU 分配原子取消切片已完成；调用方和清单待切换 |
| `GpuResourcePool` | `plugin_apis.py` | slug get/list/create/update/delete；成员替换必须在同一事务内完成 | 完整 CRUD、启用筛选、事务成员替换和冻结关系容量投影已完成；调用方和清单待切换 |
| `GpuResourcePoolNode` | `plugin_apis.py` | pool relation list/delete/create；`pool,node_uuid` 自然唯一 | 按 pool list/delete/create 切片已完成；冻结关系、调用方和清单待切换 |
| `GpuResourcePoolDevice` | `plugin_apis.py` | pool relation list/delete/create；`pool,node_uuid,accelerator_id` 自然唯一 | 按 pool list/delete/create 切片已完成；冻结关系、调用方和清单待切换 |

## 关系和缓存

- 所有可写 Django 外键都有显式 forward-to-one 关系：`GpuDevice.mig_parent`、
  `GpuAllocation.device`、`GpuResourcePoolNode.pool_record`、
  `GpuResourcePoolDevice.pool_record` 与 `QueueEntry.gang`。关系声明既供冻结读取，也作为
  宿主外键 ID 写入的授权边界。
- `GpuDevice.allocations`：冻结 reverse relation，调度和容量页面只按已声明状态过滤。
- `GangSet.queue_entries`：冻结 reverse relation，gang 的完成/取消只能影响同一 gang。
- `GpuResourcePool.node_members` 与 `device_members`：冻结 reverse relation，资源池
  替换不得读取或删除其他 pool 的成员。
- `gang_secret`、`port_claim`、`member_ready` 已有 V3 `RendezvousNamespaceStore` 准备实现；三者
  都是可丢失临时协调数据，恢复路径分别为 gang abort/re-form、端口重选和成员重新上报。端口分配通过
  固定窗口内的声明 `add` 原子扫描，不保留进程内占用集合。V1
  `rendezvous.py` 仍在运行，必须随 API V2 清单和所有调用方原子替换。

## 已验证切片

- live V1 时间边界已从 Django 收敛到公共 SDK：`completion_handler.py`、
  `priority_aging.py`、`queue_alerts.py`、`plugin_apis.py`、`gpu_alerts.py`、
  `submission_bridge.py`、`scheduler_tick.py` 与 `allocator.py` 统一使用
  `src.plugin_sdk.time.system_now()`；`allocation_reconciler.py` 中没有实际时钟读取，
  只删除了未使用的 `django.utils` import。替换保留原调用次数和复用语义：allocator 整批释放
  共用一次时间，Plugin API 继续逐 allocation 取时，priority aging 和 stale recovery 继续分别在
  cutoff 与逐条写入点取时。该边界清理不切换 API/ORM/事务实现；严格 manifest 校验的宿主 import
  残余只剩 `backend/models.py` 的两条 `django.db` 声明，必须和其余 live 调用方在最终原子切换时
  一并移除。公共时钟实现当前位于 `src/plugin_sdk/time.py`，交付本切片时该未跟踪文件是
  必须纳入的原子依赖，不能只交付 scheduler 侧 import。
- `tests/test_v3_device_repository.py` 使用 SDK `FakeHost` 验证 GPU 目录自然键 CAS、
  节点范围的 offline 变更、队列幂等创建与 CAS claim、GPU/MIG 分配互斥和全页释放、
  gang CAS 计数/幂等 abort，以及资源池完整 CRUD、同池事务替换、成员读取和隔离删除；
  不依赖 Django/ORM。
- `inventory_v3.py` 现提供 declaration-only 的 `node.accelerator_inventory.updated` 与
  `node.offline` 入口。它只接受对应 `PluginEvent` 或其 data mapping：accelerator 顶层必须精确为
  `node_uuid/accelerators`，每卡精确为 `gpu_uuid/name/memory_total_mib/mig_mode/slices`，每个 slice
  精确为 `slice_uuid/profile/memory_size_mib`；offline 只接受 `uuid` 与可选 `name`。未知/缺失字段、
  bool/float/string memory、非法 MIG 枚举、不安全或非 UTF-8 身份、控制字符、重复/cross-parent identity
  都在任何 data call 前拒绝。转换保留 live V1 的 `NVIDIA`、model、MiB 到 byte、父卡 MIG flag、slice
  parent/profile 和 capability 空值；新建时可持久化宿主上报的零容量，已有正容量收到零时继续按 V1
  保留已知容量。事件结果是冻结 DTO，并重新绑定仓储返回设备的 node/accelerator 顺序及计数预算。
- `GpuInventoryItem` 已冻结且不再把 bool/float/string integer、可变值或不安全文本 coercion 成合法 DTO。
  `sync_gpu_inventory()` 在一个 SDK 数据事务内先读取并严格验证节点全部现有行：每个 exact PageDTO 的
  page/page_size/total/精确行数必须一致，行必须属于请求节点，自然键和技术 ID 唯一并按
  `accelerator_id,id` 稳定排列；全部页通过后才允许 create/update/offline。每次写回都绑定请求自然键、
  全部业务值、created flag、技术 version、idempotency key 和未修改字段；后续任一畸形回包会回滚此前
  provisional 写入。GPU 幂等键由带长度边界的完整自然键做 SHA-256，`save_gpu_device()` 与 inventory
  sync 共用固定 `gpu-device:v3:<digest>`，不会以截断方式制造碰撞。
- 真实宿主 `PluginDataRepository` 会把 ORM datetime 通过 RecordDTO/PageDTO 输出为 ISO 文本；inventory
  decoder 只接受 exact datetime 或 exact ISO string，且必须带时区。create 回包必须同时包含
  `created_at/updated_at` 且 `updated_at >= created_at`；update 必须保持 `created_at` 不变、`updated_at`
  不倒退。当前真实宿主 update 只保存显式 `update_fields` 和 version，不会触发 `auto_now`，所以合法的
  相等 `updated_at` 被明确允许。缺失、naive、malformed、反序或改写 created 的回包都会回滚整个数据事务。
- inventory 同步保留 live V1 的 drain 语义：快照中仍存在的 drain parent/slice 只更新硬件事实而继续
  drain；快照中缺失的 drain parent/slice 也不转 offline、不增加 offlined 计数。只有缺失且当前 online
  的设备会转 offline。
- inventory 事件仍分别保留宿主的 128 accelerator、每卡 128 slice 上限，但 V3 数据事务另设
  `root + slice <= 5000` 的显式 cutover budget；超过时在 data call 前整体拒绝，不静默截断。节点 offline
  只做一次 `page=1,page_size=500` 的有界在线设备查询，`total > 500` 时在任何 update 前拒绝，不用重复
  first-page/offset loop 冒充完整快照。恢复 5001+ 单节点 inventory 或 501+ 同时在线设备的切换能力需要
  host cursor/snapshot 或新的单次有界查询契约。
- `node.accelerator_inventory.publish` 是宿主 worker task：它只把 Node 上报转换为
  `node.accelerator_inventory.updated` 事件；它不是 scheduler inventory writer。现有 scheduler
  `training_scheduler.refresh_inventory` 是另一条每 60 秒运行的写库任务，仍读取 telemetry，并在缺样本时
  运行 nvidia-smi fallback；fallback 继续用 `gpu-{index}` 而不是 Node 上报 UUID 作为 identity。最终接通
  V3 event hook 时必须在同一个发布变更中迁移或停用该周期 writer，并验证旧/新 identity 收敛；不能先接
  event 再保留旧 writer，否则两条路径会并发写同一 GpuDevice inventory，产生双写、身份分裂和错误下线。
- `scheduler_tick_v3.py` 新增 declaration-only 单条非 gang dispatch 准备/重放路径。候选仓储只查询
  `waiting/allocating`，按 `priority desc,submitted_at,id` 取单页最多 150 条；PageDTO/RecordDTO 必须为 exact
  类型，metadata、字段集合、field/version、idempotency key、非 gang 身份、aware 时间、唯一 entry/job 和
  返回顺序全部绑定，`total > limit` 会在处理前拒绝。authoritative job 是冻结 DTO，只携带构造
  `SingleNodeGpuAllocationRequest` 所需的 queued/single-node/runner/GPU/node/MIG 字段，不把 training-core
  Mapping 带入 service。job/runner resolver 均在任何本地数据事务前执行；只有显式
  `RetryableDispatchResolutionError` 会转换为 retryable outcome，其他异常、missing、DTO/identity/kind 错误
  都向上失败且不做 allocation 写入。
- waiting 准备复用 `claim_and_reserve_single_node_gpu_allocation()`，事务内继续按
  `JobAllocationGuard -> QueueEntry -> GPU` 复核并写入；Host queue/device/allocation raw 回包在事务退出前校验。
  forged queue 或第二个 allocation create 会回滚整批，并抛出 `SchedulerDataContractViolation`，不会被宽泛
  `ValueError -> GpuCapacityUnavailable` 误分类为 no-capacity。没有容量时 QueueEntry 保持 waiting。allocating
  重放复核同一 entry/job、设备和全部 active allocation，不新增 allocation、不增加 attempts；同值 CAS 只推进
  技术 version，返回相同逻辑 dispatch intent。waiting 找不到 runner 时在 job guard 后严格提交 done/
  `no_runner:<kind>` outcome，并返回绑定 committed entry version 与 runner kind 的冻结
  `BlockedNoRunnerIntent`；allocating 找不到 runner 时不释放或结束，保留 reservation 并返回 retryable。
- dispatch intent 仅包含 entry/job/version、runner selection、node 和冻结 allocation 身份；本地提交后才返回。
  外部适配器成功派发后可调用严格 ACK：只有 intent 指向且版本匹配的 allocating entry 可变为 dispatched，
  raw response 必须只改变 state/state_changed_at 并精确 `version+1`；同一 intent 对已 dispatched entry 的重放
  幂等。当前切片不构造实际 runner job/allocation 执行 DTO、不调用 training-core/runner/event/cache，也不接
  live tick。gang、live 公平份额/aging 规划接入、durable external delivery、allocating no-runner 的超时清理
  和 live adapter 仍是 API-v2 切换阻断项。
- `fair_share_v3.py` 的 declaration-only 计算现严格绑定一次 `active_allocation_counts_by_job` 命名查询：Host
  必须返回 exact `PageDTO(records tuple,total 0..500,page=1,page_size=500)`，每行必须是无关系、无 version、
  `created=False` 的 exact `RecordDTO`/`RecordKey`，且只包含唯一安全 `job_id` 与 `1..5000` 的 exact int count。
  整页验证完成前不会调用跨插件 resolver。任务按 ID 排序且各解析一次；resolver 位于数据事务外，只有
  `RetryableFairShareResolutionError` 与 `None` 归入 unresolved，其他异常、错误类型、错配或冻结后篡改 DTO
  均向上失败。config、identity 和 result 都在服务边界复制重建并验证 exact tuple/item、有限 weight、罚分、
  唯一排序 owner/unresolved key；未解析分配不伪造 owner，也不计入返回的 active total。本切片不切换仍调用
  `fair_share.py` 的 API v1 live tick；后续 declaration-only ordering/planning 已消费该结果，但 live 配置解析、
  tick/worker 接入与 runner dispatch 仍是后续 cutover 阻断项。
- `scheduler_ordering_v3.py` 增加 declaration-only 的候选批次边界。仓储保留既有 mixed
  `waiting/allocating` 读取供已有 V3 调用方使用，并新增两个互不混合的 exact 单页读取：先按
  `state=allocating` 读取最多 150 个 crash replay，再在剩余派发容量存在时按 `state=waiting` 读取最多 150 个
  waiting 候选；两者都绑定 `PageDTO`/tuple/metadata、exact record/frozen mapping、非 gang 唯一 entry/job，
  并要求 `priority desc,submitted_at,id` 稳定排序。Host `total` 是筛选后的全量行数，可以大于首页 page size；
  新读取要求 exact nonnegative `total` 且首页长度精确等于 `min(total, limit)`，因此 backlog 151+/limit 150
  会返回稳定的前 150 条而不是误判分页伪造。ordering service 会再次重建候选，并要求
  `submitted_at` 及非空 `state_changed_at` 是 exact aware datetime，拒绝 ISO 字符串 coercion、naive 值和
  datetime 子类。replay 始终位于派发 tuple 前部且不应用公平份额罚分；若其
  填满本批，waiting 数据读取和外部身份解析都会跳过，从声明式决策层消除 mixed priority 页导致的 replay
  starvation。非零 owner 罚分时，waiting job 按 ID 排序、各解析至多一次且位于数据事务外，应用
  `max(user_penalty, project_penalty)` 后按 `effective_priority desc,submitted_at,id` 排名；只有显式可重试
  身份异常和 `None` 会产生排序唯一的 unresolved job ID，其他异常、子类、篡改、错配 DTO 均 fail closed。
  全零罚分保持原始 waiting 顺序且不调用 resolver。返回批次、候选排名 metadata 与身份 DTO 都是严格冻结
  契约。本切片不调用 priority aging、不 prepare 或 acknowledge dispatch、不调用 runner，也不切换 live
  API-v1 tick；这些仍是 release blocker。
- `scheduler_planning_v3.py` 只接通 declaration-only 的本地规划阶段，不接 live tick。严格配置先重建
  optional aging/fair-share DTO、exact aware `now` 与两个 `1..150` 上限；启用 aging 时先执行并重建结果，
  随后只读 allocating replay。replay 填满派发上限时立即返回，不读 waiting、不查询公平份额，也不调用
  两类外部身份 resolver；未填满时只读一次有界 waiting 页，空页同样提前返回。禁用 fair-share 使用规范
  零结果且不调用 resolver；启用时只有在存在严格 waiting 候选后才执行一次公平份额聚合，再委托
  `scheduler_ordering_v3.rank_scheduler_candidates()` 的纯排序边界。该边界接收已读取的 exact tuple，统一
  重建 replay/waiting/fair-share DTO、检查跨批 entry/job 身份互斥，并保留 replay 无罚分、waiting 有效
  优先级排序、可重试 unresolved 与全零罚分跳过 owner resolver 的既有契约。每个阶段结果都在进入下一
  阶段前重建；畸形、子类、篡改、身份错配和普通异常直接传播，不转换为空的成功规划。resolver 全部位于
  插件数据事务外。规划模块本身仍不执行候选准备；其 dispatch prefix 现由下述独立本地边界消费。
- `scheduler_preparation_v3.py` 只接通 declaration-only 的 planning-to-prepare 消费与逐候选本地恢复。
  入口先重建 exact `SchedulerPlanningResult`，随后只按 `ordering.dispatch_candidates` 的顺序逐项、恰好一次
  调用 `prepare_single_entry_dispatch()`；prepared、replayed、no-capacity、blocked-no-runner 与显式 retryable
  都保留为正常 outcome，不产生第二次失败写入；其中 allocating 候选的 exact no-capacity 同样是 tick V3
  允许的正常结果。返回的 exact frozen batch 深重建 intent/allocation/blocked
  intent，并把 outcome 或 failure 一一绑定到唯一规划候选；可变容器、子类、重复/缺失/额外身份、非法
  state/status、非精确计数及嵌套篡改全部 fail closed，同时保留成功与失败交错后的原始规划顺序。批次还
  携带重建的 exact frozen `SchedulerPreparationCounts`，逐项约束 0..150，并要求所有 status/failed 分类之和
  精确等于 scanned、规划候选数和 item 数。
  单候选普通 `Exception` 使用固定非敏感码 `dispatch_prepare_failed` 调用一次
  `record_queue_entry_failure()`；严格失败结果只接受 waiting/pre-claim 零释放、waiting/provisional-commit
  非零释放，或 allocating replay 在 0..500 个活跃分配释放后的安全 requeue 这几条有界 attempts/version
  路径，且必须保持 entry/job/priority/
  submitted identity、最终 waiting、无 gang 与 exact release count。失败结果缺失、畸形或写入异常会立即
  向上传播并停止后续候选；`BaseException` 不被捕获。resolver 仍在插件数据事务外，本模块不导入 Host、
  ORM、事务、cache、worker、event、network、runner API 或 live tick，也不发布任何外部副作用。
  本边界只关闭 planning-to-prepare consumption 与 per-candidate local recovery；stale-dispatched recovery、
  gang planning、runner execution DTO 构造、durable delivery、training-core 状态同步、事件发布、ACK 编排、
  backfill、live config、hooks/workers 及 atomic API-v2 cutover 仍全部是发布阻断项。
- `scheduler_runner_envelope_v3.py` 只关闭单条非 gang intent 到 Runner 执行信封的纯本地构造边界。
  入口重建 exact `SingleEntryDispatchIntent` 与每个 allocation，要求 exact `JobSpecForRunner`、最终用户 ID
  和按 intent 顺序一一匹配的 `RunnerGpuIndexBinding`；binding 同时绑定 allocation/device/MIG/node/index，
  数量、身份、顺序、node 或 GPU index 重复全部 fail closed。当前 Docker/Venv Runner 未声明 MIG 能力，
  因此任何非空 MIG identity 会明确拒绝，不会被静默折算为物理卡 index。
  env preset、repro bundle、dataset refs、code snapshot 等嵌套 JSON 会转为私有的有界、排序、冻结表示；
  只接受 exact JSON 类型与有限数值，float zero 统一为 `0.0`，拒绝子类、非字符串 key、过深/过大容器、
  过长字符串和任意对象。env preset kind 必须与 runner kind 一致，token/password/secret/credential 及
  private/API/access key 类敏感环境变量不得携带明文，必须改走 secret binding。
  信封每次输出前重新验证 tuple shape、intent/binding/job 事实并生成全新 JSON dict，调用方修改源 mapping
  或先前输出不会污染后续重放。64 位小写 SHA-256 `dispatch_id` 对 entry/job/version/runner/node/allocation/
  GPU index、完整 canonical job payload 及最终 actor context 做长度分帧绑定；同一执行请求重放稳定，任一
  绑定事实、job 载荷或 actor 变化都会换 ID，mapping 插入顺序不影响摘要。actor 只携带最终用户 `user_id`、
  固定 `is_superuser=false` 和 scheduler service caller，不再复制 live V1 的管理员身份放大。
  本模块不调用 training-core、Runner、事件、worker、cache 或数据仓储，也不 ACK；durable delivery、
  training-core 状态同步、runner 去重、发布/ACK/补偿、stale recovery、gang、backfill 和 live cutover 仍是
  后续阻断项。
- Gang 调度准备回归还验证了跨 `QueueEntry` / `GangSet` 的单个 SDK 数据事务：重放不会重复
  增加 attempts，外部 rendezvous cache 和 runner 派发不在该事务内执行。
- 队列取消的 V3-only 用例验证了跨 `QueueEntry` / `GpuAllocation` 的单个 SDK 数据事务。只有
  `__scheduler_cancel_intent_v1__:` 保留域的两个固定 marker 会重放 settlement/runner 意图；普通 completion、
  failure 与直接 done 的 caller-controlled error 在数据访问前拒绝整个保留前缀，历史普通文本
  `cancelled_by_admin` 不再误触发结算。dispatched 且仍有活跃分配时保留分配并在每次重试返回 runner
  取消意图；其他
  未结束状态释放自己的 active/reserved 分配、完成队列并返回预算结算意图。专用冻结结果绑定请求 job、事务内当前状态、
  committed entry、释放数与 runner/settle/already 标志；service 会复制重建仓储结果，因而非 DTO、错误
  identity 或冻结后被篡改的标志均 fail closed。事务内 current 与三类 update 回包在任何宽松
  `QueueEntryRecord.from_dto()` 前严格验证 exact ID/job/state/int、aware 时间、UTF-8 error、未修改字段和
  `version+1`；宿主先写后伪造任一 queue 回包会让同事务的两条 allocation 更新一起回滚。
  这是相对 live V1 的有意状态机变化：V1 只有 waiting/no-allocation 是本地完成特判，其他组合都会发布
  runner cancel；V3 会直接完成 allocating/ready 以及 dispatched/no-active。最终切换必须按每个状态与分配
  组合验收，不得笼统声称行为等价。
  marker 不是 scheduler 本地 outbox，提交后的 callback 失败由下次同 API 重试恢复，可靠性依赖
  training-core 幂等：`training.job.cancel` 对终态直接返回并对未发布 cancel-requested outbox 去重；
  `training.budget.settle` 对已写入 `actual_gpu_hours` 的任务返回既有结算结果。facade 虽传稳定
  `queue-cancel:{job_id}` token，当前 settle API 不持久使用该 token，不能宣称 scheduler 具备独立 durable
  delivery。
- 队列 requeue 会在同一数据事务内拒绝仍有活跃 GPU 分配的 dispatched 条目，防止运行中的任务
  被重新放回 waiting 队列；拒绝时队列和分配均不改变。
- 同优先级队列按仓储写入的 UTC `submitted_at` 及声明排序稳定排列；`job_id` 幂等重放先返回旧条目，
  不会覆盖其原始提交时间。
- `gpu_alerts_v3.py` 是只读的 V3-only 准备实现：仓储用一次 `state=active`、
  `reserved_at<=cutoff` 声明查询，并通过 `include=(RelationPath("device"),)` 批量展开前向设备关系，
  不产生逐设备 N+1 查询。真实 host 会把 ORM datetime 序列化为 ISO 文本，因此候选投影使用公开
  SDK 时间解析器恢复带时区值。host 的普通查询与 include 关系多字段排序也必须各通过一次
  `order_by(*fields)` 应用，否则 Django 后一次 `order_by()` 会覆盖先前字段；相应 host 回归已经锁定。
  telemetry resolver 先运行，样本不足或 DTO/设备身份不匹配时不会调用 training-core job resolver；
  两类 resolver 均在数据查询后、数据事务外调用，异常和非冻结 DTO 只跳过当前条目。利用率分类使用
  未舍入原始平均值，payload 才保留四位小数，所以阈值附近不会把低利用率误判为恢复；长运行任务
  不受两天上限截断。身份、展示文本、有限百分比、样本计数和 UTF-8 JSON payload 均有硬边界，
  未配对 surrogate 会在 DTO 边界拒绝而不是中断整批扫描。用例只返回冻结事件意图，不直接访问
  host/plugin API、telemetry host、ORM、Django transaction 或事件发布能力。当前 `api_version` 仍为 1，
  live worker 仍使用 `gpu_alerts.py`。V1 handler 可接受 501..2000 条扫描，而 V3 有意限制为单次最多
  500 行；恢复更高上限必须等待 host cursor/snapshot 或单次有界命名查询，不能用多个独立 offset
  页面冒充并发一致快照。
- `queue_alerts_v3.py` 是只读的 V3-only 准备实现：仓储通过声明的 `state in`、
  `submitted_at lte` 和 `state_changed_at is_null/lte` 谓词，在单次最多 500 行的查询内按
  priority desc、submitted_at asc、id asc 扫描逾期投影；跨插件任务身份 resolver 在数据查询后、
  数据事务外逐条调用，异常、缺失、非 DTO 和 job id 不匹配只计入 skipped。用例仅返回冻结事件意图，
  不直接访问 host/plugin API 或发布事件。历史 `last_error` 先使用 SDK 安全工具脱敏，再把所有 ASCII
  控制字符替换为空格，最后截断为 1000 字符；单 intent 的 UTF-8 JSON payload 预算为 8192 字节。
  这比现有 V1 事件增加了必要的泄密与洪泛收敛。当前 `api_version` 仍为 1，live worker 仍使用
  `queue_alerts.py`，必须等其余调用方完成后原子切换，不能把本切片描述为已上线。V1 手工配置的
  501..2000 条扫描暂不能等价切换：当前 SDK 没有 cursor/snapshot，跨多个独立 offset 查询在并发
  插入或删除时会漏读/重复；恢复更高上限必须等待 host cursor/snapshot 或单次有界命名查询，禁止在
  应用层伪造不完整 keyset。共享 `_list_records` 的固定页宽测试只证明静态数据分页偏移正确，
  不代表并发快照安全。
- `priority_aging_v3.py` 通过单次 `state=waiting`、`submitted_at<cutoff` 声明查询先筛除新鲜行，
  再按 `submitted_at,id` 取最多 500 条，避免高优先级新鲜条目在应用层过滤前挤掉真正过期候选。
  专用冻结 candidate/current DTO 接受带时区 datetime 或真实 host 的带 offset ISO datetime，严格拒绝
  naive 时间、宽松数值转换、bool version/priority、不安全 ID、非法 UTF-8 和未知 state。单页畸形行不会
  终止整批，也不会静默消失：仓储通过冻结 batch 返回 `malformed_count`，service 将其计入 `skipped`。
  每个候选都由 `age_waiting_queue_entry` 在独立 SDK 数据事务内重新读取：并发变为 ready/dispatched/done
  的行只计 `skipped` 且不写入；任何写入前还必须同时匹配候选 entry ID 与 expected job ID，防止
  job 身份竞争或畸形 host key 被误写。仍 waiting 的行以事务内当前 priority 计算绝对上限，并带当前
  `expected_version` CAS 更新；更新响应必须使 version 精确增加 1 且不得改写 `submitted_at`，否则回滚。
  单条缺失、身份竞争、并发冲突或畸形响应只跳过该候选，后续候选继续处理；新鲜行
  不进入候选，因此不计入 `skipped`。V3 明确使用 `min(current + boost, max_priority)`：live V1 当前仅在
  写入前检查 `current >= max_boost`，所以 `current=9, boost=2, cap=10` 会错误写成 11；V3 写 10 是遵守
  文档绝对上限不变量的有意修复，不应声称该写入 bug 与 V1 完全等价。当前 `api_version` 仍为 1，live scheduler tick 仍调用
  `priority_aging.py`。V1 的 `limit` 可高于 500；在 host 提供 cursor/snapshot 或单次有界命名查询前，
  V3 不得用多个独立 offset 页面伪造并发一致扫描，因而 501 以上仍是原子切换阻断项。
- `upsert_submitted_queue_entry` 对应 `training.job.submitted`：首次投递在本地事务创建 waiting 投影；
  重放只通过返回的技术版本更新 priority 或缺失的 waiting 状态时间，不会创建第二个条目或改写
  `submitted_at`。
- 无匹配 runner 的 tick 仅能把仍为 waiting 的条目转为 done，写入受限 runner 枚举的
  `no_runner:<kind>` 错误并增加一次尝试；训练核心 `blocked_no_runner` 状态同步必须由调用方在数据
  事务成功后执行。
- 分配/派发失败恢复会在同一数据事务内 CAS 回收该任务的 active/reserved GPU 分配，再把 QueueEntry
  回到 waiting；训练核心状态同步、通知和审计必须在返回后执行，不能把插件数据释放延后为外部副作用。
- 正常任务终态的 V3-only 用例只接受 canonical `completed/failed/cancelled/preempted` 和 exact、安全的
  128 字符以内 job identity；`last_error` 保留 1000 字符上限，并新增 ASCII control、非法 UTF-8 和
  3000-byte 上限。`complete_terminal_queue_entry` 在同一 SDK 数据事务完成 QueueEntry 并回收残留分配；
  只有首次完成返回预算结算意图，done 重放不会重复结算但仍会修复异常遗留分配。冻结 repository/service
  结果会重建并绑定请求 job，首次完成还绑定请求 error；队列 current/update 原始 DTO 必须保持 ID、job、
  priority、submitted time、attempts、gang、精确 done/error/state-change time 与 `version+1`，任一畸形响应
  都会连同已 provisional 释放的全部 allocation 回滚。current 与 committed result 的 `created` 还必须是
  exact `False`，避免把 create 回包冒充已有行更新。service 不调用 training-core、runner、事件或宿主。
  live V1 在 QueueEntry 终态写入中始终把 `last_error` 清空；V3 当前持久化 caller 提供的安全 error。最终
  adapter 必须选择保持 V1 清空，或先脱敏再有意持久化，并为该数据语义变化补充迁移/展示/日志安全测试。
- `reserve_gpu_allocations` 用固定 `gpu_device in (...)`、活跃状态查询在一次数据事务中校验整组请求；
  whole-device 与任意 MIG slice 互斥，任一冲突会回滚整组预留，同一请求的精确重放返回原分配。
- `recover_terminal_job_allocation_leak` 在一个 SDK 数据事务内只释放目标终态任务的 active/reserved
  分配，并将其尚未结束的队列投影标为 `allocation_leak_recovered`；外部恢复事件和审计只能在返回后
  发布。每条 GpuAllocation 更新响应都必须严格保留 allocation/job/device/slice identity，进入 released、
  version 精确加一，并返回与整批 UpdateRecord 相同的 aware released_at；`GpuAllocationRecord` 不再把
  ID、状态、slice 或 version 做宽松 str/int 转换。QueueEntry 更新响应必须保持原 entry/job identity、
  done state、version 精确加一和原始 submitted_at，同时精确返回 `allocation_leak_recovered` 与本次请求的
  aware state_changed_at。QueueEntry 的 raw 回包在任何 `QueueEntryRecord.from_dto()`、`str()`/`int()`
  coercion 或会为 naive 时间补时区的通用 parser 之前验证：RecordDTO 类型、字符串/版本精确类型、主键、
  job/state/error、严格 aware submitted/state-changed 时间必须全部匹配本次请求。严格 recovery result 也在
  事务退出前构造；任一 allocation 或 queue 的畸形
  host 响应会让整批 provisional allocation 释放与 queue 更新一起回滚。重放不再释放、结束或影响其他任务。
- `reconciliation_v3.py` 只从 `GpuAllocation` 的既有
  `active_allocation_counts_by_job` 分组命名查询取得 `reserved/active` 分配的 distinct job 候选；不会再
  扫描没有活跃分配的 waiting/allocating/ready/dispatched 队列，也不会把 released 历史行误当候选。
  仓储严格校验聚合 job ID 与计数，再按 job ID 稳定排序并在 distinct 之后应用 exact-int `1..500`
  limit；同一 job 的多条分配只会调用一次 training-core resolver 和一次原子恢复。resolver 在数据查询后、
  数据事务外运行，只接受 job identity 匹配且状态属于 training-core 既有枚举的冻结 DTO；`None` 继续表示
  任务缺失。service 还会在 resolver 前二次拒绝非 tuple、重复、未排序、超过 limit 或含不安全 ID 的
  候选批次。非 DTO、身份错、resolver/recovery 异常或恢复结果身份错都只计当前 job 的 error 并继续，
  不生成伪造事件意图。dry-run 只报告终态/缺失候选，不写队列或分配，也不返回恢复意图。当前 grouped
  named query 的 `max_groups` 是 500；超过 500 个 distinct active job 时 host 会拒绝整个查询。live V1
  可把 `limit` 配到 500 以上，因此原子切换前必须提供 cursor/snapshot 或新的单次有界查询契约；不得把
  多个独立 offset 页面或当前拒绝行为描述为完整分页快照。
  聚合结果还要求 `recovered + errors <= scanned`，防止一个候选被同时虚报为成功和错误。live V1 的
  `_release_orphan()` 分步调用 allocation release 与 QueueEntry 更新，分别吞掉异常后仍会继续发布恢复事件，
  因而可能留下部分成功；V3 有意改为 allocation+queue 同一数据事务、任一错误全回滚，并只在成功返回后
  交付提交后 intent。这是原子性与事件真实性的安全改善，不应描述为逐异常行为完全等价。
- `queue_orphan_reconciliation_v3.py` 独立保留 live `queue_orphan_reconciler.py` 的候选状态集合：只扫描
  `waiting/allocating/dispatched`，明确排除 `ready/done`。`QueueEntry.job_id` 在冻结模型契约中是唯一字段，
  因此仓储无需新增重复 grouped query：一次 `state in (...)` 查询已经是一行一 job，在 host 内按
  `job_id,id` 稳定排序后再应用 exact-int `1..500` limit，不会出现 allocation row-limit 后再去重导致
  后续 job 被挤出的错误；活跃或已释放 allocation 都不决定候选资格。候选、training-core job state、
  原子恢复结果、聚合与提交后事件意图均为严格冻结 DTO，service 会重建 DTO 并拒绝非 DTO、身份错、
  字符串子类、非法枚举或被冻结后直接篡改的对象；resolver 在候选查询后、本地数据事务外逐 job 调用，
  异常只计当前 job error。missing 或 `completed/failed/cancelled/preempted` 才视为 orphan；dry-run 完全不调用
  恢复。恢复仓储在一个 SDK 数据事务内先重读唯一 QueueEntry 并复核其仍属于候选状态；并发变为
  `ready/done` 时返回严格 skipped 结果，不释放分配、不完成队列，也不生成 intent。service 把候选
  `entry_id` 作为 `expected_entry_id` 传入恢复仓储；事务内 current 必须同时匹配 entry/job，且该比对发生在
  绑定或读取 allocation repository 之前，旧候选被同 job 新 entry 替换时不会释放新 entry 的资源。仍为
  候选时，恢复仓储先对 current QueueEntry 发起只写回原 `state` 的 expected-version CAS。真实 host 的
  data repository 会在 update 内通过 `select_for_update()` 锁住该行、复核版本并只推进技术 version；回包
  还必须精确保留 entry/job/priority/submitted/state/attempts/error/state_changed_at/gang 与 `created=false`。
  所有会同时触及 QueueEntry/GpuAllocation 或改变 active allocation 的 V3 写事务先取得持久化 job guard。
  通用 reserve 随后查找 QueueEntry，不存在时保留合法的 allocation-only setup，存在且未 done 时再做同值
  QueueEntry CAS，done 时在任何 GPU 访问前拒绝。failure 因入口只有 entry ID，会先做一次无锁 Queue 快照以
  取得 job ID，guard 后严格重读并要求完整快照一致，才允许访问 GPU。gang abort 先无锁读取 gang/member
  快照，按 job ID 排序取得全部 member guards，再重读并绑定 gang/member identity/version 后写 GPU/Queue/Gang，
  避免多 job 反序死锁。completion、cancel、queue/allocation orphan recovery、release、activate、requeue 与
  claim/reserve 也都在任何 Queue/GPU 仓储访问前取得已知 job guard。该保证仍不包括三个 live V1 ORM 入口。
  随后 recovery 通过 completion/cancellation/reconciliation 共用的
  严格分页 helper 读取该 job 全部
  active/reserved allocation：每页必须是 exact PageDTO、匹配请求 page 与 500 页宽、保持 exact-int
  `0..5000` total 不漂移、返回精确应有行数，并且每行 job/state/created 合法、allocation ID 全局唯一且
  严格递增；跨 job、released、created、重复、乱序、短页或伪造 metadata 都在任何 release 写入前拒绝。
  校验通过后才 CAS 写入 `done`、
  `orphan_queue_entry_recovered`、aware `state_changed_at` 与 `version+1`；任一 allocation 或 queue
  update 回包的 ID/job/device/slice/state/time/version/created 字段伪造都会让整批 provisional 写入回滚。
  返回结果不含预算结算意图，只包含成功提交后发布 `training.scheduler.queue.orphan_recovered` 所需的本地事实；
  聚合结果还会本地复制重建每个 intent，再验证计数与唯一身份，预先篡改的 reason/identity/count 不会被
  原 tuple 绕过。
  重放和并发 skipped 不重复生成事件。live V1 会分别吞掉 allocation release、QueueEntry update 和事件
  publish 异常，可能部分成功且仍夸大事件；V3 有意改为本地写入全有或全无、事件仅在成功返回后发布。
  FakeHost 用例已确定性验证 job guard 必须先于任何 QueueEntry/GpuDevice/GpuAllocation 读写、CAS 冲突
  不访问 allocation，以及伪造 guard 回包会回滚。真实 PostgreSQL 15（本机 `sm_postgres`，数据库
  `sm_sys_data`）已运行
  `pytest --reuse-db plugins/training-scheduler/tests/test_v3_job_allocation_guard_postgres.py`，结果为
  `5 passed, 1 warning`：第二事务实际等待第一事务提交，CAS stale version 通过最多 3 次严格重读恢复；
  same/different-payload upsert 验证了 loser 持锁应用自己的 payload，different-key 业务唯一冲突未被误吞；
  completion/release 与 reserve 的双事务用例验证了阻塞、无死锁及串行最终态。该证据不等于
  已完成生产迁移：每个目标 PostgreSQL 数据库仍必须应用 `0004` 并在切换前复跑同一测试。
  live V1 事件固定使用 `reason=terminal_job_with_active_queue_entry`，而 V3 intent 内部细分为 `missing_job`
  或 `terminal_job:<state>`。这是发布阻断的 adapter contract：最终 adapter 必须继续保留旧外部 reason，
  并把 V3 细分原因放入新增字段或审计 metadata；在消费者迁移完成前不得直接用内部 reason 替换既有
  事件字段。必须补真实 adapter/consumer 回归，验证旧 reason、payload 脱敏、重复事件幂等和发布失败后
  不夸大计数，再允许 API V2 切换。
  `ready` 是否应在最终状态机纳入 orphan 扫描仍是 API-v2 cutover 的显式产品选择，当前切片不擅自改变
  live 行为。当前单页最多 500；若要保持 live 可配置的 501+ 扫描，仍需 host cursor/snapshot 或新的
  单次有界查询契约，不能用多个独立 offset 页冒充并发一致扫描。
- `abort_gang_and_release_members` 通过冻结的 `GangSet.queue_entries` 反向关系分页取得成员，在同一
  数据事务内释放成员 active/reserved 分配、完成未结束的成员队列并 CAS 中止 gang；rendezvous secret/
  端口释放是唯一的提交后缓存意图，runner 取消事件同样由调用方提交后发布。
- 单卡活跃分配明细通过已声明的 `GpuDevice.allocations` 反向关系读取，且只允许
  reserved/active 过滤；released 历史行不会出现。资源池与集群容量则一次分页读取活跃分配，
  避免对每张 GPU 发起关系查询；节点级和设备级成员可以在同一只读投影中合并，drain 设备不进入容量。
- 集群容量以不可变元组按节点和厂商汇总总量与空闲量；不访问系统节点 ORM，因而可在 V2 清单切换后
  继续保持插件数据边界。
- `plugin_apis_v3.py` 现已补齐 13 个既有 management plugin API 的声明式 facade：基础/详细队列快照、
  priority、requeue、cancel、allocation list、cluster capacity、资源池 upsert/list/delete/capacity/
  allocations 和 GPU device state。基础快照继续返回四个冻结 DTO 分桶，详细快照单独保留位置、等待秒数、
  原因和 V1 的完成样本估时，不再把两个合同合并。普通 reader 的 visibility resolver 只接受 exact tuple、
  已查询 job 子集、无重复的字符串 ID；异常、未知、重复、错误类型和可变 list 全部 fail closed。
  priority 在同一事务读取 current、CAS 更新并返回冻结 previous/current 结果，raw 回包必须只改变
  priority 且 version 精确加一；facade 不再事务外预读。cancel done 重放保持 `already_done` 形状，但
  保留域 settlement marker 会继续携带预算结算意图，其他 done 不携带意图。权限/visibility 使用白名单
  用户 actor；requeue、runner cancel、settle 的 machine call 另行构造固定 scheduler service actor，不采信
  payload 自报 service、permissions 或 superuser 字段。
  requeue 现在返回严格 `QueueRequeueResult`，并在 job guard 后的同一 SDK 数据事务释放 allocating/ready/
  waiting 的全部 active/reserved allocation、CAS 重置 QueueEntry；dispatched 且仍有分配继续拒绝。任一
  allocation 或 queue 更新回包伪造都会让全部 provisional 释放回滚。
- Management allocation list 只通过固定 `GpuAllocation.device` include 读取，严格绑定分页 metadata、
  allocation/device key、状态和 aware `reserved_at`；资源池分配在一次最多 500 行的活跃分配快照上按
  node member 与 explicit device member 并集过滤并返回绑定 total/limit/offset 的冻结页。资源池 upsert
  在一个 SDK 数据事务内读取声明 GPU 能力、CAS create/update pool、删除旧成员并创建全部新成员；更新
  保留原始 creator。pool/member raw DTO 的 owner、key、version、created 与字段均绑定，第二成员或 pool
  回包伪造会整体回滚。direct list/delete、management relation、create response 共用严格成员 decoder；
  SDK 合法的正整数/安全字符串 `RecordKey` 保留原始 `int | str` 类型，拒绝 bool、非正整数和不安全字符串，
  并绑定 owner、created、record/field version、自然键、ID 唯一性与排序。固定 management
  snapshot 最多覆盖 500 个 pool、每池 relation 的 500 个成员、500 个在线设备和 500 条活跃 allocation。
  独立 member list/delete 的专用 helper 严格校验页号、页宽、total 与精确页长；cluster/pool capacity 的
  通用 `_list_records` 仍可走最多 5000 行 offset 页，但不严格绑定 metadata，也不是并发快照。更高上限或
  并发一致读取需要 host cursor/snapshot 或单次有界查询。资源池 allocation 在任何数据调用前验证 ASCII
  slug、exact non-bool `limit 1..500` 与 `offset 0..1_000_000`。
- GPU node/device 状态切换在单个数据事务中先读至多 500 个目标设备且不 include 历史关系，再用一次
  `gpu_device in selected_ids AND state in (reserved, active)` 固定查询读取至多 500 条活跃分配，最后 CAS
  全部设备并返回冻结 previous/current device 与去重 active job IDs。501 条 released 历史不影响该查询；
  活跃 total 501、缺目标、分页/identity/owner/排序/更新回包畸形均 fail closed，第二设备
  回包失败会回滚第一设备。training-core project resolver 和 `training.scheduler.gpu_device.state_changed` 发布只在
  本地提交后运行。requeue/cancel 的 training-core 调用同样只在提交后执行，调用失败向调用方抛出而不返回
  `scheduled/executed` 成功回包；已提交本地状态不会伪装成可回滚的外部事务。GPU project resolve 或 event
  publish 仍按 V1 best-effort 降级为空 project/跳过失败事件，最终 cutover 必须配套可观测告警或 outbox。
- 本切片没有修改 `plugin.yaml api_version`、live hooks、HTTP routes 或 workers。现有 manifest 已具备本切片
  使用的固定 filters/order 和 `GpuAllocation.device`、`GpuDevice.allocations`、pool member relations，因而
  未新增 grant。通过 facade/仓储测试只证明 declaration-only V3 准备完成，不表示 live API v2；生产切换仍
  依赖所有 V1 调用方原子迁移、目标数据库应用 `0003/0004`、PostgreSQL job-guard 回归和真实 adapter/consumer
  测试。
- SDK 通用 `test_fake_host_v3.py` 覆盖删除后幂等键索引重放与整型主键单调分配，防止资源池
  替换等先删后建流程被测试替身错误掩盖。
- `maintenance_drain_v3.py` 与 `SchedulerDataRepository` 的维护租约切片已改用单个
  `ctx.data.transaction()`：按 `window_id` 幂等创建 `MaintenanceDrainLease`，在同一事务内完整读取最多
  500 个节点 GPU 和最多 500 条活跃分配，以 expected-version CAS 把原 online 设备切为 drain，并把精确
  设备 ID/排空后版本写入冻结租约。重复 request 只刷新活跃计数，不扩大恢复集合或再次推进设备版本；
  status 不会创建租约；restore 只恢复仍为 drain 且版本与租约一致的设备，人工 offline/其他并发改动计入
  skipped，无租约恢复是幂等空操作。Hook payload 未知字段在任何 data call 前拒绝，伪造第二个设备更新
  回包会使租约创建和前一个 provisional drain 一并回滚；模块级 Hook handler 也通过绑定的 SDK context
  走同一仓储路径。纯 FakeHost 回归为 `5 passed`。该模块仍是
  declaration-only，live hooks 继续指向 ORM `maintenance_drain.py`，因此 API V2
  原子切换和真实宿主事务/回滚测试仍是发布阻断项。
- `request_job_or_gang_cancellation()` 现先读取冻结 QueueEntry 投影：普通任务复用既有 V3 单任务取消；
  gang 成员则调用 `abort_gang_and_release_members()`，在一个数据事务内按 job guard 顺序释放全部成员分配、
  完成成员队列并 CAS 中止 GangSet。返回值只含排序去重后的 member job ID、runner 取消与 rendezvous 清理
  提交后意图；aborted 重放不重复产生意图。单任务/已派发/gang 聚焦回归为 `3 passed`。live
  `training.job.cancelled` hook 仍使用 ORM handler，且提交后 runner/rendezvous/预算适配器尚未切换。
- `gang_dispatch_v3.py` 新增 whole-GPU gang 本地准备：先解析 runner，再从声明式在线设备与活跃分配中按
  node/accelerator 稳定选择不同节点、相同每成员 GPU 数的设备，随后一次调用仓储原子创建 GangSet、推进
  QueueEntry、预留全部 GPU 并写入固定 rank 的 GangMemberDispatchPlan。无 runner 在任何 data call 前返回；
  distinct node 容量不足不改变队列。重放不把本任务已预留 GPU 误判为外部占用，而是从持久化 plan、
  allocation 和 device 版本重建 member specs，再由仓储复核。聚焦回归为 `3 passed`。当前只支持 whole GPU；
  rendezvous port/secret、training-core 状态和实际 runner delivery 仍是提交后 live adapter 阻断项。
- `scheduler_cycle_v3.py` 已把单节点 V3 的 planning、preparation 与 durable delivery 串成一个有界纯编排
  入口，外部身份解析、Core ensure/commit、Runner dispatch 和 envelope 构造全部是显式 callback。真实
  FakeHost 流程验证调用顺序固定为 Core ensure -> Runner -> Core commit -> Queue ACK，最终 QueueEntry 为
  dispatched；空队列不触发任何外部 callback。聚焦回归为 `2 passed`。当前仍缺把 live PluginService/Host
  ports 转成这些严格 callback 的适配器，以及 gang 与单节点候选在同一 tick 中的调度策略。
- `RendezvousNamespaceStore` 的纯 SDK 回归验证敏感 gang secret 的过期、端口 `add` 排他、
  成员 ready 去重以及按命名空间而非全局上限拒绝过长 TTL。
- 本机 Django 4.2 无法初始化项目需要的 Django 5.2 `CheckConstraint(condition=...)`，
  因此该纯 SDK 测试被显式标记为 `unit`，不应以跳过替代验证。
