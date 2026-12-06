---
id: training-overview
title: 训练平台概览
summary: 从训练项目进入实验、任务、指标、Checkpoint 和代码镜像工作流。
tags: [训练, 项目, 实验, 任务, 指标, Checkpoint]
route: /plugins/training-core/projects
actions:
  - id: open-training-projects
    kind: navigate
    label: 打开训练项目
    route: /plugins/training-core/projects
---

# 训练平台概览

训练工作流从项目开始。项目负责成员和资源边界；实验组织同一目标下的多次任务；任务绑定环境版本、代码镜像、数据集和 GPU 请求；运行后可以查看日志、指标曲线、诊断事件、产物和 Checkpoint。

创建训练任务时直接选择代码分支与提交即可：平台会在提交后自动生成不可变代码镜像，镜像准备好之前任务停留在排队状态。若需要从本地克隆或推送代码，在「Git 访问凭据」页创建访问令牌或登记 SSH 公钥。

## 常用入口

- 项目详情：成员、实验、代码管理和资源池。
- 实验详情：选择任务进行指标、参数和 Checkpoint 对比。
- 任务详情：停止运行、查看日志、诊断、产物和 Checkpoint。
