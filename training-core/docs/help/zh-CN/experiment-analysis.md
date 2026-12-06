---
id: training-experiment-analysis
title: 实验对比与分析
summary: 勾选任务后比较最佳指标、异常标记、指标曲线、参数差异和推荐 Checkpoint。
tags: [实验对比, 指标曲线, 异常, 参数差异, Checkpoint]
required_permissions: [plugin.training-core.experiment.read]
actions:
  - id: highlight-comparison-selection
    kind: highlight
    label: 高亮任务选择状态
    target: training.experiment.compare-selection
  - id: focus-job-search
    kind: focus
    label: 聚焦任务搜索
    target: training.experiment.job-search
---

# 实验对比与分析

在任务表第一列勾选要比较的任务，再选择“更新对比”。最多可同时比较十二个任务。

“最佳任务”按指标方向显示当前最优值；“异常标记”说明任务失败、缺少指标或缺少 Checkpoint 等不可比情况；“指标曲线”叠加所选任务的采样点；“差异字段”按任务列出环境、参数和资源差异；“Checkpoint 推荐”可以直接跳转到对应任务的 Checkpoint 页签。

指标过滤是可选项，多个指标名使用逗号分隔。任务较多时可按 Job ID、状态或提交人搜索。
