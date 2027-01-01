# 节点库存读取契约

`GET /api/plugins/training-core/gpu-inventory` 需要 `training.scheduler.read`。接口不接受查询参数或请求体；未知参数返回 HTTP 400、`training.scheduler.unknown_field`。未经授权返回 HTTP 403。服务通过 SDK 的可见节点目录限定范围，再组合本插件的 GPU 设备、活跃分配和资源池成员关系。（原 training-scheduler 插件于 2026-12 并入 training-core，端点随之前移到本插件命名空间。）

成功响应沿用统一 `status: 1`、`data` 结构。`data` 包含：

| 字段 | 类型与含义 |
| --- | --- |
| `nodes` | 节点数组；包含 `node_id`、`name`、`status`、`devices`、`total_gpus`、`idle_gpus`、`schedulable`、`scheduling_reason`、`resource_pools`、`last_heartbeat` |
| `devices` | 按厂商、型号和单卡显存分组；每项为 `vendor`、`model`、数值 `memory_gb`、整数 `total_count`、整数 `idle_count` |
| `summary` | 整数 `node_count`、`gpu_total`、`gpu_idle`、`schedulable_node_count`，与返回节点一致 |
| `last_sync_at` | 当前快照读取时间的 ISO 字符串 |

节点提供 `cpu_model`、`architecture`、`cpu_count`、`memory_bytes`、`storage_total_bytes` 和 `storage_free_bytes`。逻辑可用量由 `free_cpu_count`、`free_memory_bytes` 和 `free_storage_bytes` 表示。节点与资源池共享物理节点预留量，可用存储取磁盘空闲量与扣除预留后的剩余容量两者中的较小值。任务未指定存储时每节点预留 20 GiB，不含数据集。

资源池管理入口为 `/plugins/training-core/resource-pools`。整机和指定显卡参与 GPU 调度，`cpu_node_uuids` 中的节点仅参与 CPU 调度。同一节点可同时为不同池提供显卡与 CPU 算力。项目按绑定顺序保存多个资源池，首项为默认池。全部绑定失效或停用后暂停派发。

显存数值保留小数，P4 的 7680 MiB 展示为 7.5 GB。空闲数排除活跃分配，并要求设备处于 online；节点也在线时才标记可调度。型号筛选只过滤库存展示，不改变训练提交的资源约束。

`resource_pools` 是调度插件拥有的物理资源池名称，不表示 Workspace Runtime Pool。该读取契约不保留 `runtime_pools` 别名。

心跳来自 SDK 节点详情。详情失败、身份不匹配或字段缺失时返回 `null`，前端显示未知。节点与 GPU 总数仍来自受权库存，不以假数据补齐。响应使用冻结 DTO；前端拒绝未知字段、非法数值、重复节点以及节点/设备/摘要计数不一致。

普通已授权库存查询不写操作审计，不创建池、不改变设备状态、不分配 GPU；资源池变更、设备状态操作继续审计。页内搜索和筛选在已授权快照内执行，不把任意节点 ID 发送为查询条件。

当前仍需补足的验收包括大量节点读取性能、真实池创建/维护/分配、普通读取角色的受限节点范围，以及故障恢复；响应式截图与定向测试不能替代这些证据。
