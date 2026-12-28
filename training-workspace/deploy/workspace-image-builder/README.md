# 独立工作区镜像构建服务

全局环境使用系统管理的受控构建和 SHA-256 摘要校验，不新增签名服务或签名私钥。此服务仅供已配置的 Panel Worker 调用，尚未配置时不能自动发布。原有签名镜像及工作区继续使用原安全机制。

## 部署前提

- 每种架构配置独立、隔离的原生 BuildKit 执行节点（优先 rootless；禁止挂载 Panel Docker socket、生产工作区、平台密钥或构建控制器的凭据）。BuildKit 控制连接启用 mTLS，并仅开放给构建控制器。
- 提供已验收、按 digest 锁定、具有 Tenon Runtime 入口与组件的基础镜像。每种架构和 code-server 版本分别列入 `builder.example.json` 的 `bases`。也可选配 `"base_repositories": {"arm64":"registry.example.internal:5000/tenon/ide-base"}`，用于发现并解析同一运维可信仓库中的 `<版本>-<架构>` 标签。第一次构建前解析为不可变 digest，检查架构与 Runtime 入口并冻结该 digest。管理员可手填版本，但未取得可信基础镜像的版本/架构会明确失败，禁止回退到任意上游 tag 或让管理员指定镜像源。
- 单独提供受管输出 OCI 仓库，使用 TLS，配置 BuildKit/registry 客户端只允许该仓库的 push；运行 Agent 只允许该仓库的 pull。不要与共享镜像或基础镜像混用。
- S3 按独立服务凭据授权证据桶中 `workspace/builds/*` 的写入，保留扫描报告、CycloneDX SBOM 和安装的软件版本清单。不要把这些凭据暴露给 Docker RUN。
- 为 DNS 名称 `workspace-builder` 签发受信任服务证书；使用至少 32 位随机 ASCII Bearer token。按宿主受管镜像准入文档配置 token 与 CA。Panel/Worker 与构建服务连接的是私有 control network；构建执行节点只连接受控包代理/镜像仓库等必要出口。
- BuildKit 执行节点默认使用 rootless overlayfs 写时复制快照器，并在目标内核和承载文件系统上实际验证多层构建；明确指定 overlayfs，禁止静默回退 native 全量复制。若当前平台不支持，先独立验证合适的写时复制承载文件系统或受控 FUSE 快照方案，不以扩大缓存配额、privileged 或开放宿主 Docker socket 代替。构建缓存保持独立限额及 GC 保留空间，构建完成和失败均须核实可回收量；无活跃构建且全部引用可回收时只回收独立构建缓存，不删除发布镜像、证据或工作区。
- Builder 自身使用一台独立主机或容器；构建状态目录和缓存独立配置磁盘配额（当前取证需暂存导出的镜像，预留至少最大解包镜像的 2 倍空间）。严禁未经引用审计清理镜像或证据。

## 构建控制器

在插件目录 `src/plugins/training/training-workspace/` 执行，提供各工具官方供应商的固定 digest 镜像：

```sh
docker build -f deploy/workspace-image-builder/Dockerfile \
  --build-arg DOCKER_CLI_IMAGE='docker:<version>-cli@sha256:<digest>' \
  --build-arg CRANE_IMAGE='gcr.io/go-containerregistry/crane:<version>@sha256:<digest>' \
  --build-arg TRIVY_IMAGE='aquasec/trivy:<version>@sha256:<digest>' \
  --build-arg PYTHON_IMAGE='python:<version>-slim@sha256:<digest>' \
  -t '<coordinator-repository>:<version>' .
```

在独立受控管理环境中用 Docker CLI（与部署使用同一绝对 `DOCKER_CONFIG` 路径）建立 remote driver 的构建实例，例如：

```sh
docker --config /run/config/docker buildx create --name workspace-amd64 \
  --driver remote --driver-opt cacert=/run/config/docker/pki/ca.pem,cert=/run/config/docker/pki/client.pem,key=/run/config/docker/pki/client-key.pem \
  tcp://buildkit-amd64:1234
```

每个实例必须对应预期原生架构。通过 `docker buildx inspect <name>` 核实 driver=remote 和可用架构。将 registry 会话的配置文件和 BuildKit 客户端证书安装到仅服务 UID 10001 可读的 Docker 配置目录，勿暴露给构建上下文。协调器启动时把 Docker CLI/Buildx 状态复制到仅该进程可写的私有 tmpfs（Buildx 仍需活动状态和锁），原始运维配置保持只读。设置 `compose.yml` 中各环境变量后使用独立 Compose 项目启动；只读配置、证书和 token 由服务 UID 读取。不公开映射任何宿主端口。
将系统公共根证书与实际私有 Registry、S3 和构建服务 CA 合并为只读 `WORKSPACE_BUILDER_CA_BUNDLE_FILE`，用于协调器和健康检查；远端 BuildKit 与 Runtime Agent 同样配置各自的信任链。禁止关闭 TLS 验证。

漏洞数据库缓存使用协调器独立的持久缓存卷。首次运行前可先从 Trivy 官方 OCI 仓库预热并校验当前数据库，受限网段要由运维确保数据库仍在允许更新时间内；下载失败、数据库不可用或扫描报告缺少操作系统包覆盖时构建失败，不允许用空报告或跳过 HIGH/CRITICAL 的方式启用镜像。

Panel 的宿主受管镜像策略参见项目 `docs/runtime-managed-image-admission.md`。还需在插件宿主 Secret 中注册同一个随机 token（namespace=`environment`, key=`builder`）；可信运维人员可在已加载插件的 Django 容器内执行：

```sh
python manage.py shell -c 'from pathlib import Path; from src.apps.plugin.core.port_adapters import SecretPortAdapter; from src.apps.plugin.ports.secrets import SecretWriteRequest; SecretPortAdapter().store(SecretWriteRequest(plugin_id="training-workspace", namespace="environment", key="builder", value=Path("/run/secrets/workspace_builder_token").read_text().strip()))'
```

不要把 token 放入命令行、构建脚本、浏览器、环境配方或日志。同一构建任务重复提交只接受同样的配方摘要；同架构重试保留已接受的基础镜像 digest。服务只暴露经过白名单化的阶段和 BuildKit 步骤完成日志，不返回自定义脚本或外部进程输出。

全新安装且系统没有已启用的旧签名产物时，运维必须在只读构建服务配置中指定 `runtime_profile`。其中必须包含 `runtime_defaults_json`（采用插件已有的严格 `validate_runtime_defaults` schema，包括实际 Panel HTTPS 地址、对应网络白名单、UID/GID、端口、权限和资源运行约束；不可猜测）、`config_schema_version:1`、`volume_schema_version:1`、`min_protocol_version:1`，以及真实已验证的 `min_gateway_version` / `min_agent_version`。该 profile 不在用户配方和构建上下文，服务按任务冻结并通过认证回执返回。已有可信旧发布时仍继承原运行参数，避免无意更改生产边界。

## 验收检查

Python 软件包在独立镜像级虚拟环境中安装。普通配方的 pip 仅用于构建阶段（镜像级虚拟环境运行时只读）；安装完成并执行构建脚本后，如果配方或依赖未要求 pip，则移除实际 pip 安装器及其 vendored 依赖。这样保留用户所选 Python 包，并避免将构建工具的漏洞带入最终运行镜像。需要持久 pip 的管理员可显式把 pip 添加到软件包列表，仍须通过完整镜像漏洞扫描；项目自身可管理独立可写 Python 环境。

离线 Python 构建可由运维在只读协调器配置中指定 `build_network: "none"`、绝对路径 `pip_wheelhouse` 和 `pip_wheelhouse_hashes`（文件名到 SHA-256 的映射），部署时将相应 wheelhouse 目录只读挂载至协调器。仅复制映射完全吻合的普通 .whl 文件，限制数量及体积并逐一验证 SHA-256；安装器使用只读本地 wheelhouse，不会回退至在线索引。该配置不可通过管理员编辑配方改变，缺失包或哈希错误直接构建失败。

1. 管理页版本目录应显示真实部署允许的架构与版本，无构建节点/基础镜像的架构为未验证。
2. 选择单架构，创建构建；确认实际镜像推送、清单摘要、平台和 Runtime 用户验证、完整报告与软件清单对象写入、宿主独立 TLS 回查准入。High/Critical 或扫描不可用时禁止进入成功状态。
3. 使用临时隔离工作区预览，确认实际 code-server 版本、软件包和启动脚本。不可使用真实用户卷、Git 或推理密钥。
4. 管理员确认应用，验证当前发布保留目标 digest，未选择/失败架构继承原产物，资源配置全局统一。
5. 验证旧运行中的会话不受影响，下一次启动采用新配置。不要在缺少相关架构的真实构建、扫描、拉取和运行能力时标记该架构已验收。

协调器的 Trivy 临时解包文件写入独立持久缓存卷内的 `TMPDIR=/var/cache/workspace-builder/tmp`，避免 128MiB 私有 tmpfs 在完整 IDE 二进制扫描时不足；缓存和状态须独立限额，禁止扩大可写根文件系统。

在线包安装只允许部署到无直接 LAN/Internet 路由的独立执行网桥（Docker internal + IPv4/IPv6 isolated gateway）。单独双网卡、非 root、无凭据的包 HTTPS CONNECT 代理仅绑定执行网桥内部 IP，提供精确厂商域名、443 端口、TLS SNI 验证与公开 DNS 地址固定连接；任何私有、混合或保留地址均拒绝。配置 `"build_network":"default","package_proxy":"http://<执行网桥代理IP>:3128"` 将无凭据的标准代理构建参数注入 RUN，禁止管理员配方指定代理 URL、私钥或凭证。扫描缓存每次实际扫描后独立验证 DB 更新时间及有效期，过期或缺失直接失败。

## 独立生产拓扑示例

`production.compose.example.yml` 是单机 Panel Local 的固定私有拓扑示例，不包含密钥。按现场地址池预检无冲突后，创建专用 internal/isolated execution、control、scanner 和后端网桥；执行网桥禁止 IPv6，只有包代理和扫描代理分别连接出口桥。Registry Proxy 在执行桥监听构建读写，在独立 host-access internal 桥监听只读账户，后端没有公开端口。Docker 宿主只设置精确 Registry 域名和该域名:端口的 CA（`host-trust.example.sh`，移除用 `host-trust-remove.example.sh`）；TrueNAS 使用受支持的 POSTINIT 脚本持久化，禁止全局 insecure registry、全局 CA 或 Docker daemon 重启。正式安装前以实际宿主 Docker 只读凭据进行不可变摘要拉取验证。

独立配置目录由 root 持有，Runner、协调器、证据服务分别使用其实际非 root UID；镜像全部按摘要固定。生产示例要求 `ROOT`、`BUILDKIT_IMAGE`、`BUILDER_IMAGE`、`PROXY_IMAGE`、`REGISTRY_IMAGE`、`NGINX_IMAGE`、`EVIDENCE_IMAGE` 等环境变量。Registry 控制写与宿主读使用不同凭据；S3 证据专用实例只经 TLS 代理开放 `/resource-releases/workspace/builds/` 的 GET/HEAD/PUT，禁止其他桶/管理/删除。扫描代理仅供协调器访问官方 Trivy DB 镜像仓库，RUN 无扫描代理路径。Builder state、Trivy cache、BuildKit cache、Registry 和 S3 分别独立限额，限额耗尽明确失败。启动顺序：专用存储和代理 → Native mTLS BuildKit → 导入既有可信基础镜像摘要、初始化证据桶 → 远端 buildx 配置 → 协调器健康/目录 → 实际构建、扫描报告和宿主摘要拉取 → 授权 Panel/Worker 和 Agent。未验证架构不得列入生产目录。

生产示例使用预热数据库模式：仅当官方 OCI layer 摘要、解包后的数据库/metadata SHA-256 与运维记录一致，且 metadata 未过期时才允许实际扫描；缺失、篡改或过期直接失败。运维通过独立 scanner-only 代理运行 `db-refresh.example.sh`，每小时检查，当前有效期剩余 8 小时以内才抓取官方 Trivy DB 的固定 manifest/layer 并重新校验。若构建任务仍在运行则延迟提升；只有协调器无活动任务并停止时才原子替换已完整验证的 DB，保留上一代用于回滚。此模式不是跳过漏洞检查；镜像仍必须真实扫描且零 HIGH/CRITICAL 才能成功。
