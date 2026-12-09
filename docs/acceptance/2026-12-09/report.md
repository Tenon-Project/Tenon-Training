# Training 插件验收报告（2026-12-09 ~ 2026-12-10）

## 结论

本轮完成了独立 Docker 验收栈、管理员浏览器登录、数据集导入、CPU 与 Tesla P4 真实训练、任务终态结算、TDengine 断连降级与恢复回迁的实测，并修复了多个阻断性缺陷。CPU 真实训练以 `completed`、退出码 `0` 结束；Tesla P4 真实训练同样以 `completed`、退出码 `0` 结束，产出 `best.pt`（5,641,711 字节）、`last.pt`、`results.csv`，GPU 资源已释放。

本轮**未达到完整验收条件**：`gakumas_rl`、LLM、普通用户完整流程、Worker/Scheduler 重启恢复、S3 降级后的快照校验与回迁、训练日志/产物页、桌面/移动/深色 UI 全量验收未完成；GPU 产物上传因对象存储 `compose` 失败未进入平台产物库。本轮已将单源 compose 改为显式服务端复制并在 RustFS 上实测通过，但旧失败的完整根因尚未证实，也尚未用完整训练任务重新验证平台产物库。未验证项不计为通过。

## 测试环境

| 组件 | 说明 |
|---|---|
| 验收栈 | `training-platform-8ea722a71923`（CPU/GPU）与 `training-platform-5531eee9233e`（12-10 复验），独立 PostgreSQL/Redis/RustFS/TDengine/nginx TLS/Panel/Worker/Scheduler |
| 节点 | 本机 Docker 内的 arm64 验收节点，mTLS + SPIFFE + OS sandbox；为配额卷测试临时使用 privileged 容器 |
| 前端 | Vite 开发服务器 `127.0.0.1:3002`；登录与页面渲染可用，但 12-10 复验时 IAB 后端未投递鼠标事件，点击型 E2E 未完成 |
| GPU | 远端 Tesla P4（`192.168.100.10`，7.5 GiB，driver 580.178.04）；独立 mTLS 验收节点容器，只使用 GPU 0，未占用 V100 |
| 数据 | HuggingFace `abhinand4as/coco128`（128 图）导入为项目数据集版本；CPU 与 GPU 两轮独立栈均复用同一仓库 |
| 代码 | `code4.zip`（CPU）与 `code12.zip`（GPU：只读数据集复制、去缓存、`workers=0`、`amp=False`、`batch=2/imgsz=256`） |
| 环境预设 | CPU：`Ultralytics CPU venv` v1；GPU：`Pascal CUDA 2.3.1` docker 预设，镜像 `servermanager/training-acceptance:...-recovery`（torch 2.3.1+cu121、Ultralytics 8.3.0） |

## 实际执行结果

| 验证方式 | 范围 | 结果 | 证据 |
|---|---|---|---|
| 浏览器 E2E | 管理员登录、项目/实验、数据集导入、提交页、任务详情、完成状态 | 部分通过 | 任务 `coco128-cpu-yolo-12` 页面显示“已完成”、退出码“0（正常结束）” |
| 真实环境 | CPU YOLOv8n 训练 1 epoch（coco128，imgsz=320，batch=8） | 通过 | 任务 `99b619f7-9aaf-4ab0-9d91-47ac74eec81a`：`completed`，exit 0；训练产出 `best.pt` 5,646,255 B、`results.csv` 672 B、`results.png`、混淆矩阵与验证批次图 |
| 真实环境 | Tesla P4 YOLOv8n GPU 训练 1 epoch（coco128，imgsz=256，batch=2） | 通过 | 任务 `21bd88a0-ac3d-47ee-9e43-ac508452af25`：`completed`，exit 0；日志显示 `CUDA:0 (Tesla P4, 7599MiB)`、`64/64` 批次、`0.245G` 显存、loss 约 `4.03/5.83/4.29`；`best.pt=5,641,711 B`、`last.pt`、`results.csv=672 B`；GPU 分配 `released`，P4 `0 MiB / 0%` |
| 真实环境 | P4 资源申请与释放 | 通过 | GPU 分配 `636a...`（首轮失败任务）与最终任务分配均 `released`；`actual_gpu_hours≈0.027`；nvidia-smi 无训练进程，P4 使用率 0% |
| 真实环境 | 任务生命周期 | 通过（修复后） | 时间线包含 提交 → 排队 → 派发 → 运行 → 结算 → 完成；终态 `finished_at` 已写入 |
| 真实环境 | TDengine 正常写入 | 通过 | `st_node_usage` 3403 行；`show stables` 返回 9 个超级表 |
| 故障注入 | TDengine 停止 | 通过 | 停止后 `tdengine_telemetrynodeusage` 0 → 8 行，Redis `tdengine_degraded=1` |
| 故障注入 | TDengine 恢复回迁 | 通过 | 恢复并修复容器重启后的 root 密码后，降级表回迁至 0 行，`tdengine_degraded` 清除，`st_node_usage` 增至 66 行 |
| 故障注入 | S3 停止后的上传降级 | 部分通过 | `presigned_put_url` 切换为 Panel 本地票据 `/api/s3/storage/object/<ticket>`；PUT 返回 200，本地对象 937 B、sha256 正确 |
| 故障注入 | S3 恢复与回迁 | 未通过 | 快照校验失败“上传对象不存在或大小与声明不一致”；S3 恢复后 `s3_degraded` 清除，但本地降级对象未回迁，仍留在 `/app/data/objectstore` |
| 自动化 | 插件沙箱超时/清单契约 | 通过 15 项 | `src/apps/plugin/tests/test_worker_handler_timeout.py` |
| 自动化 | Venv lifecycle / process identity | 通过 22 项 | `training-runner-venv/tests/test_lifecycle.py` |
| 自动化 | Venv 节点插件 prepare/launch/probe | 通过 34 项 | `training-runner-venv/tests/node/test_node_plugin.py` |
| 自动化 | Venv monitor 资源与 probe 信封 | 通过 18 项 | `training-runner-venv/tests/test_monitor_resource.py` |
| 自动化 | Scheduler running 早于 dispatch commit 的延迟重放 | 通过 19 项 | `training-scheduler/tests/test_v3_terminal_live_events.py` |
| 自动化 | 节点插件数据目录交接 | 通过 2 项 | `node/tests/unit/test_plugin_worker_data_handover.py` |
| 故障注入 | 节点停止与重启恢复 | 通过（人工观察，未保留原始时间戳日志） | 停止节点容器后 10 s 轮询点 `online=False`；重启后 12 s 轮询点恢复 `online=True`，worker 日志记录自动重新下发 `training-runner-venv` bundle（`changed=True`） |
| 真实环境 | 单源对象合成 | 人工复现通过（未纳入自动化证据） | 12-10 在 RustFS 栈上手工执行 4 字节单源 compose 返回 True、读回 `ABCD`；自动化套件 `119 passed, 1 skipped`（mock 覆盖复制选路，不等同真实 RustFS 证据） |
| 自动化 | 验收 HTTP 客户端 PQC 登录 | 通过 | 按 `pqc1` ML-KEM-1024 + AES-256-GCM 信封登录管理员成功；原 RSA-only helper 已修复 |
| 浏览器 | 真实鼠标交互 | 阻塞 | 当前 IAB 后端未向前端投递任何 click/mousedown 事件（页面监听记录为空），Playwright 点击同样超时；仅 `fill`/键盘事件可用，故本轮无法完成真实点击型 E2E，原因记为工具环境限制 |

## 缺陷与修复

1. **Venv prepare 被 30 s 沙箱超时截断**：Panel 侧允许 prepare 等待 1900 s，但插件沙箱默认 30 s 会把仍在节点安装依赖的请求判超时。新增通用 manifest 字段 `runtime.execution_timeout_seconds`（1..3600），加载时应用到 `PluginSandbox`；`training-runner-venv` 声明 1900 s。涉及 `src/apps/plugin/core/loader.py`、`sandbox.py`、`plugin.yaml`、文档与单元测试。

2. **节点插件启动时递归 chown 数万个 venv 缓存文件**：每次插件握手都 `os.walk` 整个 cache，超过 10 s 握手超时。交接前先检查数据根属主，已属于沙箱用户则跳过整树遍历；同时把 `managed_users/<owner>` 根纳入交接，否则降权插件无法创建临时用户。涉及 `node/node_agent/plugins/worker_process.py` 与节点单测。

3. **节点 prepare/launch/probe 失败与结果被吞掉**：处理器只发异步 `state_changed`，而 gRPC 节点链路不转发插件异步事件。prepare 失败被当作成功、launch 缺少 pid、probe 永远返回空结果。改为同步返回结果并在失败时抛出，使 Panel 得到确定性失败/进程身份/终态。涉及 `training-runner-venv/node/handler.py` 与单测。

4. **Panel 未解包节点动作结果信封**：`_extract_v3_process_id` 只查顶层字段，`_parse_probe_state` 不识别 `{action,ok,request_id,result}`，导致 launch 被判 uncertain、monitor 永远停在 `preparing`。两处均增加嵌套 `result` 解包并补测试。涉及 `lifecycle.py`、`monitor.py` 与单测。

5. **running 事件早于 dispatch commit 导致任务卡在 dispatching**：Runner launch 返回后立即发布 running，而 Core 的 dispatch commit 事务稍后才把 allocating 推到 dispatching。Scheduler 捕获 `非法状态迁移` 后延迟 2 s 重放 running（新增 worker handler `training_scheduler.apply_runner_running`）。涉及 `terminal_events_v3.py`、scheduler `__init__.py` 与单测。

6. **验收栈 S3 公网入口在 Docker Desktop 内不可达**：测试节点无法访问宿主机 LAN IP，bundle 同步超时。验收脚本允许 `TENON_ACCEPTANCE_S3_PUBLIC_ENDPOINT` 覆盖为 `host.docker.internal:18445`；仅影响测试栈。

## 未修复/未完成问题

1. **节点插件异步 state/output 事件在 gRPC 链路上丢失**：节点日志持续出现 `未映射的节点异步事件已丢弃: plugin:training-runner-venv:state_changed/output`。影响：训练日志页为空（`training_job_log_chunk` 0 行）、实时日志不可用。修复需要扩展 `async_events.proto` 并在 Go gateway/Panel 增加通用 plugin event 分发，本轮未实施。
2. **S3 降级快照校验失败**：本地票据 PUT 成功且对象存在（937 B），但 `complete` 后的校验报“上传对象不存在或大小与声明不一致”。S3 恢复后本地对象未回迁，说明降级对象未登记到回迁索引或读取路径未走本地存储。
3. **S3 降级上传缺少回迁记录**：恢复后 `s3_degraded` 清除，但 `/app/data/objectstore/.../source.zip` 仍保留，未迁移到 S3。
4. **节点上线时 bundle 同步竞态**：GPU 栈中节点连接事件触发同步时 tunnel 尚未就绪，3 次快速重试全部失败进入 DLQ；本轮节点停止/重启后自动同步成功（12 s 内 `online=True`，bundle `changed=True`），说明该现象与 S3 降级/不可达叠加有关，纯 tunnel 竞态仍需独立复现。
5. **连续补偿失败后任务卡在 allocating**：第二次补偿失败会保留 `allocating` 且不再重试（attempts 达到当前轮次），只能人工取消。需增加 allocating 僵尸检测与兜底失败/重试出口。
6. **运行时长统计偏大**：实际进程约 1 分钟结束，但任务在 27 分钟后才由 monitor 发现终态，页面显示“运行时长 27 分 12 秒”。终态探测链路仍有延迟。
7. **TDengine 容器重启后 root 密码恢复默认**：验收环境重启 TDengine 后需手工 `alter user root pass ...`，否则回迁任务持续认证失败。属测试栈持久化配置问题，需在栈初始化中固定密码或持久化。
8. **产物未发布**：本轮完成任务的 `training_artifact`/`training_checkpoint` 均为 0；训练产出在 clean 前存在于节点工作区，但未声明/验证产物发布链路（第二次带产物任务在 prepare 阶段超时，未完成）。
9. **GPU 产物上传 `compose` 失败**：最终 P4 任务 `21bd88a0` 已声明 `coco128-p4/weights/best.pt`，训练完成后 `api_finish_runner_artifacts` 在 `object_storage.compose` 抛 `ValueError("compose 失败")`，平台只登记了 10 个日志产物；`best.pt`/`last.pt` 仍保留在节点 `managed_workloads/21bd88a0.../outputs/coco128-p4/weights/`。复现显示宿主磁盘耗尽时 RustFS 单段 compose 会返回伪 `Disk full`；单源复制修复已落地，但尚未用完整训练任务重验平台产物库。
10. **HF 数据集含旧 Ultralytics `.cache`**：导入版本内 `labels/train2017.cache` 由不同 numpy 生成，直接训练报 `ModuleNotFoundError: numpy._core`；数据集挂载为只读，训练脚本必须复制到可写目录并排除 `.cache`。
11. **Docker 预设提交的 S3 直传 URL 返回 400**：验收栈的 `presigned_put_url` 由宿主机进程直接 PUT 时返回 `AuthorizationQueryParametersError`，与 URL 的 Host 和 Docker Desktop 转发口不一致有关；本轮代码包改用 Panel 内 minio 客户端写入同一 object key 后完成快照。需用容器内客户端复验真实节点链路。
12. **P4 默认 batch/imgsz 会 CUDA OOM**：`batch=8/imgsz=320` 在 7.5 GiB P4 上报 `torch.cuda.OutOfMemoryError`（尝试分配 20 MiB），`batch=2/imgsz=256` 可稳定完成；建议在 GPU 预设中给出显存自适应默认值或在提交页提示。

13. **验收 HTTP 客户端仍按 RSA 登录**：认证入口已切换为 `ML-KEM-1024+HKDF-SHA384+AES-256-GCM` 的 `pqc1` 信封，`live_http.ApiClient.login` 仍调用 `load_pem_public_key`，导致依赖它的真实 HTTP 验收全部无法登录。已按前端契约实现 Python PQC 信封（`encapsulate()` 返回顺序为 `shared_secret, ciphertext`）并保留 RSA 回退，实测管理员登录成功。

14. **单源对象合成触发 RustFS 伪 `Disk full`**：minio 7.2.20 对单源 compose 会短路为 `CopyObject`，并发送 `metadata_directive=REPLACE`；本轮改为显式 `copy_object`（默认 COPY 元数据）后，4 字节对象在 RustFS 上成功读回。旧路径失败的现场同时存在宿主盘接近写满，具体触发条件尚未证实，因此把“磁盘耗尽导致伪 Disk full”降级为相关性假设；单源复制优化保留，并增加源/目标 Content-Type 一致性判断与“禁止经 Panel 全量中继”的回退约束。

15. **Workspace 验收登录客户端 PQC 契约错误**：`training-workspace/tests/e2e/panel_login.py` 使用 `kem_ciphertext` 作 HKDF salt、`tenon.password.kem.v1` 作 info，并要求旧算法名 `ML-KEM-1024`，真实 `/api/auth/public-key` 返回的 `pqc1` bundle 会在登录前直接失败；其自身测试用同一组错误常量做往返，形成假绿。已改为 `key_id` salt、`tenon.pwd.transport.pqc1` info、完整算法名与 `envelope_version` 校验，并补 PQC 往返及非法 key_id/版本/公钥负向测试。

## UI/UX 问题清单（按严重度/频率/价值排序）

1. 高：提交页资源类型会被重置为 GPU（GPU 0/0），已选环境/数据集仍在，但“改用 CPU”需在最后再点一次；资源类型状态与表单其他字段不一致。
2. 高：训练日志页在任务运行/完成后为空（后端事件丢失），用户无法判断训练进度与失败原因。
3. 高：CPU 任务停止确认框写“释放 GPU 资源”，与 CPU 任务语义不符。
4. 中：任务列表与详情状态不一致（列表“已暂停”/详情“可用”类问题此前已记录，本轮仍可见类似不一致）。
5. 中：完成页“运行时长”包含终态探测延迟，显示 27 分钟，与实际训练时长不符。
6. 中：项目详情页重复的“提交训练任务”按钮（hero + 概览区），自动化与用户都可能点错。
7. 中：提交页 Monaco 入口命令编辑器在部分交互后宽度塌缩到 5 px，无法点击输入；需检查布局容器。
8. 中：节点插件同步失败只进 DLQ，无页面提示或重试入口。
9. 低：任务提交摘要“待补全”与实际已填环境/代码/数据不一致，提示“请先补全环境、代码镜像和可用 GPU 约束”会误导 CPU 用户。
10. 低：项目成员显示“未知用户”、缺少权限引导（此前记录，本轮未复测）。

## 清理情况

- 已删除本轮全部验收容器（CPU 栈、GPU 栈与 12-10 复验栈 `training-platform-5531eee9233e` 的 Panel/Worker/Scheduler/Node/PostgreSQL/Redis/RustFS/TDengine/nginx）。
- 已删除三份验收私有状态目录（CPU 栈 1.5 GB、GPU 栈、12-10 复验栈），含 PostgreSQL、S3、节点缓存与训练工作区。
- 已删除本轮构建的验收镜像标签（CPU/GPU worker、node、gateway、django；12-10 的 `training-e2e-20261210` 三个镜像）；远端临时目录 `/tmp/tenon-gpu-node` 与远端验收节点目录已回收。
- 已停止本轮启动的 Vite 开发服务器与 TCP 转发进程；未操作既有的 5199/4174 等长期开发进程。
- 未执行全局 `docker prune`，未操作既有远端节点、V100 上的 llama-swap、既有容器或 GPU 分配；P4 复核为 `0 MiB / 0%`。
- 复验期间宿主盘一度接近写满（Docker VM 仍持有旧验收卷文件句柄），已重启 Docker Desktop 释放并复核容器列表为空；该环境问题与 RustFS 伪 `Disk full` 的复现直接相关。
- 保留 `.codex-artifacts/training-e2e-20261209/` 下的构建/测试日志、代码样本与 GPU 训练产物 `gpu-best.pt`（5,641,711 B）及 `gpu-results.csv` 作为证据。

## 自动化命令与结果

```bash
DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/apps/plugin/tests/test_worker_handler_timeout.py -q
# 15 passed

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/plugins/training/training-runner-venv/tests/test_lifecycle.py -q
# 22 passed

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/plugins/training/training-runner-venv/tests/node/test_node_plugin.py -q
# 34 passed

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/plugins/training/training-runner-venv/tests/test_monitor_resource.py -q
# 18 passed

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/plugins/training/training-scheduler/tests/test_v3_terminal_live_events.py -q
# 19 passed

cd node && PYTHONPATH=. ../.venv/bin/python -m pytest tests/unit/test_plugin_worker_data_handover.py -q
# 2 passed

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/apps/s3_storage/tests \
  src/plugins/training/training-core/tests/e2e/test_live_http_contract.py -q
# 119 passed, 1 skipped

DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  .venv/bin/python -m pytest src/apps/s3_storage/tests/test_recovery_integration.py \
  src/plugins/training/training-core/tests/e2e/test_live_http_contract.py \
  src/plugins/training/training-workspace/tests/e2e/test_panel_login.py -q
# 41 passed, 1 skipped（审查修复后的定向回归）
```

## 遗留验收范围

- Tesla P4 微调、多卡/GPU 配额并发冲突；本轮只验证单卡单任务。
- GPU 产物 `compose` 修复后的平台产物库/模型导出验收（当前 best.pt 仅保留在节点工作区）。
- `gakumas_rl` 真实训练与入口命令/环境预设组合。
- 训练日志、Checkpoint、产物发布与模型导出的浏览器验收。
- S3 未配置/断连/恢复的完整快照校验与数据一致性。
- Worker/Scheduler/Panel 重启恢复、重复提交、取消/重试（节点离线/重连已做基础验证：10 s 离线、12 s 恢复并自动同步 bundle）。
- LLM（`Qwen3.8-Flash-Next-Uncensored`）、CVAT、工作区、多用户并发与跨项目权限。
- 桌面/移动/深色模式全量 UI/UX 与可访问性验收。
