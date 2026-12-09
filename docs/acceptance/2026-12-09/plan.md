# Training 插件验收计划（2026-12-09 执行轮）

## 1. 目标与范围

对 `training-core`、`training-scheduler`、`training-runner-docker`、
`training-runner-venv`、`training-workspace`、`training-cvat`、
`training-agent-optimizer` 及其 Panel 页面做功能、端到端与 UI/UX 验收，覆盖
管理员、项目成员和无权限用户三种身份。

非目标：本轮不扩展产品功能；较大交互改造只形成改进建议，明确缺陷直接修复。
不修改、不删除既有测试用例，不以覆盖率或新增用例数作为验收指标。

## 2. 环境

### 2.1 独立栈

使用仓库既有独立验收工具 `training-core/tests/e2e/disposable_stack.py` 与
`disposable_worker.py`、`disposable_node.py` 建立本轮独占环境：

| 资源 | 说明 |
|---|---|
| 基础设施 | 本轮私有 PostgreSQL、Redis、RustFS、TDengine、TLS 入口，全部带 `tenon.training.acceptance` owner 标签 |
| Panel / Worker / Scheduler | 由 `Dockerfile.worker-acceptance` 构建的本轮镜像，迁移与插件授权在独立库完成 |
| CPU 节点 | 本机 Docker 节点容器，mTLS + Ed25519 + OS 沙箱保持启用；与 Docker daemon 通过 `host_data_root` 映射托管工作区 |
| GPU 节点 | `fsj@192.168.100.10` 上的本轮独占节点容器，仅使用空闲 Tesla P4（`device=0`），V100 上的既有容器不触碰 |
| 前端 | `web_develop` Vite dev server，通过 `VITE_API_PROXY_TARGET` 代理到本轮 Panel |
| LLM | 用户给定的 `http://192.168.100.10:9292/v1`、`Qwen3.8-Flash-Next-Uncensored`，凭据只从环境注入，不写入仓库/报告/日志 |
| 数据 | 真实 YOLO 数据集与 `/Volumes/Projects/gakumas-assistant/train/gakumas_rl`；微调使用硬件可承载的真实入口 |
| 账号 | `disposable_seed.py` 生成 admin / member / noperm 私有账号，口令保存在 0700 状态目录 |

所有容器、网络、卷、镜像标签和临时目录使用本轮 owner 前缀；禁止全局 prune、
禁止删除无本轮标签的资源。

### 2.2 证据

每项记录验证方式（自动化 / 真实环境 / 浏览器 / 探索性）、执行命令、结果与证据
（任务 ID、容器名、镜像摘要、产物摘要、截图路径、日志摘录）。仅 API 通过不算
浏览器验收；仅容器启动不算服务可用。

## 3. 用例矩阵

| 阶段 | 用例 | 验收标准 |
|---|---|---|
| A | 自动化基线：Training 全插件后端测试、前端 Vitest、Django check | 阅读完整日志，记录 passed/failed/skipped；失败项不得隐藏 |
| B | 独立栈启动、迁移、插件启用、节点上线 | Panel `/api/auth/public-key` 可用；节点 WS 在线；S3/TDengine 正常 |
| C | 管理员浏览器流程：项目、成员、数据集上传、环境预设、实验、模板、模型注册/版本 | 页面真实创建/编辑/检索/删除；刷新一致；非法输入有字段级反馈；跨项目 403/404 |
| D | 普通用户/无权限用户：项目可见性、成员权限、直接输入受限 URL | 只看到授权项目；越权操作被拒绝且有可理解提示；审计记录 |
| E | CPU 真实训练：YOLO 小数据集 + Gakumas RL | 真实进程执行；日志/进度/指标可见；checkpoint/产物可下载且摘要一致；资源释放 |
| F | 取消、失败、重试、重复提交、刷新/断网恢复 | 状态收敛且不重复计费；终态不可回退；重复提交幂等 |
| G | GPU：节点识别、资源池/配额/并发冲突、Tesla P4 真实训练 | 型号/显存来自实际 `nvidia-smi`；CUDA 日志与有限 loss；GPU 分配归零 |
| H | S3 正常/未配置/不可用/断连/恢复 | 降级路径功能可用；恢复后对象可读且摘要一致；告警清除 |
| I | TDengine 正常/未配置/不可用/断连/恢复 | 遥测降级写主库；恢复回迁时间戳/行数一致；无重复 |
| J | 节点离线/重连、Worker/Scheduler/Panel 重启、任务状态同步 | 离线任务收敛、重连恢复；不遗留容器/分配 |
| K | LLM 辅助（任务命名/诊断/优化器）正常与异常 | 真实调用用户给定模型；错误可行动；密钥不泄漏 |
| L | UI/UX：桌面/移动/深色、长文本、空/错/加载态、控制台与网络 | 无溢出/遮挡/未处理 console error；问题按严重度排序，明确缺陷修复并回归 |

## 4. 测试数据

- YOLO：真实、轻量、带标注的图片数据集（本地 CVAT 导出或公开 coco128），实际
  运行若干 epoch，产出 `best.pt`、`results.csv` 与日志。
- Gakumas RL：`gakumas_rl` 项目真实 entrypoint，固定 seed，运行最小 rollout。
- 微调：使用训练镜像内置的真实模型与数据集（如 YOLO 预训练权重 + 小数据集），
  不伪造指标。

## 5. 修复与回归规则

1. 发现缺陷先定位根因，修复产品代码；仅在具有长期回归价值时补回归测试。
2. 修复后重跑相关单测、集成测试、受影响的真实流程；核对日志中的 warning/error。
3. 不以退出码 0 代替日志审阅；不屏蔽/跳过/删除失败用例。
4. 每轮修复独立提交，提交信息描述交付内容，不夹带无关改动。

## 6. 清理

结束前确认：本轮任务全部终态、GPU 分配释放、无本轮训练容器残留；按 owner 标签
停止并删除本轮容器/网络/卷；删除本轮私有状态目录与训练产物；复核既有资源集合
与开始前一致。禁止全局 prune。
