---
id: training-job-detail
title: 任务日志、诊断与资源曲线
summary: 查看任务生命周期、日志、资源占用曲线、运行事件、产物和 Checkpoint，并停止运行中的任务。
tags: [任务详情, 停止任务, 日志, 资源曲线, 诊断, 运行事件, Checkpoint]
required_permissions: [plugin.training-core.job.read]
actions:
  - id: highlight-stop-job
    kind: highlight
    label: 高亮停止任务按钮
    target: training.job.stop
  - id: highlight-diagnostics
    kind: highlight
    label: 高亮诊断页签
    target: training.job.diagnostics
  - id: highlight-resources
    kind: highlight
    label: 高亮资源页签
    target: training.job.resources
---

# 任务日志、诊断与资源曲线

任务详情顶部显示当前状态和可执行操作。任务处于排队、调度、派发或运行状态时可以选择“停止任务”；系统先请求 Runner 正常取消，超时后按既定策略强制终止并回收 GPU、容器或进程资源。

日志页签用于实时查看和导出输出；诊断页签把 SDK、TensorBoard、调度器、Runner、节点遥测和 Checkpoint 事件按时间合并；Checkpoint 页签用于查看、下载、标记 best/latest 或作为克隆任务的恢复来源。

## 产出物页签

任务结束后，「产出物」显示每项声明的收集状态。文件就绪后可下载。训练成功但文件缺失或上传失败时，产出物状态会单独显示。

## 资源页签

资源页签按任务时间窗展示 CPU、内存和加速器占用曲线。任务运行中会自动刷新，任务结束后停止刷新并保留完整曲线。

每张曲线卡右上角的标签说明当前数据的归因粒度：

- **容器级归因**：样本来自该任务自己的 Docker 容器，可直接比较不同任务的开销。
- **进程级归因**：样本来自该任务启动的训练进程，含加速器的按进程采样。
- **节点整机**：样本是任务所在节点的整机用量。同节点并行多个任务时，曲线会包含其他任务的消耗。

节点整机曲线的采样间隔由系统设置中的存储间隔决定，因此数据点比容器或进程样本稀疏。若页面提示部分曲线暂不可用，说明对应数据源当前无法访问，其余曲线仍可正常查看。加速器的按进程数据保留时间短于整机数据，超出保留期后会自动回退到整机曲线。
