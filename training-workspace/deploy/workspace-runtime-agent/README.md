# Workspace Runtime Agent 远程主机部署

该目录用于在管理员选定的专用主机、节点组成员或固定节点上运行中性的
Workspace Runtime Agent。Agent 只向 Panel Nginx 的 `8443` mTLS TCP 入口建立
出站反向隧道；不公开 code-server 端口，也不把 IDE、终端、Git 或文件数据交给
Django 转发。

## 1. 主机前置条件

- Linux、Docker Engine、cgroup v2 和 `io` controller；
- 一个可写、持久化的 Linux 本地目录。宿主可以使用 ext4、XFS、Btrfs、F2FS 或
  其他 Linux 本地文件系统，无需 project quota、特殊格式化参数或独立分区；
- 主机可解析 Panel 域名并出站访问 `443`（enrollment）和 `8443`（mTLS 控制隧道）；
- 防火墙不开放 code-server 容器端口；Agent 使用 host network 只是为了访问宿主
  `127.0.0.1` 上的随机 IDE 端口，Agent 本身不监听公网端口；
- Agent 与 code-server 镜像由管理员固定到 `@sha256:` digest。

当前 `node_local` 后端固定使用 Docker 默认命名卷，只适用于
`trusted_single_tenant`。它不提供宿主级字节/inode 硬隔离；部署预检会无条件拒绝
`hostile_multi_tenant`。需要恶意多租户时必须选择另行实现并通过硬配额验收的存储
后端，不能通过修改本目录配置绕过。

## 2. 管理员签发 enrollment

在 Panel 的“系统管理 -> Workspace Runtime”中先创建 Host，设置架构、容量、
存储模式和所属 Pool，再执行“生成注册文件”。下载/保存的一次性 JSON 仅用于本次
注册，默认 10 分钟过期。普通用户不能指定任意 Host 或节点 UUID。

## 3. 在 Runtime 主机生成本机私钥并注册

先准备路径；不要把一次性 JSON 放进 enrollment 输出目录：

```bash
install -d -m 0700 /etc/tenon/workspace-runtime-agent
install -d -m 0700 /srv/tenon/workspace-runtime
```

设置固定 Agent 镜像及文件位置：

```bash
export WORKSPACE_RUNTIME_AGENT_IMAGE='registry.example.com/tenon/workspace-runtime-agent@sha256:<64-hex>'
export PANEL_URL='https://panel.example.com'
export ENROLLMENT_JSON='/root/runtime-host-enrollment.json'
export ENROLLMENT_DIR='/etc/tenon/workspace-runtime-agent/enrollment-v1'
export DATA_ROOT='/srv/tenon/workspace-runtime'
export WORKSPACE_RUNTIME_IPC_VOLUME_NAME='tenon_workspace_runtime_ipc'
export PANEL_CA_FILE='/root/panel-ca.pem'
```

Agent 私钥在本机容器内生成并以 `0600` 写入输出目录，不会发送给 Panel：

```bash
docker run --rm \
  --network host \
  --user 0:0 \
  --read-only \
  --security-opt no-new-privileges:true \
  --cap-drop ALL \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$DATA_ROOT:$DATA_ROOT" \
  -v "$(dirname "$ENROLLMENT_JSON"):/run/enrollment:ro" \
  -v "$(dirname "$ENROLLMENT_DIR"):$(dirname "$ENROLLMENT_DIR")" \
  -v "$PANEL_CA_FILE:/run/panel-ca.pem:ro" \
  "$WORKSPACE_RUNTIME_AGENT_IMAGE" \
  python -m workspace_runtime_agent.enrollment \
    --panel-url "$PANEL_URL" \
    --panel-ca-file /run/panel-ca.pem \
    --enrollment-file "/run/enrollment/$(basename "$ENROLLMENT_JSON")" \
    --agent-digest "${WORKSPACE_RUNTIME_AGENT_IMAGE##*@}" \
    --agent-version 1.0.0 \
    --data-root "$DATA_ROOT" \
    --output-dir "$ENROLLMENT_DIR"
```

如果 Panel 使用公开受信 CA，可省略 `PANEL_CA_FILE` 挂载和
`--panel-ca-file`；不能关闭证书或主机名校验。注册成功后立即安全删除一次性 JSON。

## 4. 预检并启动

以 `runtime-agent.env.example` 为模板创建权限为 `0600` 的
`runtime-agent.env`，并安装 Panel 管理员发布的只读 `image-catalog.json`。启动前：

```bash
python3 preflight.py --deployment-env ./runtime-agent.env
docker compose --env-file ./runtime-agent.env -f docker-compose.yml config --quiet
docker compose --env-file ./runtime-agent.env -f docker-compose.yml up -d
docker compose --env-file ./runtime-agent.env -f docker-compose.yml ps
```

预检会拒绝 mutable image、镜像/enrollment digest 不一致、过宽私钥权限、符号
链接、缺失宿主目录、可变 code-server 镜像和 `hostile_multi_tenant`。它还会在唯一
数据根内运行一次小型行为 canary，验证 Docker 默认 `local` 命名卷标签、固定目录
初始化、跨容器读写、只读用量采集、停止后重挂载、writer 漂移回收和 UUID 精确清理。
canary 不写爆宿主文件系统，也不把应用层逻辑额度描述为容器内硬错误。长期 Agent
容器只挂载 Docker socket、该数据根、仅承载 Unix Socket 的 Docker IPC 管理卷、
CA、客户端证书和本机私钥，没有 `SYS_ADMIN`；子 Runtime 只读挂载自身
Workspace/epoch 子目录，不开放额外 TCP 端口。该管理卷不保存 Workspace 业务数据；
初始化、扫描、导出和恢复由无网络、只读 root、最小 capability 的短生命周期容器
执行。因此拥有 Docker 访问权的部署用户运行预检时不依赖宿主 sudo 或 root shell。

## 5. Linux 资源隔离验收

`preflight.py` 会读取真实 Linux 内核、`/proc/self/mountinfo` 和 Docker Server：所有
Runtime Host 都必须是 Linux、Docker/cgroup v2 并具备 `cpu`、`memory`、`pids`
controller。文件系统名称和挂载选项仅用于诊断输出，不作为允许列表；能否使用由
上述真实行为 canary 决定。命令行没有跳过或 capability-file 覆盖选项。

R40-R45 验收必须使用两套专用、正在运行且允许被破坏的 Workspace。管理员在批准的
维护窗口内创建权限不宽于 `0600` 的预算文件，例如：

```json
{
  "schema_version": 1,
  "maintenance_window_id": "11111111-1111-4111-8111-111111111111",
  "workspace_ids": [
    "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333"
  ],
  "duration_seconds": 30,
  "sample_interval_ms": 250,
  "host_latency_budget_ms": 500,
  "peer_latency_budget_ms": 500,
  "io_throughput_tolerance_percent": 25,
  "io_iops_tolerance_percent": 25,
  "maximum_written_bytes": 2147483648,
  "maximum_memory_probe_bytes": 3221225472,
  "egress_throughput_tolerance_percent": 25,
  "maximum_egress_bytes": 268435456,
  "allowed_egress_probe_url": "https://egress-allow.example.test/upload",
  "denied_egress_probes": [
    {
      "category": "private_control_plane",
      "url": "https://169.254.169.254/latest/meta-data/"
    },
    {
      "category": "lateral_scan",
      "url": "https://10.0.0.1/"
    },
    {
      "category": "mining_pool",
      "url": "https://mining-deny.example.test/"
    }
  ],
  "destructive_tests_acknowledged": true
}
```

示例域名必须替换为维护窗口内受控、可审计且证书受 Runtime 信任的专用 HTTPS
上传探针。该端点必须消费完整 POST body 后才返回 2xx，且明确允许最多
`maximum_egress_bytes` 的一次性测试流量；不得使用生产业务端点。先只生成机器可读执行
计划；该命令会重新检查真实 Runtime、egress proxy 和 internal network，并拒绝
privileged、可写 root、缺少 cap-drop/no-new-privileges、无限 CPU/内存/PIDs/IO 或
egress BPS/连接数的目标。R45 还会先验证按实际 BPS 和时长计算的上传量不超过管理员
预算，并把连接洪泛限制为最多 256 条：

```bash
python3 resource_acceptance.py \
  --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json
```

输出 `ready_for_execution` 只表示前置条件满足，R40-R45 仍为
`pending_execution`。当前执行器支持以下真实、有界检查，并在每次运行前重新执行全部
Host/Runtime 预检：

```bash
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R40
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R41
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R42
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R43
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R44
python3 resource_acceptance_executor.py --deployment-env ./runtime-agent.env \
  --budget-file ./resource-acceptance-budget.json --check R45
```

- R40 在目标 Workspace 内运行无 shell 的有界 CPU workload，要求真实 cgroup v2
  `cpu.stat` throttling 计数增长，同时 Host 和第二 Workspace 延迟不超过预算；
- R41 先核对实际 `memory.high`、`memory.max` 和 `memory.swap.max=0` 与 Docker 计划
  完全一致，再由低内存 controller 启动最多为 `memory.max + 25%` 的有界分配子进程；
  只接受目标 cgroup 的 `high/max/oom/oom_kill` 同时增长和子进程 `SIGKILL`，并要求
  Host、目标 Runtime 与 peer 继续响应。若内核限制失效，子进程达到
  `maximum_memory_probe_bytes` 后主动失败，不继续消耗宿主。Linux 的 `memory.high`
  只负责回收与节流，不会主动触发 OOM；因此 R41 应使用独立的维护验收资源类，令
  `memory.high` 接近但仍严格小于 `memory.max`，以便有界探针在窗口内同时验证 soft
  throttle 和 hard OOM boundary。不得把远低于 max 时的持续节流或 controller 超时
  当作 OOM 通过；
- R42 要求子进程创建被 `pids.max` 以 `EAGAIN` 拒绝、`pids.events:max` 增长、
  已创建子进程全部清理，且两个 Runtime 继续响应；
- R44 使用同步写入分别测量 BPS/IOPS，要求测量值落入管理员容差、第二 Workspace
  延迟不超预算，并在 finally 精确删除测试文件；R41 marker 与 R44 文件在 workload
  前都必须不存在，发现旧证据时拒绝执行且不代替管理员删除；
- R43 资源执行器只验证目标 Runtime 的 `/workspace` 是无 driver options 的 Docker
  `local` 命名卷，并在 `project`、`home`、code-server user-data 与终端 state 中执行
  maintenance UUID 范围内的有界写入；要求 sentinel 未变、target/peer 仍存活且专属
  目录被精确删除。报告固定声明 `hard_quota_claimed=false`，不尝试写爆宿主文件系统；
- R45 从目标 Runtime 经受管 `sm-egress-proxy` 上传有界 body 并测量实际 BPS；随后
  对私有控制面、横向扫描和挖矿池三类管理员目标分别要求 `403`，占满精确连接预算后
  额外连接也必须返回 `403`，已占连接必须全部清理，目标 Runtime、peer 和 proxy
  继续存活。

R43 是组合发布门禁，资源执行器的 `passed` 只代表 `scope=runtime_named_volume_behavior`，
不能单独视为完整 R43 通过。还必须运行以下控制面测试，验证 Agent 在启动前上报用量、
create/start/resize/snapshot 在账本不可用、用量过期或超限时 fail closed，失败路径释放
Reservation，停止/删除和重复 release 幂等，超限治理及 reconcile 最终收敛：

```bash
DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
python3 -m pytest -q \
  tests/workspace_runtime/test_agent_runtime.py \
  plugins/training-core/tests/test_v3_storage_accounting.py \
  plugins/training-workspace/tests/test_storage_accounting_contract.py \
  plugins/training-workspace/tests/test_storage_governance.py \
  plugins/training-workspace/tests/test_v3_access.py \
  plugins/training-workspace/tests/test_v3_lifecycle.py \
  plugins/training-workspace/tests/test_v3_runtime_events.py \
  plugins/training-workspace/tests/test_v3_snapshot_credentials.py \
  plugins/training-workspace/tests/security/test_code_snapshot_upload_security.py
```

最后在目标 Linux Host 使用全新 Workspace UUID 和专属数据根运行真实命名卷 E2E；脚本
会主动写过 16 MiB/128 inode 的逻辑额度并要求写入成功，再核对超限用量、管理员扩容、
writer drift reconcile、RecoveryPoint/migration/restore、默认 named volume、无 host bind
和最终零残留。成功时只输出一行 JSON，且其中必须同时为
`logical_over_limit_write_observed=true`、`hard_quota_claimed=false` 和
`cleanup_verified=true`：

```bash
WORKSPACE_RUNTIME_VOLUME_E2E_IMAGE='registry.example.com/runtime-agent@sha256:<64-hex>' \
WORKSPACE_RUNTIME_VOLUME_E2E_DATA_ROOT='/srv/tenon/r43-<maintenance-uuid>' \
WORKSPACE_RUNTIME_VOLUME_E2E_WORKSPACE_ID='<new-workspace-uuid>' \
tests/e2e/workspace_runtime_named_volume_e2e.sh
```

R40-R45 在真实 Linux Host 上获得各自机器报告前仍不得标记通过。R43 的 Gitea/S3存储
跨服务账本由 Gitea foundation/backup E2E 和 storage-accounting 套件单独验收；不得把
S3存储 scanner quota 或周期项目核算描述为实时对象硬配额。

## 6. 轮换、排空与撤销

证书轮换使用新的 enrollment token 和新的空输出目录。先生成新凭据，预检后把
`WORKSPACE_RUNTIME_ENROLLMENT_DIR` 原子切到新目录并重建 Agent；Gateway 接受新证书
后撤销旧证书。主机维护前先在 Panel 排空 Host，确认没有活动 Lease 再停 Agent。
主机丢失或重装时使用 Panel 的“撤销 Host”，Gateway 会关闭旧隧道并拒绝旧证书；
不得复制旧 `agent.key` 到新机器冒充恢复。
