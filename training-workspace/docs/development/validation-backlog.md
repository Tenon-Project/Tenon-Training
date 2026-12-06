# Workspace 验证记录与剩余验收

## 2026-10-27 Runtime 恢复与取消清理

- `680cc940` 入口relay双向半关闭；`ecd321cf` 每流异步初始化、Host端口检查预算和超时、建连后的fencing复核、本地/远端/全局受保护流回收；`36ea5c85` 停止回执/精确操作及资源释放、按已接收计量行核对版本。
- 标准整包 **1282 passed、4 skipped、6 subtests passed（52.25s）**，之后新增超时预算测试正常/超时两分支通过。独立六维复审关闭两项P2，覆盖连续取消、通知恰好一次、清理回调重入以及第二次PING存活。
- 第十九轮真实恢复/停止 **1 passed（496.09s）**：受管仓库、私有会话、Scheduler重启续租、Redis/Gateway/Panel/code-server恢复、新票据及IDE HTML、卷标记和停止释放均执行。日志及唯一JUnit在根本地验收目录 `runtime-live-5fc5ee30d6-*`，测试容器已清理、原ingress恢复。第十七轮648.33s通过早于最后清理修补，第十八轮82.26s入口失败，不能相互覆盖。
- 仍未证明：全部不可变发布镜像、真实浏览器的IDE完整资源和操作、多用户权限与三端明暗视觉；较早间歇性EOF关闭等待失败保留历史证据。没有新截图；普通用户仍只从项目代码进入私有会话。

## 2026-10-26 活跃隧道客户端与真实 Runtime 编排

- 最新标准整包 **1245 passed、4 skipped、6 subtests passed（52.97s）**，覆盖取消/EOF清理、当前Scheduler启动检测、后台身份及claim补读缺失恢复；旧整包数字属于历史冻结状态。真实Runtime完整恢复仍未通过，不以此整包替代。
- 真实项目仓库→选定同仓库私有编辑会话创建已执行；最新start在Inference capability claim回滚后补读缺行错误处失败（276.05s）。保留原可重试Conflict的插件修补已通过53项及独立11项内存契约复验；权限、scope、Token、期限、代次均保持。下一轮继续冻结源码的真实启动/重启/停止链路。
- Gateway listener关闭前先回收所属工作区的客户端与转发任务，正常响应仍排空；创建桥接时锁内复核绑定及全局关闭状态。新增真实TCP/mux测试覆盖关闭、移除、替换、旧fencing拒绝和发送窗口耗尽后的回收，其他工作区保持可用。
- 修补后的整包1228 passed、4 skipped、6 subtests passed（63.47s，exit0）；随后锁内绑定复核、安全矩阵与背压用例补齐，最终相关联合38 passed（13.08s，含登录加密4项与清单7项）。独立真实HTTP五次均通过、exit0，每次2.55–2.98s。
- 修补前整包667 passed后中断；修补后一次联合-q在7项后中断、另一次联合25项通过。仍保留偶发挂起未解释记录，不将成功重跑抹除为从未失败。
- 真实生产Agent功能编排首次推进到Panel登录，旧客户端发送明文被DECRYPT_FAILED拒绝；已改为获取当前公钥并发送RSA-OAEP-SHA256密文，未改服务端认证策略。真实Worker/Runtime及重启恢复重跑进行中，不能用本地38项替代。
- 修补提交f312d97e/7b3aa47e；最新联合38项13.84s包含真实credit等待观察。真实编排后续暴露一次Pool unavailable及一次Secret审计写SQLite锁争用，分别保留306.99s/395.50s失败记录。后者宿主恢复提交926c9117，9文件79项最终回归与独立复审通过，底层resolve不再吞锁返回材料；仍待实际全链路复验。多用户/权限UI按最新要求最后执行。

## 历史已执行证据

- 最新插件整包：1186 passed、4 skipped、6 subtests passed；此前18项失败已收尾，不再作为当前阻断。
- 前端与安全 Vitest：22文件119 passed，含locale key parity/非空检查；插件vue-tsc通过。私有入口的单key翻译调用与helper签名已统一，测试使用真实注入翻译；断线跳转断言等待实际异步完成，不依赖20ms先后顺序。
- 历史整包曾为1157 passed、18 failed、4 skipped，失败定向复跑17 failed、1 passed；保留该失败记录，不将单跑通过当成当时整包已通过。
- SCM 最终整包：645 passed、1 skipped；独立源码复验确认旧轮换不再撤销新代密钥。
- 宿主已提交支撑：7071dede原请求取消/缺席/审计，最终185 passed及迁移dry-run一致；58c61062保留源Secret副本，联合62 passed。独立源码复验通过，但不是实际宿主并发、Gateway或沙箱运行证据。
- 两条插件边界与相关diff检查通过；尚无本轮真实服务、API、业务迁移、Worker或浏览器验收。

## 已收尾的失败组

| 测试模块 | 本轮结果 |
| --- | --- |
| `frontend/test_workspace_page_contract.py` | 选定仓库参数与真实私有入口一致，权限和敏感信息断言保留 |
| `test_capability_secret_claims.py` | 插件内严格解析带时区时间，无时区反例确实被拒绝 |
| `test_http_api.py` | 夹具接真实访问解析与权限仓储；新增普通用户/系统管理员均拒绝只读、拒绝与未应用权限的6项用例，模块33 passed |
| `test_manifest_models_state.py` | 明确新任务/模型集合与创建白名单；清单和声明字段顺序对齐，加载器检查保留沙箱 |
| `test_plugin_lifecycle_registration.py` | 精确核对18个Worker注册、无重复及原handler身份，补缺席/取消回调夹具 |
| `test_runtime_start_fact_convergence.py` | quota生产调用改为本插件现有api._helpers入口，保持释放前占用额度 |
| `test_v3_capability_schema.py` | 0033–0036改为NNNN_auto_描述.py，依赖同步；四阶段精确结构/操作/实际发现/生成器幂等通过，冻结字段和索引未改 |
| `test_v3_r50_single_stack_convergence.py` | 分开租约身份和absence两字段证明，保留未确认回收不得释放的断言 |
| `runtime/test_tunnel_upstream.py` | 重试同一generation复用原measured_at；同generation不同观测仍由生产协议拒绝，整包重跑通过 |

## 本轮材料恢复源码状态

三份位置先由 GitBinding CAS 保存，再认领 Secret；删除先冻结绑定写入，缺失版本化位置使用不可重新激活的认领后条件撤销。轮换前取得绑定围栏，旧原生密钥撤销确认后再清旧材料，最后预留新代。无新模型、Runtime 能力或工作流。

Workspace集成源码及迁移已登记跟踪，通用Host支撑已分别提交。Core相关集成仍有其他回归待收尾，不能将Workspace单插件通过等同完整链路交付。剩余统一验证包括真实SDK/沙箱、旧数据迁移、三身份API/Worker、持久故障恢复及三端明暗浏览器验收。
