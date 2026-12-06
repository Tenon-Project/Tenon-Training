# Tenon code-server Runtime Image

本镜像以固定 digest 的 `codercom/code-server:4.128.0` 提取 code-server，并在固定 digest 的 Wolfi 运行时中安装最小 Git/SSH/Python 依赖。构建阶段会删除上游 `sudo`、`fixuid`、免密 sudo、非必要 npm 扩展和所有 setuid/setgid 位，并固定替换已知存在 High/Critical 的 Node 依赖。升级时必须同时传入管理员验证过的平台 digest；LoongArch 构建必须显式提供对应架构的最小运行时基础镜像：

```bash
docker build \
  --build-arg CODE_SERVER_BASE_IMAGE='codercom/code-server@sha256:<approved-digest>' \
  --build-arg CODE_SERVER_RUNTIME_BASE_IMAGE='cgr.dev/chainguard/wolfi-base@sha256:<approved-digest>' \
  --build-arg NODE_PATCH_BASE_IMAGE='node:24-alpine@sha256:<approved-digest>' \
  -f plugins/training-workspace/deploy/code-server/Dockerfile \
  -t registry.internal/tenon/code-server:<release> .
```

Runtime 固定以 `coder` 用户运行，并要求容器 root filesystem 为只读。以下目录必须由 Workspace Agent 显式提供可写挂载：

- `/workspace/project`
- `/workspace/home`
- `/workspace/code-server/config`
- `/workspace/code-server/user-data`
- `/workspace/code-server/extensions`
- `/workspace/runtime`（建议 `tmpfs`）
- `/tmp`（独立、限额 `tmpfs`）

`/run/secrets/workspace-capability` 必须是只读普通文件。它包含绑定当前 Workspace、lease ID 和 fencing epoch 的能力令牌；Git helper 不保存该令牌或 Gitea OAuth access token。`SM_WORKSPACE_CREDENTIAL_URL` 由 RuntimeSpec 固定注入，必须指向当前 Workspace 的 HTTPS broker 路由。

平台扩展在镜像构建时生成确定性 VSIX 和 SHA-256 文件；entrypoint 校验 digest 后，仅在持久扩展目录尚未安装时执行安装。code-server 在线更新和遥测均关闭。

Runtime Agent 已实现 mTLS 一次性 Secret bundle、request/lease/epoch 绑定、单次消费、临时文件物化、只读挂载和停止/失败清理。当前剩余发布阻断项是 `training-workspace` start Worker 到 Gateway 私有管理 API 的完整编排：在该链路完成前，生产请求仍不能把“已有 SecretRef”当作 Runtime 已经实际启动。
