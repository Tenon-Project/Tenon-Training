# Tenon code-server Runtime Image

本镜像以固定 digest 的 `ghcr.io/coder/code-server:4.150.0` 提取 code-server，并在固定 digest 的 Wolfi 运行时中安装最小 Git/SSH/Python 依赖。构建阶段会删除上游 `sudo`、`fixuid`、免密 sudo、非必要 npm 扩展和所有 setuid/setgid 位，并固定替换已知存在 High/Critical 的 Node 依赖。升级时必须同时传入管理员验证过的平台 digest；Node.js 固定至供应商 PGP 签名校验和确认的 24.24.0，tar、undici、ws、zod 以 npm SHA-512 完整性固定。构建仅从已固定的 code-server 上游阶段提取 Debian GNU tar 与 libnss-wrapper 1.1.16-1，记录包版本和文件校验和，并以非 root 用户验证 Wolfi libc 下的 UID/GID 映射。构建执行原生模块、sandbox schema、tar/HTTP/WebSocket 兼容性检查；Git LFS 保留。LoongArch 构建必须显式提供对应架构的上游和运行时镜像，以及已独立验证的 `CODE_SERVER_NODE_ARCHIVE_URL`、`CODE_SERVER_NODE_ARCHIVE_SHA256`、`CODE_SERVER_NODE_ARCHIVE_MEMBER`：

```bash
docker build \
  --build-arg CODE_SERVER_BASE_IMAGE='ghcr.io/coder/code-server@sha256:<approved-digest>' \
  --build-arg CODE_SERVER_RUNTIME_BASE_IMAGE='cgr.dev/chainguard/wolfi-base@sha256:<approved-digest>' \
  -f src/plugins/training/training-workspace/deploy/code-server/Dockerfile \
  -t registry.internal/tenon/code-server:<release> .
```

Runtime 固定以 `coder` 用户运行，并要求容器 root filesystem 为只读。以下目录必须由 Workspace Agent 显式提供可写挂载：

- `/workspace/project`
- `/workspace/home`
- `/workspace/code-server/config`
- `/workspace/code-server/user-data`
- `/workspace/code-server/extensions`
- `/workspace/runtime`（建议 `tmpfs`）
- `/tmp`（ZFS 后端支持 Linux 5.12+ 受限挂载时绑定同一工作区 HOME 内的私有临时目录；其他后端保留独立、限额 `tmpfs`）
- `/var/cache/tenon-build`（普通工作区和环境预览容器的私有构建缓存）

普通工作区和环境预览的 ZFS 后端在已验证的原硬配额 HOME 内使用 .tenon-tools/tmp 作为 /tmp；现有受信宿主 ZFS helper 在容器启动前固定目录句柄、原子设置 nosuid/nodev/noexec，然后提供只限该子目录的绑定。容器始终非 root、cap-drop ALL、只读根文件系统、no-new-privileges；启动时复核实际 mountinfo 和 inode。其他存储后端或不支持安全挂载的内核保留 /tmp 的独立、限额、noexec tmpfs；存储恢复仍使用原受限模式。/workspace/runtime 和 /var/cache/tenon-build 始终保持独立、限额、noexec tmpfs。普通工作区和环境预览中，用户工具默认 TMPDIR、pip 和 uv 缓存移至用户私有 HOME 下的 .tenon-tools（0700），由原有工作区磁盘硬配额统一计量；保留显式指定的临时目录及缓存路径。这样下载或展开大型 wheel 不再受仅供系统临时文件使用的 tmpfs 容量限制；不增加容器内存、磁盘限额、权限或可写根文件系统。用户安装到 HOME/.local 的依赖及脚本继续持久化，.local/bin 位于 PATH 的末尾。npm、Yarn Classic、Go 编译和 ccache 的默认内存缓存仍限于工作区 tmpfs 限额、内存限额的八分之一和 512 MiB 中的最小值，停止后释放。已安装依赖及 .tenon-tools 缓存均计入用户磁盘配额；用户可执行 pip cache purge / uv cache clean，平台不自动删除用户文件或旧缓存。中央 pip 凭证继续放在原只读挂载，配置及 CA bundle 放入 /workspace/runtime 的临时目录，不写入持久目录。

`/run/secrets/workspace-capability` 必须是只读普通文件。它包含绑定当前 Workspace、lease ID 和 fencing epoch 的能力令牌；Git helper 不保存该令牌或 Gitea OAuth access token。`SM_WORKSPACE_CREDENTIAL_URL` 由 RuntimeSpec 固定注入，必须指向当前 Workspace 的 HTTPS broker 路由。

新版本的 `SM_WORKSPACE_GIT_HTTPS_REMOTE_URL` 由 RuntimeSpec 注入用于确定项目的 Git HTTPS 命名空间。每次 Git 凭据查询以当前 Workspace 能力签发绑定准确仓库的 120 秒证明；网关在每次授权时复核有效租约、项目和 Gitea 实际仓库权限。原生 Basic/OAuth 登录不受影响。

同时升级 Runtime Agent 并启用已签名模板的 `runtime_defaults.git_ssh_broker=true` 后，Git SSH 通过本地私有控制套接字使用短期真实用户密钥；密钥仅在 Agent 的临时文件系统内，工作区不接收私钥或直接 SSH 通道。仅代理经授权仓库的 Git upload-pack/receive-pack，不支持通用 SSH 命令或端口转发。撤权将拒绝新操作，进行中的 SSH 操作周期复核实际权限。

Git LFS 使用受限 HTTPS basic transfer；SSH remote 的 git-lfs-authenticate 在本地解析并映射到同一项目 HTTPS 仓库地址，不调用 Gitea 的原生 SSH LFS token 签发。batch/verify 仅允许有限大小的 JSON 元数据，download 与 upload/verify 分别执行读和写权限核对，响应中的原生签名/凭据/URL 不转交工作区；每次实际数据传输请求开始时重新检查当前租约和权限。撤权与停止后新请求和重放被拒绝，但已通过鉴权的单个 HTTPS 流式请求不会由 auth_request 在传输中主动断开；SSH broker 则周期复核进行中的会话。新模板的启动 checkout 仅保留 LFS 指针，防止大文件阻断 IDE 健康检查；IDE 提示存在未 materialize 的 LFS 指针，可在启动后执行 `git lfs pull` 下载实际内容，平时的 Git checkout/clone 仍使用正常 smudge。初始启动不自动递归子模块，正常运行后同项目内授权子仓库及递归 Git 子模块通过相同逐仓库验证处理。原生 HTTPS PAT/OAuth 的 LFS 路径保持不变。

平台扩展在镜像构建时生成确定性 VSIX 和 SHA-256 文件；entrypoint 校验 digest 后，仅在持久扩展目录尚未安装时执行安装。code-server 在线更新和遥测均关闭。

普通 Tenon 托管工作区由 Runtime Agent 默认注入固定的 `VSCODE_OPTIONS=--disable-workspace-trust`，避免容器中的 VS Code 受限模式阻止平台扩展加载。code-server 将该受支持的参数传给当前 VS Code Server 进程，不改写用户持久设置、仓库数据或本地 VS Code，也不改变容器、网络、租约、项目权限、训练审批等隔离和授权边界。独立预览仍保持原有信任行为并禁用 Tenon 工作区扩展。由宿主运维在 Agent 配置中设置 `WORKSPACE_RUNTIME_WORKSPACE_TRUST_ENABLED=1` 可恢复原有信任行为；默认 `0`。已运行的工作区不被强制重启，无需更改全局环境镜像版本。

Runtime Agent 已实现 mTLS 一次性 Secret bundle、request/lease/epoch 绑定、单次消费、临时文件物化、只读挂载和停止/失败清理。当前剩余发布阻断项是 `training-workspace` start Worker 到 Gateway 私有管理 API 的完整编排：在该链路完成前，生产请求仍不能把“已有 SecretRef”当作 Runtime 已经实际启动。

## Ubuntu 24.04 LTS 候选（显式选择）

默认 `CODE_SERVER_RUNTIME_FLAVOR=wolfi` 不改变现有镜像。Ubuntu 版本使用官方固定 OCI index 的 `ubuntu:24.04`（amd64/arm64），通过可信官方 Python 3.13.18 slim-bookworm 镜像仅移植独立的 `/usr/local` CPython 安装前缀，并从 Ubuntu 签名 APT 仓库安装原生动态库、GNU tar、OpenSSH、Git 和 procps。不复制 Debian/Wolfi 的 OS 库、passwd 或包数据库。Ubuntu 原生 Git LFS 3.4.1 不满足当前安全基线，复用由签名 Wolfi 软件包提供、amd64/arm64 均核对过精确 SHA-256 的静态 Git LFS 3.8.1-r5 二进制。所有平台安全检查仍由共用末阶段完成。

```bash
docker build --build-arg CODE_SERVER_RUNTIME_FLAVOR=ubuntu \\
  -f src/plugins/training/training-workspace/deploy/code-server/Dockerfile \\
  -t registry.internal/tenon/code-server:ubuntu-candidate .
```

可单独构建 `--target runtime-ubuntu` 检查 OS/ABI 层，不得把它作为 IDE 最终镜像。APT 仓库保持发行版签名、HTTPS 和安全更新，安装版本清单位于 `/opt/tenon/etc/ubuntu-runtime-packages.txt`。环境配方的 system 包在 Ubuntu 中由 APT 执行，用户请求的版本保持不变，旧 Wolfi 配方中 distro-specific 软件包名称必须显式迁移，不做不透明映射。当前仅支持在线签名 APT 仓库，Ubuntu 离线构建须独立设计经验证的签名仓库；原 Wolfi 离线构建路径不变。

原工作区 UID/GID 1000:1000、挂载、配额与只读根文件系统保持不变。Python 3.13 ABI 和可兼容的解释器路径保留；已有 Wolfi glibc 2.44 下原生编译的 Python 扩展或其他 ELF 程序可能依赖 Ubuntu 24.04 较旧 glibc 不提供的符号，对既有持久 venv 不自动删除或重建，必须逐工作区兼容性检验并保留回退镜像。Ubuntu 候选须在目标架构完成真实浏览器、Git/SSH/LFS、Python/venv、中央 pip、OpenCV 导入、磁盘配额、旧卷兼容及 SBOM/Trivy 验收后方可启用；LoongArch 暂不是该 Ubuntu 路径支持的架构。
