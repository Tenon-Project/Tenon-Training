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

默认 `node_local` 后端使用 Docker 命名卷，只适用于 `trusted_single_tenant`；它不提供
宿主级字节/inode 硬隔离。全局环境的磁盘容量变更不能在该后端假装已经强制执行。
专用 Linux 主机可以明确选择 `loop_ext4`，通过真实 ext4 容量、inode、ENOSPC 和 Docker
挂载传播自检后才报告硬配额能力；详见下文。不得直接切换已有命名卷的数据根。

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

默认命名卷预检会拒绝 mutable image、镜像/enrollment digest 不一致、过宽私钥权限、符号
链接、缺失宿主目录、可变 code-server 镜像和 `hostile_multi_tenant`。它还会在唯一
数据根内运行一次小型行为 canary，验证 Docker 默认 `local` 命名卷标签、固定目录
初始化、跨容器读写、只读用量采集、停止后重挂载、writer 漂移回收和 UUID 精确清理。
canary 不写爆宿主文件系统，也不把应用层逻辑额度描述为容器内硬错误。长期 Agent
容器只挂载 Docker socket、该数据根、仅承载 Unix Socket 的 Docker IPC 管理卷、
CA、客户端证书和本机私钥，没有 `SYS_ADMIN`；子 Runtime 只读挂载自身
Workspace/epoch 子目录，不开放额外 TCP 端口。该管理卷不保存 Workspace 业务数据；
初始化、扫描、导出和恢复由无网络、只读 root、最小 capability 的短生命周期容器
执行。因此拥有 Docker 访问权的部署用户运行预检时不依赖宿主 sudo 或 root shell。

### 可选：专用 Linux 硬磁盘容量后端

新建 loop ext4 卷使用稀疏镜像。文件长度表示容量上限，实际磁盘占用包括 ext4 元数据和写入的数据块。可写挂载启用 discard，回收效果取决于底层文件系统和 loop 设备。已有厚制备镜像不会自动打洞。部署时须监控宿主可用空间，薄制备不保证所有卷能同时写满。

1. 使用固定摘要的最新 Agent 作为 `python/workspace_runtime_agent/Dockerfile.loop-ext4`
   的 `AGENT_BASE_IMAGE` 构建参数，构建并发布独立的带 e2fsprogs/util-linux 工具镜像。
   默认命名卷镜像不安装这些工具。
2. 在专用 Linux 主机准备 **同一个绝对路径、可共享传播 (`rshared`) 的专用持久化数据根**。
   不要对 `/`、整个 Docker 数据根或非专用挂载点改变传播属性。必须具备真实 loop control
   设备、ext4、cgroup v2 和足够的临时复制空间；该后端仅支持 `node_local`。
3. 用该不可变 Agent 镜像和 `WORKSPACE_RUNTIME_VOLUME_BACKEND=loop_ext4` 重新完成
   Runtime Host 注册（仅 `node_local`）。注册容器需要 Docker socket、数据根 `rshared`
   bind、`/dev/loop-control`、`b 7:* rwm` 以及 `SYS_ADMIN`、`MKNOD`、`DAC_READ_SEARCH`、
   `CHOWN`、`DAC_OVERRIDE`、`FOWNER` 能力，而业务 Workspace 容器仍不添加这些能力。
   设置 `WORKSPACE_RUNTIME_AGENT_IMAGE` 环境变量为同一固定摘要供真实挂载自检使用。
   注册与启动都会建立独立小型 ext4 探针、验证 FS 容量/inode、新建 Docker 子容器能看到
   探针文件，并实际写至 `ENOSPC`；失败时拒绝报告硬配额或启动。
4. 在 deployment env 设 `WORKSPACE_RUNTIME_VOLUME_BACKEND=loop_ext4`，先运行
   `preflight.py`，再使用 `docker-compose.yml` **及** `loop-ext4.compose.yml`。现有命名卷
   仍只能通过显式离线迁移转换，而不是让 Agent 创建空的新卷。独立硬后端镜像必须重新
   走正常 Agent 发布、扫描及主机身份校验；登记、硬件及挂载传播验收不可跳过。

### 可选：原生 ZFS Dataset 硬磁盘容量后端（推荐 ZFS 主机）

`zfs_dataset` 不创建 loop 镜像或 ZVOL。可信 Linux 宿主上的独立 Python helper
直接管理专用 ZFS filesystem Dataset；Agent 只访问受保护的本地 Unix socket，
Workspace/IDE 容器没有 ZFS CLI、/dev/zfs、helper socket 或额外挂载能力。
每个物理卷名称固定为专用父数据集下 `ws-<volume UUID>`，本地
`org.tenon:workspace-id`、`org.tenon:volume-id` 与初始化标记严格绑定。
外来属性、挂载、快照或子数据集导致操作失败；不递归、不强制销毁。

* 默认仍为 `named`；切换必须先备份、停写、显式迁移旧卷并确认数据完整，
  不能用修改环境变量的方式接管旧数据。
* 每卷使用 `refquota` 限制容量，`refreservation=none`。历史等额预留在身份、挂载与依赖校验通过后的下次可写挂载或调整容量时解除。
  禁用压缩和 dedup、固定 copies=1 避免物理计费和逻辑文件大小差距被放大。
  原生限额按 ZFS referenced 空间执行，不是文件逻辑字节的严格等价；元数据
  会占空间，触发 EDQUOT 时 reported referenced 可略超 refquota。
  Agent 分别报告文件逻辑用量和 ZFS referenced 用量，helper 同时提供
  ZFS logicalreferenced。稀疏文件与 inode 数量没有原生硬 inode 配额；
  仅支持经过验收的 `trusted_single_tenant` + `node_local`，不作为 hostile 多租户后端。
* 先创建 **空且明确专供此 Agent**、不挂载的父 Dataset，设置
  `mountpoint=none`、`canmount=off`、本地 `org.tenon:workspace-root=1`；
  总额度按生产容量计算，不给任何现有生产 Dataset 增加标记或改变属性。
  TrueNAS 池 altroot（例如 /mnt）由 helper 探测并转换为原始属性；
  实际 zfs mountpoint 和宿主挂载路径仍必须精确匹配。
* 部署 root-owned、不可由 Workspace 写入的 helper Python 源和依赖（Python >=3.11）。
  参考 `tenon-workspace-zfs-helper.service.example` 及独立 root-owned
  环境文件中 `TENON_ZFS_PARENT`、`TENON_ZFS_DATA_ROOT`。helper 必须在
  宿主挂载命名空间中运行并建立 root:root 0600 socket（父目录 0700）。
  TrueNAS 应使用平台支持的持久化启动方式或经批准的系统服务，
  先确保 helper 就绪，再启动/预检 Agent；不能把生产 Docker daemon/socket
  或 ZFS 设备交给 Workspace 容器。
* 使用 `zfs-dataset.compose.yml`，设置 `WORKSPACE_RUNTIME_VOLUME_BACKEND=zfs_dataset`
  与 `WORKSPACE_RUNTIME_ZFS_SOCKET_DIR_HOST_PATH`（例如 /run/tenon-workspace-zfs），
  同一个绝对数据根必须对宿主与 Agent 可见、挂载可传播。
  ZFS Agent 启动/登记会真实创建小型临时 Dataset、检查非 root Docker sibling
  能访问并写至 ENOSPC/EDQUOT、完全清理后才报告硬磁盘配额能力。
* 降额必须停止原 writer，使用新鲜 referenced 测量；达到或超过目标时保留旧配额
  和数据、进入受限恢复。降额先降低 reservation 后降低 quota；增额先 quota
  后 reservation，持久化 journal 在异常时恢复旧额度或确认已提交额度。
  native ZFS 降额为同一 Dataset 原位修改属性，无需复制数据；只有恢复归档等
  替换操作使用独立候选 Dataset 和 durable journal，内容成功验证并卸载后才切换。
  不自动删除旧命名卷或外部快照。

#### 旧命名卷离线迁移（不自动删除源）

此工具只供有维护窗口权限的管理员执行。首先停止相关主机的旧 Agent 及所有工作区
容器，核实面板已停止，保存 Panel 数据库、Agent 数据根和命名卷的独立备份。确保
注册转换后 Agent 时保留原 Host/placement 身份和同一逻辑卷位置；如部署无法保留该
绑定，先解决放置迁移，不要手动修改数据库或使用另一节点接管本地卷。

用专用可信 Linux 主机的已登记硬后端镜像，在与上述硬后端相同的 Docker socket、
`rshared`、loop 设备和能力条件下，执行：

```bash
python3 -m workspace_runtime_agent.offline_volume_conversion prepare \
  --data-root "$DATA_ROOT" --agent-image "$WORKSPACE_RUNTIME_AGENT_IMAGE" --confirm-offline
# 检查每个工作区输出 switched，并保留源命名卷和日志。
python3 -m workspace_runtime_agent.offline_volume_conversion finalize \
  --data-root "$DATA_ROOT" --agent-image "$WORKSPACE_RUNTIME_AGENT_IMAGE" --confirm-offline
```

`prepare` 验证源 Docker volume 身份、无容器引用和无 writer，以只读挂载将数据复制至
独立 ext4 候选。逐项核验文件内容 SHA-256、权限、所有者、mtime、符号与硬链接并
持久记录候选镜像摘要，再原子切换物理卷记录；逻辑工作区 ID 和卷引用不变。
所有源命名卷保持原样。`prepare` 中断可按日志重试；未验证候选不得切换，无法确认
的临时卷保留供人工诊断。迁移尚未 `finalize` 前，新 Agent 拒绝运行，避免在候选卷
产生用户写入。若检查失败，可在仍离线且未 finalize 时执行相同参数的 `rollback`，
恢复原物理记录并保留候选副本；一旦 finalize，不再允许覆盖可能已经产生的新写入。
工具不会自动删除任何旧命名卷。应按实际数据量预留旧卷、候选卷及镜像校验所需空间
和时间；单个复制操作超时（120 秒）保留源并报告失败，不可视为迁移成功。

`loop_ext4` 及离线迁移需要在目标 Linux 主机验证稀疏文件、实际挂载传播、容器内写入上限及删除后的空间回收。
卷容量上限之和可以超过宿主可用空间，应监控底层存储余量。已有厚制备镜像不会因升级自动缩小。

### 自动构建镜像仓库

若全局环境管理启用受控构建，将 `WORKSPACE_RUNTIME_MANAGED_IMAGE_REPOSITORY` 设置为
部署管理的固定 OCI 仓库名称（例如 `registry.example.com/tenon/ide`，无 tag、协议或
任意 URL）。Agent 仅向该仓库按受信控制面准入的固定 SHA-256 拉取镜像；留空时继续
只允许原有静态镜像目录，不会把未知镜像解释为其他来源。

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

### Panel 重启后的真实硬配额能力恢复（运维注意事项）

生产验收中，Panel 单独重启且停机超过主机探针有效期后，静态 bootstrap
会保守地重置硬配额能力为 false；Gateway 仍可能持有旧 mTLS 会话探针，
此时 heartbeat 因旧能力报告已超过 90 秒而返回 409，不能伪造能力或直接
修改数据库。保持相关 Pool draining，确认该主机无 active/acquiring/revoking
租约、运行中/启动中工作区或维护写入；经维护授权仅重启该 Workspace Agent
（不重启 Gateway、训练节点或其他业务）。Agent 原生启动探针完成后应报告
新的 mTLS challenge、真实后端/计费指标与硬配额能力，且后续 heartbeat
持续续期。确认健康和探针数据清理后才恢复接纳。

后续可靠性改进：在 Gateway 的 `host_heartbeat_loop`（runtime gateway
`main.py`）收到明确的 stale-capability 拒绝时，针对该 mTLS host session
安全触发重连至 Agent（`client.py` 新 challenge/report；必要时由 Agent
本地重新探针）；严格区分 stale-proof 与其他 409/网络错误并限速重试。
Panel 的 `runtime_control/heartbeat.py` 保留新报告时效、身份和 challenge
校验，不放宽可信证据或从静态配置生成 hard=true。


### Optional safe cold-image preparation (protocol v1)

The feature is disabled by default. Deploy the Gateway and Panel with the new
code first. Upgrade eligible Runtime Agents, then set
`WORKSPACE_RUNTIME_IMAGE_PREPARATION_V1=1` on those Agents and reconnect them.
Verify that the Gateway reports successful preparation for the exact admitted
digest. Only then set `RUNTIME_SAFE_IMAGE_PREPARATION_ENABLED=1` for the
Panel/worker. The Runtime pool must also set `pre_pull_images=true`.
For rollback set the Panel flag to 0 first, drain starts and pending warmups,
set the Agent flag to 0, and only then roll back the Gateway/Agent as necessary.

Both flags default to 0. A new Agent with its flag off sends the legacy hello
without an additional field, and old Agents can connect to a new Gateway.
The new Gateway refuses an image-preparation request for a session that did
not advertise the feature; it sends no unsupported command and keeps the
tunnel alive. Do not enable the Panel feature in a pool with unupgraded or
opted-out Agents; unavailable preparation waits without allocating an actual
RuntimeLease. An Agent with its capability enabled requires a new Gateway.

The Panel verifies placement and release admission and asks the exact
authenticated Host to inspect its trusted digest/architecture. Each Host has
at most one active cache-only pull (600 seconds), deduplicated by digest;
unknown and incorrectly bound images are denied. Workspace starts retain the
original operation and fence and retry preparation before allocating an
actual lease; environment previews retry the same pending record on the next
scan. No user volume is accessed during cache preparation. Agent startup
rechecks the exact cached digest before initialization, and container creates
use `--pull=never` for prewarmed starts. If the cache was evicted before the
final precheck the start is rejected before volume initialization; a new
start can warm it again. A privileged Docker administrator forcing image
deletion after that check and before container creation remains a race:
there is no implicit pull, and failed startup is cleaned up without deleting
existing user data. The image may disappear after the check; the cache is
not pinned and this is not a guarantee against external privileged pruning.

Workspaces display the real preparation phase, not fake percentages. The
normal UI deadline is not increased globally; current owned start operations
receiving a verified pending marker have a bounded 720-second UI window.
The Agent performs a bounded pull, without allocating GPU or changing any
user/project files. A timed-out or canceled operation cannot turn into a
late start even if an already-authorized shared cache pull finishes.

### ZFS 工作区临时目录与安全生命周期

Linux 5.12+ 的原生 ZFS 工作区、环境预览默认把现有硬配额 Dataset 内 HOME/.tenon-tools/tmp 的独占目录绑定至容器 /tmp。仅原受信宿主 ZFS helper 使用 open_tree / mount_setattr / move_mount：从经 writer fence 验证的目录 FD 克隆，在挂载前原子设置 nosuid,nodev,noexec，绑定到 root-only control/runtime-tmp/<workspace-id>，不增加任何容器权限、可用磁盘或内存额度。Agent 验证传播后的 mountinfo、Dataset 与 inode；仅将该路径传给 Docker，镜像入口再次确认实际 /tmp 的挂载限制及同一 UID/inode。

helper 为每个活动绑定保存 root-only 0600 的 mount ID、device/inode、Dataset/volume/writer 证明。停止、失败恢复及 Agent 重启时先拒绝任何仍活跃或外来的 Dataset mount（包含容器 /tmp），再按精确绑定证明正常解除宿主临时 alias，最后解除 Dataset；用户重命名原临时子目录不会导致误删文件。未知、堆叠或不匹配的 mount/receipt 始终 fail closed，不进行强制、惰性 unmount 或删除用户文件。

此功能要求同步部署宿主 ZFS helper 和 Runtime Agent，不能只换 IDE 镜像；不支持对应内核 syscall 时记录安全 tmpfs fallback，传统 Docker named-volume 和 loop_ext4 后端保留原安全 tmpfs，同时继续使用用户工具的配额内 TMPDIR 默认路径。存储恢复不初始化或绑定该用户工具目录。
