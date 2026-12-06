# 独立 Training 验收

这些脚本管理独立测试数据库、存储、账户、证书和测试节点。不得把生产配置写入状态文件。状态目录必须仅当前用户可读，不能提交账户文件、状态文件、回执、证书或私钥。

当前验收使用本机及指定测试机已有的基础镜像；脚本会记录实际镜像 ID，并在启动前核对 Worker/Node 产品源码哈希。这是测试环境工具，不是通用生产部署方案。

## 准备

1. `disposable_stack.py init` 建立私有状态目录，`start` 启动基础设施，`telemetry` 建立独占 TDengine。
2. 通过 `disposable_stack.py run --state <状态文件> -- <命令>` 在独立配置下迁移并运行 `disposable_seed.py`。命令会覆盖数据库、Redis、S3存储、TDengine 及认证配置，拒绝 SQLite 强制开关。
3. 以 `Dockerfile.node-acceptance` 在明确的测试机 Docker daemon 构建 Node 镜像；使用 `disposable_node.py start --state <状态文件> --host <测试机>` 启动。源码预检、mTLS、Ed25519 与 OS 沙箱保持启用。
4. 用 `disposable_job_setup.py` 创建本轮 GPU 池、项目、实验和环境；训练输出使用受管 checkpoints 目录。已存在的准备回执不会被覆盖。
5. 以 `Dockerfile.worker-acceptance` 构建 Worker 镜像，分别用 `disposable_worker.py start --role worker` 和 `--role scheduler` 启动本轮实例。两者使用生产相同的自动重启策略；只挂载必要的本轮 CA、发布密钥和数据目录。
6. 用 `disposable_worker.py start --role panel` 启动同一独立栈的 Panel。该入口仅向回环地址发布端口，反向代理只增加实际 Docker 网桥网关的精确 CIDR，仍要求独立代理密钥和有效客户端证书。确认实际 API 已可用后再执行测试，不以容器已启动代替服务就绪。
7. 需要完整 HTTP 四身份测试时，通过独立配置执行 `disposable_seed.prepare_http_accounts()`。它建立异人审批账号与只读成员角色，回执为私有 `http-accounts.json`，不重置原有账户。

## 验证

`test_artifact_delivery_docker.py` 在独立 Docker 节点验收产物交付。设置 `TRAINING_E2E_DISPOSABLE=1` 和 `TRAINING_ARTIFACT_DOCKER_CONFIG`，后者指向私有 JSON 文件，包含回环地址 `base_url`、验收账户 `admin` 和节点已有的 Python 容器镜像 `image`。本入口使用本地对象存储的票据接口。测试通过真实 API 触发两条 CPU 流水线，核对 Docker 创建记录、下游读取、下载摘要、必需产物缺失和运行容器回收。

设置 `TRAINING_E2E_DISPOSABLE=1` 与 `TRAINING_GPU_E2E_STATE=<私有状态文件>`，运行 `test_disposable_gpu_job.py`。测试执行真实 CUDA 工作负载，检查成功终态、脱敏、重放、预算和恢复；忙碌库存用例仅在真实库存忙碌时执行。

`test_real_training_scenario.py` 使用同一状态文件，实际登录管理员、成员和无权限用户，并验证匿名请求。该文件不再包含占位场景；其他业务路径的证据及未覆盖范围见仓库的 `docs/training-real-scenario-matrix-20261029.md`。

`test_disposable_gpu_job.py` 同时检查成功任务的两路持久日志，以及真实参数错误任务的合并 SSE、失败退出码、预留归还和结算重放。`test_live_job_logs.py` 使用 `TRAINING_LOG_E2E_JOB_ID` 读取本轮已产生 stdout/stderr 的任务，核对合并顺序、票据和权限。

日志页面的真实浏览器入口为 `frontend_playwright/logs-live.config.ts`。指定 `TRAINING_E2E_DISPOSABLE=1`、私有 `TRAINING_E2E_ACCOUNTS_FILE`、`TRAINING_LOG_E2E_JOB_ID`，并可用 `TRAINING_LOG_E2E_NEEDLE` 指定真实报错片段。前端开发服务固定使用回环地址 4189、代理至独立 Panel 18328；测试通过登录表单检查三断点、双主题、导出、清空、刷新、返回与无权限深链，不注入登录状态或日志。

CVAT 测试环境由 `plugins/training-cvat/tests/e2e/acceptance_stack.py` 管理。使用固定版本源码和独立 project，故障用例只操作 owner 标签匹配的 Worker/S3存储。创建账户前先保存私有意图；响应丢失后使用同一状态重试，不重置未知账户。真实测试入口为 `test_cvat_dataset_import_e2e.py`，配置项以该文件为准。

每次运行使用独立结果文件名。成功、失败、跳过及未执行分别记录；有界等待超时后应检查真实状态，不能放宽断言或伪造库存、事件和日志。

## 回收

先核对本轮任务都已结束、GPU 分配释放且没有本轮容器残留，再停止独占 Worker/Scheduler。`disposable_node.py purge` 按回执主机及标签回收远端节点、目录和凭据；`disposable_stack.py stop` 与 CVAT `stop` 仅回收本轮标签的资源。不得使用全局 Docker prune、按模糊名称批量删除，或清理其他任务的数据库及卷。
