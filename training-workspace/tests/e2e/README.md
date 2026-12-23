# Workspace Runtime 真实浏览器 E2E

完整 Panel -> Gitea UI SSO -> Workspace create/start Worker -> Gateway -> Agent ->
code-server -> Git push -> stop 流程只允许由 Codex 内置 `@浏览器` 完成交互。
测试进程负责启动真实容器和写入阶段交接文件，不包含独立 Playwright/Chrome
回退路径。

## 前置条件

- 本地路径风格验收显式设置 `WORKSPACE_RUNTIME_BROWSER_SCHEME=http`，使用稳定的
  `http://localhost` 和宿主 80 端口（可用 `WORKSPACE_RUNTIME_BROWSER_PUBLIC_PORT=80`
  明确声明）；Workspace 不再使用子域名或随机公开端口。每个 IDE 的真实入口是
  `/panel/plugins/training/<project_id>/workspaces/<workspace_id>/code-server`，Gitea
  入口是 `/plugins/training/<project_id>/gitea`。Panel 默认入口是 `/`。便携 Agent 仅在 code-server 启动前
  将 Runtime 接入带标签的本地 E2E 网络；生产运行时不会启用该连接。
- HTTPS 部署验收显式设置 `WORKSPACE_RUNTIME_BROWSER_SCHEME=https`，同时提供只解析到
  本机的 `WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST` 和
  `WORKSPACE_RUNTIME_BROWSER_WORKSPACE_BASE_HOST`、当前有效且非自签名的 PEM 证书链，
  以及权限不宽于 `0600` 的匹配私钥。证书 SAN 必须覆盖 Panel Host 和
  `*.WORKSPACE_RUNTIME_BROWSER_WORKSPACE_BASE_HOST`；Codex 内置浏览器必须信任该证书链；
- HTTP 本地验收不能替代已启用 HTTPS 部署入口的证书验收；HTTPS 模式也不能通过
  Python/curl 忽略证书错误来伪造浏览器通过；
- Gateway、Panel、code-server、Gitea、Redis 和 Nginx 测试镜像已经按固定版本准备；
- 可选的 `WORKSPACE_RUNTIME_TRAINING_CORE_VENV_CACHE` 指向与 Panel 镜像兼容的插件 venv；未设置时编排通过现有 venv 管理器准备独立环境。

## 不依赖浏览器的故障恢复编排

以下模式使用真实 Panel create/start API、独立 Worker、Gitea provisioning、Gateway、
Agent 和 code-server，但不执行 OAuth/IDE 页面交互，因此不需要浏览器证书：

主会话通过 Core 的受管仓库 API 创建项目仓库，等待仓库与成员同步完成后，使用项目私有编辑入口绑定该仓库。IDE 票据由项目 `editor/ide-ticket` 端点签发，并再次校验同一仓库、用户与运行会话。Scheduler 重启检查只消费当前容器启动后的就绪日志，再观察新的续租版本。

```bash
export WORKSPACE_RUNTIME_DATA_PLANE_E2E=1
export WORKSPACE_RUNTIME_FAILURE_RECOVERY_E2E=1
export WORKSPACE_RUNTIME_AGENT_E2E_MODE=production
export WORKSPACE_RUNTIME_SCM_PROVIDER_ID=scm-gitea
export WORKSPACE_RUNTIME_BROWSER_SCHEME=http
export WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST=localhost
export WORKSPACE_RUNTIME_TRAINING_CORE_VENV_CACHE=/private/tmp/tenon-training-core-e2e-venv-cache
export DJANGO_SETTINGS_MODULE=Tenon.settings
export DEBUG=True
export SKIP_READY_DB_ACCESS=1
export PYTHONPATH=plugins/training-workspace/tests/e2e:${PYTHONPATH:-}

python3 -m pytest \
  plugins/training-workspace/tests/e2e/test_workspace_runtime_data_plane.py \
  -q --tb=short -s
```

该模式会分别重启 Redis、Gateway、Panel 和 code-server，并在每个阶段使用新票据、
新 Gateway session 和真实 IDE HTML 验证恢复；最后停止 Workspace，检查受管容器、
网络、卷 writer 和临时控制面资源没有残留。它不能替代下面由 Codex 内置浏览器
完成的 OAuth、Source Control、终端和训练 UI 验收。

## 不依赖浏览器的 stopped 资源盘点

以下模式通过真实 Panel API 创建同一用户的 10 个 stopped Workspace，验证第 11 个
create 和第二个并发 start 都返回 409；随后启动主 Workspace、进入真实 code-server
数据面并停止，最终盘点 10 个 Workspace 均无专属容器、network 或 writer marker：

```bash
export WORKSPACE_RUNTIME_DATA_PLANE_E2E=1
export WORKSPACE_RUNTIME_STOPPED_INVENTORY_E2E=1
export WORKSPACE_RUNTIME_TRAINING_CORE_VENV_CACHE=/private/tmp/tenon-training-core-e2e-venv-cache
export DJANGO_SETTINGS_MODULE=Tenon.settings
export DEBUG=True
export SKIP_READY_DB_ACCESS=1
export PYTHONPATH=plugins/training-workspace/tests/e2e:${PYTHONPATH:-}

python3 -m pytest \
  plugins/training-workspace/tests/e2e/test_workspace_runtime_data_plane.py \
  -q --tb=short -s
```

该模式、故障恢复模式和 Codex 浏览器模式互斥。批量 repository provisioning 会按插件
宿主固定的 30 次/10 秒 egress 限额分批执行；测试不会提高或绕过生产安全上限。

## 启动测试编排

创建权限为 `0700` 的临时交接目录，然后在当前仓库运行：

```bash
export WORKSPACE_RUNTIME_DATA_PLANE_E2E=1
export WORKSPACE_RUNTIME_CREATE_START_E2E=1
export WORKSPACE_RUNTIME_CODEX_BROWSER_E2E=1
export WORKSPACE_RUNTIME_SCM_PROVIDER_ID=<已部署的SCM Provider插件ID>
export WORKSPACE_RUNTIME_BROWSER_HANDOFF_DIR=/private/tmp/sm-codex-browser-e2e
export WORKSPACE_RUNTIME_BROWSER_SCHEME=http
export WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST=localhost
export WORKSPACE_RUNTIME_BROWSER_PUBLIC_PORT=80

pytest -q \
  plugins/training-workspace/tests/e2e/test_workspace_runtime_data_plane.py \
  -s
```

HTTP 模式先校验稳定 localhost 入口只解析到 loopback；HTTPS 模式先校验证书 SAN、有效期、
密钥匹配和文件权限。浏览器阶段到达时，
测试以 `0600` 原子写入 `context.json`：

- `phase=gitea`：Codex 浏览器打开配置好的 Gitea 项目 URL；Panel launcher 自动完成一次性 SSO ticket/form POST，不出现用户 OAuth 同意页；
- `phase=ide`：Codex 浏览器进入真实 code-server，完成 Source Control/终端 Git 流程；
  上下文给出要求使用的提交信息。

测试不接受浏览器外部的完成标记：Gitea 阶段仅在 Nginx 观察到浏览器实际请求项目 URL
和 SSO exchange 后继续；IDE 阶段仅在 Runtime 工作区出现浏览器要求提交的信息后继续，并随后核对
Gitea 远端提交。不得修改 `context.json`、用 shell/HTTP 客户端制造 OAuth 回调或 Git 状态、
忽略 HTTPS 错误、改用 CDP、外部 Chrome、Computer Use 或独立 Playwright。
失败时保留 pytest 异常证据，测试自身负责精确清理本轮容器、网络、卷和 Runtime writer 标记。

## 生产 Docker 运行计划集成

以下用例直接执行 Agent 的生产 `DockerRuntimePlanCompiler` 所生成的受限 argv，
启动真实 code-server、等待容器 health check，并请求 `/healthz`。它只使用调用前已经
缓存的不可变镜像，不会拉取或构建任何镜像；Docker Desktop 未暴露 Linux cgroup v2
`memory.high` 时，仍由独立 Linux Agent E2E 覆盖该项内核写入。

```bash
export WORKSPACE_RUNTIME_DOCKER_INTEGRATION=1
export WORKSPACE_RUNTIME_TEST_IMAGE='nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10'
export WORKSPACE_RUNTIME_CODE_SERVER_TEST_IMAGE='<本机已缓存的code-server仓库>@sha256:<64位digest>'
export DJANGO_SETTINGS_MODULE=Tenon.settings
export DEBUG=True
export SKIP_READY_DB_ACCESS=1

python3 -m pytest -q \
  plugins/training-workspace/tests/runtime/test_agent_docker_integration.py -rs
```

未设置带 digest 的 `WORKSPACE_RUNTIME_CODE_SERVER_TEST_IMAGE` 时，该生产编译器用例
会明确跳过，不得把跳过视为通过。

已配置 HTTPS 的部署入口使用同一命令，但替换为：

```bash
export WORKSPACE_RUNTIME_BROWSER_SCHEME=https
export WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST=workspace-e2e.example.test
export WORKSPACE_RUNTIME_BROWSER_WORKSPACE_BASE_HOST=workspaces-e2e.example.test
export WORKSPACE_RUNTIME_BROWSER_TLS_CERTIFICATE_FILE=/secure/path/fullchain.pem
export WORKSPACE_RUNTIME_BROWSER_TLS_PRIVATE_KEY_FILE=/secure/path/private-key.pem
```

## 独立工作区环境预览 API 验收（本地种子镜像）

设置 `WORKSPACE_RUNTIME_DATA_PLANE_E2E=1`、`WORKSPACE_RUNTIME_PREVIEW_E2E=1`、
`WORKSPACE_RUNTIME_BROWSER_SCHEME=http`、`WORKSPACE_RUNTIME_BROWSER_PUBLIC_HOST=localhost`、
`WORKSPACE_RUNTIME_SCM_PROVIDER_ID=scm-gitea` 后运行同一个
`test_workspace_runtime_data_plane.py`。准备当前 Gateway、Agent 和 ARM64/x86_64
工作区镜像，提供相应镜像变量以及与 Panel 镜像兼容、由受控依赖链安装的训练插件 venv 缓存。
此模式与普通浏览器、故障恢复、stopped 盘点模式互斥。

预览模式绑定随机物理本机端口、保持产品的逻辑 Host 校验。**便携 Docker Desktop**
未取得可传播 ext4 硬配额证明时，测试必须通过真实 Panel HTTP JWT、Worker 和 Runtime
控制面验证拒绝启动、持久化错误、清理和 IDE 票据拒绝，不得通过伪造硬配额证明启动。
在配置了真实可强制执行硬配额并成功通过 Agent preflight 的 Linux 测试宿主上，
使用 production Agent 执行完整 Gateway session POST（遵循 303 Location）、code-server HTML
和显式停止/卷删除路径。每次使用新的合成测试管理员和独立 Runtime、网络、卷；
不复用正在运行的用户工作区，不会连接便携测试中的 IDE egress 网络。测试种子将
本地不可变镜像摘要登记为受信任的隔离测试 artifact，它不证明真实 builder 漏洞扫描已通过。
该模式是 CLI/API 验收，不能替代正式 HTTPS 浏览器与多架构硬件验收。异常会传播为 pytest
失败，测试只清理本次命名空间中的容器、网络和卷。
