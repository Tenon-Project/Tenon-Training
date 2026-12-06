# 验收网络配置

独立栈从状态目录的 `network.json` 读取地址、端口、容器宿主名和可信代理网段。配置结构见 [acceptance-network.example.json](acceptance-network.example.json)。实际机器地址和凭据只保存在私有状态目录，不提交仓库。

可以通过 `TRAINING_E2E_NETWORK_CONFIG` 指定另一份配置文件。首次初始化将配置复制到新的私有状态目录；后续命令使用 `--state` 对应目录的配置。基础服务只允许绑定 IPv4 回环地址，公开的节点入口使用 `--address` 或 `TRAINING_E2E_PUBLIC_HOST` 指定私网或 VPN 地址。

```bash
export TRAINING_E2E_NETWORK_CONFIG=/path/to/private/network.json
export TRAINING_E2E_PUBLIC_HOST=<本机私网或VPN地址>
python3 plugins/training-core/tests/e2e/disposable_stack.py init
```

已有状态目录需要先补齐 `network.json`，并核对配置与实际运行端口一致。修改端口后应通过相应启动脚本重新创建该验收栈的端口映射，修改配置文件本身不会改变已运行容器。

GPU 测试机从私有节点回执读取 SSH 目标；Docker 远程控制操作通过 SSH 在目标机执行，保留精确容器名和 owner 标签校验。地址或端口无效时直接报错，不切换到其他环境。

CVAT 使用 `--source` / `--port` 或 `CVAT_E2E_SOURCE_DIR` / `TRAINING_CVAT_PORT`。由独立栈 `run` 启动时会导出配置中的 CVAT 端口。外部 HTTP 功能测试继续使用 `E2E_BASE_URL`、独立账号及其既有配置。
