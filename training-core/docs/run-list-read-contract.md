# Run 列表读取契约

`GET /api/plugins/training-core/experiments/{experiment_id}/tracking-context` 使用 `tracking.read` 与项目成员校验，只返回 `id`、`project_id`、`name`。它为 Tracking 页面提供最小实验上下文，不授予实验详情读取权限，不返回仓库、描述或创建者信息。查询参数和非空字段请求体均拒绝；成功读取记录 `training.tracking.context.read` 审计。

`GET /api/plugins/training-core/projects/{project_id}/runs/search` 使用现有 `tracking.read` 权限，同时校验最终用户的项目成员身份。普通读取者不能查询其他项目；展示关联也限定在同一项目内。

| 参数 | 约束 |
| --- | --- |
| `experiment_id` | 可选 UUID，归一后精确过滤实验 |
| `query` | 可选搜索 DSL，最长 10000 字符；列表用它组合状态、框架条件 |
| `text` | 可选名称、框架、来源和标签文本，最长 200 字符，忽略大小写 |
| `limit` | 1–200，默认 50 |
| `offset` | 非负整数，默认 0 |
| `sort_by` | `created_at`、`started_at`、`name`、`status`，默认 `created_at` |
| `sort_desc` | `true/false`、`1/0` 或 `yes/no`，默认 `true` |

参数不允许重复；未知参数、错误类型或非法枚举返回 HTTP 400，错误码为 `training.validation_error` 或 `training.unknown_fields`。GET 参数经冻结的 `RunSearchQuery` 解析后进入服务；POST 结构化查询仍沿用原契约。

成功响应的 `data` 包含 `items`、`total`、`limit`、`offset`、`query`、`text`、`sort_by`、`sort_desc`。`total` 是筛选后的总数，分页只返回当前页。

每条 Run 保留原字段，并提供 `presentation`：

- `experiment_name`：所属实验名称。
- `datasets`：关联数据集名称及不可变版本；无关联时为空数组。
- `environment`：关联环境预设名称及版本号；无关联时为 `null`。
- `latest_metric`：最后上报的指标名称及十进制字符串值；无指标时为 `null`。

关联从当前页 Run 的真实 Job、版本和指标聚合读取。每一跳都带项目范围，不以其他项目记录或内部 UUID 替代缺失的展示名称。前端“实验”列对应 `experiment_name`，不是任务名称。

列表只读；已有对比接口和会话、训练任务写操作的权限与确认链路保持。验收覆盖：`test_phase_c_services.py::TestSearchRuns`、`test_run_search_structured_http.py`、`TrainingRuns.spec.ts` 和 `TrainingDetailSelection.spec.ts`。

列表页面地址以 `q`、`status`、`framework`、`page`、`pageSize` 保存搜索、筛选和分页。修改搜索、筛选或每页条数会回到第一页并关闭当前详情；重置筛选保留每页条数。刷新与前进后退从地址恢复条件，其他查询参数和锚点保持。手机详情保留列表条件，返回时按 Run 所属实验恢复列表；PC 的 `runId` 详情选择继续限定在当前授权结果页。
