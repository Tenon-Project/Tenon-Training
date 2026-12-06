# P06 代码快照只读浏览验收

日期：2026-10-23。范围：项目代码 Tab 的普通用户只读路径；不代表上传、Git 物化或整个 Training 验收完成。

页面：`/plugins/training-core/projects/bc9254f3-f73e-4890-9676-833aaf23539c?tab=code`。

## 流程与实页证据

1. **预览准备：通过。** 点击真实上传快照后，files API 返回 409 / `training.code_snapshot_browser_pending`，页面显示可重试状态，没有把未准备解释为空目录。

![预览准备状态](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/02-reader-preview-pending.jpg)

2. **目录与文本：通过。** 独立 Worker 消费验收队列后，点击重试读取 5 个目录项；点击 README、train.py 显示真实对象中的文本。目录与预览 API 均为 200。目录子树连续，`assets/labels.bin` 位于所属目录下，路径未规范化改写。

![桌面浅色真实文本](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/15-reader-desktop-reference-size-light.jpg)

![桌面暗色真实文本](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/14-reader-text-desktop-dark-final.jpg)

3. **二进制：通过。** 实际点击 `assets/labels.bin`，API 返回 binary、无文本内容；页面说明不可读文本，没有生成伪预览。

![二进制真实反馈](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/18-reader-binary-desktop-light-final.jpg)

4. **手机：通过本次只读切片。** 390 × 844，亮暗主题均实点文件并截图，整页 `scrollWidth=clientWidth=390`；文件内容在预览容器内滚动，项目原 Tabs 保留。源仓库与 Ready 快照选择器不是项目导航替代品。

![手机浅色](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/12-reader-text-mobile-light-final.jpg)

![手机暗色](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/16-reader-text-mobile-dark-final.jpg)

5. **平板：通过本次只读切片。** 834 × 1112，亮暗整页宽均为 834；文件树卡片实际高度 236px，不再为 5 项文件强制预留 360px。日期和快照名称换行显示，没有整页横向溢出。

![平板浅色](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/11-reader-text-tablet-light-final.jpg)

![平板暗色](/Volumes/Projects/Tenon/artifacts/training-uiux-browser/2026-10-23-p03-cache/17-reader-text-tablet-dark-final.jpg)

## 视觉稿对照

对照来源：`revision-v3-private-editor/pages/P06-code-snapshots-desktop.png`，原图 1586 × 992；截图 15 使用相同浏览器画幅，并与原稿一起读图比较。

- 保留左侧来源与文件树、右侧预览与快照列表的信息分组。主题使用宿主 surface/on-surface；没有额外固定亮色底或玻璃效果。
- 保留当前产品的完整宿主侧栏、共享项目 Hero 和 Tabs，不照搬稿中的收缩导航轨；没有加入原始项目 ID 或没有真实契约的 Branch/Commit 浏览器。
- 目录排序、子级缩进、日期截断和窄屏多余留白已按实页修正。桌面快照单元格实测 `scrollWidth=clientWidth`，日期完整保留。
- 当前账号没有上传、仓库管理和私有编辑权限，缺少这些动作符合权限边界，不据此判断管理员操作已验收。
- 不宣称像素级一致：历史快照的字段仍以真实 API 为准，代码预览是纯文本而非语法着色编辑器；未虚构稿中的创建人、描述或名称字段。

## 无障碍与证据边界

- 文件条目保留原始点击路径，并暴露正确 `aria-level`；三级目录及 Unicode 同排序值目录的连续性有组件回归。
- 截图支持主题、层级、截断和重叠检查，不等于完整 WCAG 合规。屏幕阅读器、树的完整键盘导航、长文件压力及浏览器缩放仍待专项验收。
- 初始截图 06/08/09/10 含旧密度或固定导航条在全页截图中的滚动偏移，不作为最终布局基线；最终基线为 11–18 中上述接受的截图。
- 本轮真实使用 S3存储、Redis 队列和正式插件沙箱 Worker。未启动默认队列消费，未提交训练/GPU任务；隔离 Worker 和 SDK 驱动均已停止。
- 真实 reader API 补验：二进制 200 且 content 严格为 null，缺失路径 404，未知查询字段 400；上传 POST 为 403，未执行资源创建。
- 当前 603B 源对象、上传包、Ready 快照和 5 份浏览读模型仍保留供接续验收，尚未清理；原有 main 快照未修改。

## 未完成

管理员浏览器实际上传至 Ready、普通提交者与无权限用户的新链路、真实 PostgreSQL 多连接并发、完整可访问性和缓存生命周期清理仍未完成。只读路径通过不关闭整个 P06/P03 或 Training 目标。
