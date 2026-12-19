# Tenon-Training

[Tenon](https://github.com/skyfsj/Tenon) 的模型训练与算力工作区插件组，挂载于主仓 `src/plugins/training/`，覆盖从数据集标注、交互式开发环境到训练任务调度的完整链路。

## 包含插件

| 插件 ID | 说明 |
|---|---|
| `training-core` | 训练核心领域模型（项目、实验、任务、数据集、环境预设）、调度器子包（排队、资源分配、GPU 资源池；原 `training-scheduler`）与 Agent 工具模块（观察、调度查看、审批门控写入；原 `training-agent-optimizer`），二者均于 2026-12 并入 |
| `training-workspace` | 独立数据面工作区运行时（Agent / Gateway / code-server 集成） |
| `training-cvat` | CVAT 数据集标注平台同步与导入集成 |
| `training-runner-docker` | 基于 Docker 容器的节点侧训练执行器 |
| `training-runner-venv` | 基于 Python 虚拟环境的节点侧训练执行器 |

## 开发与测试

后端测试需在 Tenon 主仓根目录下执行（插件运行时依赖主仓 `src/plugin_sdk`）：

```bash
DJANGO_SETTINGS_MODULE=Tenon.settings DEBUG=True SKIP_READY_DB_ACCESS=1 \
  python3 -m pytest src/plugins/training/<plugin-id>/tests --durations=20
```

前端单元测试在 `web_develop/` 下通过 Vitest 运行；如需验证 `training-workspace` 的独立数据面（Agent / Gateway / Gitea），请参考 `training-workspace/tests/e2e/README.md` 中的受控 E2E 编排说明。

## 许可证

源自原开源项目 ServerManager，本插件组全部源码统一采用 **GNU General Public License v3.0 (GPL-3.0)** 协议，详见 [LICENSE](./LICENSE)。
