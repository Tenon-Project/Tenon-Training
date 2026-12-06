# Workspace 访问地址与部署

## 推荐的路径风格

小团队或单机部署可以把管理员设置为 `base_path`：

```text
Workspace Origin: http://localhost       # 生产使用 https://panel.example.com
Workspace URL 风格: base_path
Workspace Base Path: /panel/plugins/training
```

生成的地址固定为：

```text
code-server: http://localhost/panel/plugins/training/<project_id>/workspaces/<workspace_id>/code-server
gitea:       http://localhost/panel/plugins/training/<project_id>/gitea
```

路径风格不把 Docker、Gateway 或测试环境的随机端口写入用户地址。生产 Nginx 只需要稳定监听 80/443，再把上述路径转发到内部 Gateway/Gitea；修改 Base Path 后必须同步修改 Nginx 部署环境变量并重新生成配置。

## 子域名风格

管理员也可以选择 `subdomain`。Workspace 使用 `ws-<32位UUID>.<Workspace基域名>`，Gitea 使用独立的 Gitea 外部地址。需要为 Workspace 基域名配置通配 DNS 和 TLS 证书；Gitea 使用独立的 A/AAAA 记录和证书。

## DNS、反向代理和防火墙

1. 为 Panel 的稳定域名配置 A/AAAA 记录，防火墙只开放 80/443；不要把每个 Workspace 容器端口暴露到公网。
2. `WORKSPACE_GATEWAY_WORKSPACE_BASE_PATH` 与插件设置中的 Base Path 必须完全一致；`GITEA_PUBLIC_BASE_PATH` 与 Gitea 插件设置也必须一致。
   两个 Base Path 不能相同或互为前缀；Nginx 启动校验会拒绝重叠配置。
3. 反向代理必须保留 `Host`、`X-Forwarded-Proto`，并允许 code-server 的 HTTP/1.1 Upgrade/WebSocket 和流式请求；Git Smart HTTP、LFS 和文件流不能经过 Django。
4. 生产 Origin 使用 HTTPS。HTTP 仅允许 `localhost` 或回环 IP 的受控本地测试。
5. 修改域名或路径后，用管理员和普通用户分别验证项目权限、Workspace 票据兑换、刷新页面、WebSocket、Git fetch/push 以及跨项目路径被拒绝。
