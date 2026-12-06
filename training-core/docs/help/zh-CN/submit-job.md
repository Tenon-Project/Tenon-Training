---
id: training-submit-job
title: 提交训练任务
summary: 选择运行环境、代码镜像、数据集、GPU 资源和最大运行时长后提交任务。
tags: [提交任务, GPU, 多机训练, 代码镜像, 环境预设]
required_permissions: [plugin.training-core.job.submit]
route: /plugins/training-core/projects
actions:
  - id: open-training-projects
    kind: navigate
    label: 选择训练项目
    route: /plugins/training-core/projects
  - id: highlight-submit-job
    kind: highlight
    label: 高亮提交任务入口
    target: training.experiment.submit-job
---

# 提交训练任务

在实验详情中选择“提交训练任务”。表单按运行来源、资源与时限、高级设置三个区域组织。

## 必填内容

1. 选择环境预设版本。
2. 选择代码分支与提交。平台在提交后自动生成不可变代码镜像；镜像准备期间任务停在排队状态，就绪后自动继续。
3. 填写容器内入口命令。
4. 按当前节点容量选择单机资源。多节点 GPU 任务选择 Docker 环境，在「指定节点」中勾选 2 至 8 台节点，再填写每台节点的卡数。

最大运行时长使用数值和小时/天单位输入；选择“不限”时不设置运行超时。启动参数和环境变量使用结构化键值输入。Secret 只保存引用，明文不会返回前端或写入任务记录。

## 多节点训练

普通 Docker 使用任务专用网桥。跨 daemon 时，所选节点需属于同一个 Docker Swarm，且至少一台是管理节点。派发前会测量各节点之间的双向建连时间和吞吐。测量结果可在任务详情的「网络预检」中查看。

入口命令在每台节点上运行一次。`WORLD_SIZE` 是总进程数，`LOCAL_WORLD_SIZE` 是当前节点的进程数，`RANK` 是当前节点的起始全局 rank。入口脚本可按 `LOCAL_WORLD_SIZE` 启动本地进程，用 `RANK + 本地进程编号` 得到每个进程的全局 rank。`MASTER_ADDR` 和 `MASTER_PORT` 指向 rendezvous 入口。

## 发布产物

在「发布产物」添加任务结束后要保存的模型、Checkpoint 或报告。每条规则填写名称、文件类型及相对于 `SM_OUTPUT_DIR` 的路径。例如，在脚本中写入 `SM_OUTPUT_DIR/weights/best.pt` 后，将规则的路径填为 `weights/best.pt`。

在流水线中，给下游步骤添加依赖后，在「接收产物」选择上游步骤的产物并填写相对路径。下游脚本从 `SM_INPUT_DIR` 下读取对应文件。必需产物缺失时，流水线标记步骤失败并停止派发依赖它的步骤。
