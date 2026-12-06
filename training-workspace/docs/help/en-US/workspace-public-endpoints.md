# Workspace public endpoints

With the administrator-selected `base_path` style:

```text
code-server: http://localhost/panel/plugins/training/<project_id>/workspaces/<workspace_id>/code-server
gitea:       http://localhost/panel/plugins/training/<project_id>/gitea
```

Use HTTPS and a stable Panel origin in production. The public URL must not contain random Docker or test ports. Keep the configured Base Path identical to the Nginx deployment variables, preserve Host/forwarded-proto and WebSocket upgrade headers, and send Git/LFS/code-server bodies directly to their data-plane services.

The `subdomain` style remains available. It requires wildcard DNS and TLS for `ws-<32-hex-UUID>.<workspace-base-domain>` and a separate Gitea certificate.
