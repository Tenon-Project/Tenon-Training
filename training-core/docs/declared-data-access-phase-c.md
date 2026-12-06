# Training Core Phase C 声明式数据访问清单

本文只覆盖下列已存在 SDK V3 目标仓储：`ExperimentReportRepository`、`SavedViewRepository`、`ComparisonSetRepository`、`ExperimentReadRepository`、`TrackingRunReadRepository`、`RunComparisonReadRepository`、`DatasetVersionReadRepository`、`CodeSnapshotReadRepository`、`EnvPresetVersionReadRepository`、`ProjectAccessRepository` 和 `ProjectAuthorizationRepository`，以及以这些仓储为唯一数据入口的 `ExperimentReportV3Service`、`SavedViewV3Service`、`ComparisonSetV3Service` 和 `RunComparisonV3Service`。它是 API v2 原子切换前的迁移清单，不改变当前 API v1 运行路径，也不构成兼容层。

## 切换前置条件

`ExperimentReport`、`RunSavedView` 和 `RunComparisonSet` 的 V3 仓储都要求乐观并发和幂等创建。当前 `model_definitions.py` 与迁移 `0015_auto_20260715_093834.py` 已补齐以下字段，并保留已有行；API v2 manifest 仍未切换：

| 模型 | 新字段 | 约束 |
| --- | --- | --- |
| `ExperimentReport` | `version` | `int`，默认 `1` |
| `ExperimentReport` | `idempotency_key` | `str(160)`，`null: true`，`unique: true` |
| `RunSavedView` | `version` | `int`，默认 `1` |
| `RunSavedView` | `idempotency_key` | `str(160)`，`null: true`，`unique: true` |
| `RunComparisonSet` | `version` | `int`，默认 `1` |
| `RunComparisonSet` | `idempotency_key` | `str(160)`，`null: true`，`unique: true` |

后续新增迁移必须依赖训练核心当前最后一个迁移文件；不得创建孤立迁移。API v2 manifest 的 `access.concurrency` 必须引用这两个字段，`create`/`upsert` 不得绕过唯一幂等键。

`../../../src/tests` 是切换门禁：它按 API v2 目标约束同时读取 `DATABASE_MODELS` 和最新 `PLUGIN_MODEL_STATE` 迁移快照，要求三个写模型都具备上述字段。不要通过先改 manifest、再补迁移的方式绕过该检查。

## 授权边界

所有下列服务在读写前都先验证最终用户：项目 owner 可访问，或存在同项目 `ProjectMember(project_id, user_id)` 行。`ProjectAccessRepository.is_member()` 已覆盖这个成员判定。

项目管理员操作不能退化为普通成员权限。`ProjectAuthorizationRepository.is_admin()` 已固定读取 owner 或 `ProjectMember.role in [owner, admin]`。迁移 `delete_experiment`、项目管理或其他管理员流时必须使用该边界，不能把调用方提供的 role、user_id 或 project_id 作为可信授权来源。

## 固定查询与写入映射

| 领域路径 | 当前 v1 查询形状 | V3 固定操作/声明 |
| --- | --- | --- |
| 实验报告列表 | `project_id`，可选 `experiment_id`，按 `created_at DESC` | `ExperimentReport.list`；仅声明 `project_id`、`experiment_id` 过滤和 `created_at`、`id` 倒序；页大小不超过 200 |
| 实验报告计数 | `project_id` 的 `count()`，上限 500 | 命名标量查询 `reports_by_project_count`，仅接受 `project_id =` |
| 实验报告详情/删除 | `id + project_id` | 先以项目范围读取；删除传入当前 `version`，未找到视为安全的空结果 |
| 实验报告创建 | 单行创建，报告快照已在服务层计算 | `CreateRecord` + 唯一 `idempotency_key`；数据库事务内只写报告行，审计在成功退出后写入 |
| 实验报告用例授权 | 调用方项目成员校验，创建草稿的 `created_by_user_id` 必须等于调用用户，项目上限 500；删除仅限创建者或项目 owner/admin | `ExperimentReportV3Service` 先验证成员并在删除前读取项目范围内报告；仓储在同一数据事务内先幂等创建，重放直接返回，新记录计数超过上限则回滚 |
| 保存视图可见列表 | `project_id AND (owner_user_id = actor OR is_shared = true)` | `DataPredicate.any_of`，只声明上述两个分支；支持可选 `is_shared = true`，按 `updated_at DESC`、`id DESC` |
| 保存视图详情/变更 | `project_id + id` 后再检查 owner 或 shared | 先以项目/id 固定过滤读取；非 owner 的非 shared 记录拒绝；更新和删除仅 owner/project/id，携带 `expected_version` |
| 保存视图创建 | `project_id + owner_user_id + name` 去重，项目总数上限 200 | 声明 owner/name 固定查询与项目计数；创建使用唯一幂等键，重复键载荷不同必须冲突 |
| 保存视图用例授权 | 调用方项目成员校验，创建草稿的 `owner_user_id` 必须等于调用用户 | `SavedViewV3Service` 先用 `ProjectAccessRepository` 验证成员关系，拒绝调用方伪造 `owner_user_id`；更新仅 owner/project/id，删除保持 owner 范围内幂等 |
| 对比集创建/更新 | `TrackingRun(project_id, id in run_ids)` 校验所有 run | `TrackingRun` 仅声明 `project_id =`、`id in`，最大 12 个 id；缺失或跨项目 id 一律拒绝，再在同一数据事务内写 `RunComparisonSet` |
| 运行记录列表/详情 | `TrackingRun(project_id)` 列表，或 `project_id + id` 详情 | `TrackingRunReadRepository` 只声明 `project_id =`、`id =`、`id in`，固定 `created_at`、`id` 倒序；详情和批量校验均先附加项目条件 |
| 运行对比指标样本 | `run_id in`、非空数值，可选指标名，按 run/指标/step 排序 | `TrackingMetricSample.list` 每次同时固定 `project_id =`、`run_id in`、`value_decimal is_null false`，可选 `name in`；未来 grant 必须读取 `created_at` 并允许排序，固定顺序为 `run_id/name/step/created_at/id ASC`，每页最多 500，总行数最多 12000 |
| 运行对比参数 | `run_id in`，可选参数键，按 run/key 排序 | `TrackingParam.list` 每次同时固定 `project_id =`、`run_id in`，可选 `key in`；排序固定为 `run_id/key/id ASC`，每页最多 500，总行数最多 1000；每个 `value_text` 的 UTF-8 编码最多 65536 字节，单次请求累计最多 524288 字节 |
| 运行对比标签 | `run_id in`，按 run/key 排序 | `TrackingTag.list` 每次同时固定 `project_id =`、`run_id in`；排序固定为 `run_id/key/id ASC`，每页最多 500，总行数最多 1000 |
| 运行对比聚合 | 多 run 概要、指标曲线/排名、参数和标签表 | `RunComparisonV3Service` 先验证最终用户项目成员关系，再用 `TrackingRunReadRepository.require_for_project` 拒绝缺失或跨项目 run；其余读取只经 `RunComparisonReadRepository`，输出冻结 DTO/tuple，不产生审计、事件或其他副作用 |
| 输入数据集版本解析 | `DatasetVersion(project_id, id)`，或多个 `id in` 供任务提交校验 | `DatasetVersionReadRepository` 只声明 `project_id =`、`id =`、`id in`；保留调用方请求顺序，缺失或跨项目版本一律拒绝 |
| 代码快照提交解析 | `CodeSnapshot(project_id, id, status=ready)` | `CodeSnapshotReadRepository` 固定 `project_id =`、`id =`、`status = ready`；只返回制品定位和校验字段，不返回 credential reference 或错误细节 |
| 环境预设版本解析 | `EnvPresetVersion(project_id, id)`，或 `project_id + preset_id` 的版本列表 | `EnvPresetVersionReadRepository` 固定项目条件后读取详情或版本升序列表；模型业务字段 `version` 不得误声明为 `access.concurrency.version_field` |
| 作业状态迁移 | `TrainingJob(project_id, id)` 后校验状态，再写新状态 | `TrainingJobStateRepository` 固定项目/id 查询，验证目标与当前状态集合，在一次数据事务中以 `expected_version` CAS 更新 `state`；事件、审计、资源释放与调度只能在事务外由用例/outbox 处理 |
| 对比集读写 | `project_id + owner_user_id + id`，按 `updated_at DESC` | `RunComparisonSet` 固定 owner/project/id 过滤、CAS 更新/删除；项目总数上限 200 |
| 对比集用例授权 | 调用方项目成员校验，创建草稿的 `owner_user_id` 必须等于调用用户 | `ComparisonSetV3Service` 先用 `ProjectAccessRepository` 验证成员关系；仓储在创建和修改时再拒绝跨项目 `TrackingRun`，更新仅 owner/project/id，删除保持 owner 范围内幂等 |
| 项目成员/管理员判定 | 项目 owner 查询，随后项目成员查询 | `ProjectAccessRepository` 与 `ProjectAuthorizationRepository` 对 `Project(id, owner_user_id)` 和 `ProjectMember(project_id, user_id[, role])` 分别执行页大小 1 的固定读取 |

关系名、过滤字段和排序字段只能来自 API v2 manifest 的冻结声明。`TrackingRun` 查询只返回冻结的 `TrackingRunReadRecord`，不得返回或暴露 ORM 行；其结果可用于 comparison set 输入校验和迁移后的项目内运行记录读模型。

运行对比的应用层行数配额按一次请求最多 12 个 run、30 个指标名和每条曲线最多返回 200 点选择：指标原始样本最多 12000 行，参数和标签分别最多 1000 行。参数还在 DTO 返回后执行 UTF-8 单值/累计字节门禁，以限制服务最终保留的参数载荷。三个读取都先检查宿主返回的明确 `total`，超过行数配额不读取后续页；分页期间 `total` 变化、提前空页或重复主键会稳定拒绝。降采样只限制响应曲线点数，不能替代原始读取行数配额。

这些门禁不等于响应字节预算或一致快照。宿主会先物化 `PageDTO`，因此应用层参数字节检查不能阻止单页历史超长行已占用内存；当前 Data API 也没有 snapshot token/cursor，`total` 不变且不产生重复主键的页边界漂移仍可能无法检测。training-core live API v2 发布前，宿主必须提供并强制 page/response UTF-8 字节预算，并为多页读取提供 snapshot/cursor；或将该读取变成一次宿主侧有响应字节上限的单次有界查询。还必须增加真实 SQLite/PostgreSQL 后端的并发翻页测试。这三项均为发布阻断，现有 FakeHost/offset page 测试不能替代。

同 step 指标以 `created_at ASC, id ASC` 决定写入先后，最后一条记录用于最新值排名。这与 `TrackingMetricAgg` 在 `step >= last_step` 时由后写样本覆盖 `last_value` 的现有语义一致。`wall_time` 是可空且可由事件上报的时间，可能乱序，不作为 tie-break。排名只接受 finite Decimal；`NaN`、`Infinity` 等非有限最新值不参与排名，同值时保持调用方 run 顺序。

`RunComparisonV3Service` 目前仅是 legacy `services/run_compare.py::compare_runs` 与实验报告快照生成路径的原子切换前置。它没有接入 API v1 handler，`plugin.yaml` 也仍未切到 API v2；不得为当前 v1 路由添加 `ctx.data` 兼容桥。

Legacy `tracking.py::_value_text_and_type` 目前仍可写入任意长度的字符串/JSON 参数。此切片不在旧入口直接加 65536 字节限制，因为那会改变 API v1 写入兼容性且不能修复历史超长行；切换前必须先制定历史数据审计/迁移或隔离策略，再在类型化 V3 ingest 入口和宿主响应预算同时执行一致限制。

## 事务与副作用

> **发布阻断：** 当前报告数量门禁只保证单个数据事务内“创建 → 计数 → 超限回滚”，并保证达到上限后的既有幂等键重放仍可返回；它不保证两个独立并发事务下的 500 条硬上限。训练核心切换 live API v2 前，宿主必须提供声明式 quota、可锁定计数行或 serializable 等等价能力，并增加真实并发回归；不得把当前单事务 FakeHost 测试解释为并发硬上限证明。

1. 授权、请求解析、JSON 规范化和报告内容计算在事务外完成。
2. 同一写用例内的插件模型变更使用一次 `ctx.data.transaction()`；不得混入缓存、对象存储、网络、WebSocket、Worker、邮件或跨插件调用。
3. 审计、缓存重建和事件/Worker 投递只能在事务成功退出后进行。若需要可靠事件投递，先在同一事务写本插件 outbox，再由既有 worker 路径处理。
4. 所有更新和删除使用读到的 `version`；冲突必须返回稳定的冲突错误，不得静默覆盖。

## 原子切换验证

在加入 API v2 manifest 和替换 live service 前，至少执行：

```bash
DEBUG=True SKIP_READY_DB_ACCESS=1 python3 -m pytest \
  plugins/training-core/tests/test_v3_experiment_report_repository.py \
  plugins/training-core/tests/test_v3_experiment_report_service.py \
  plugins/training-core/tests/test_v3_saved_view_repository.py \
  plugins/training-core/tests/test_v3_saved_view_service.py \
  plugins/training-core/tests/test_v3_comparison_set_repository.py \
  plugins/training-core/tests/test_v3_comparison_set_service.py \
  plugins/training-core/tests/test_v3_project_access_repository.py \
  plugins/training-core/tests/test_v3_project_authorization_repository.py \
  plugins/training-core/tests/test_v3_experiment_read_repository.py \
  plugins/training-core/tests/test_v3_tracking_run_read_repository.py \
  plugins/training-core/tests/test_v3_run_comparison_repository.py \
  plugins/training-core/tests/test_v3_run_comparison_service.py \
  plugins/training-core/tests/test_v3_dataset_version_read_repository.py \
  plugins/training-core/tests/test_v3_code_snapshot_read_repository.py \
  plugins/training-core/tests/test_v3_env_preset_version_read_repository.py \
  plugins/training-core/tests/test_v3_training_job_state_repository.py \
  plugins/training-core/tests/test_v3_schema_gate.py \
  plugins/training-core/tests/test_iso_datetime.py -q

PYTHONPATH=/Volumes/Projects/Tenon \
DJANGO_SETTINGS_MODULE=Tenon.settings \
DEBUG=True SKIP_READY_DB_ACCESS=1 \
python3 -m pytest plugins/training-core/tests/test_phase_c_services.py \
  -k 'SavedViews or ComparisonSets or ExperimentReports' -q
```

切换提交还必须新增真实模型 schema 门禁、普通用户/无权限用户/项目外资源 ID 的 API 安全回归、幂等重放与 CAS 冲突回归，以及事务失败不产生报告、视图、对比集、审计或外部副作用的测试。只有训练核心全部遗留 ORM 路径完成替换后，才能将其 `plugin.yaml` 置为 API v2；不得先改 manifest 或为 API v1 添加 `ctx.data` 兼容入口。
