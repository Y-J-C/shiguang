# 拾光 v2 架构

| 层 | 职责 |
| --- | --- |
| 桌面 | React 时间线、搜索与设置。Tauri 负责托盘、原生窗口和引擎托管 |
| 引擎 | Python 管理生命周期、回环本地 API、授权状态与标准只读 MCP Server |
| 采集 | 监听 Windows 交互时机、配对截图与前台 UIA、异步执行按需 OCR |
| 存储与检索 | SQLite WAL、FTS5、JPEG 文件和只读 MCP 查询投影 |

切窗、点击、输入停顿、滚动停止触发合并去抖，低频空闲采样兜底。输入事件仅保留触发种类。WGC 失败可退到 GDI，显示器身份随帧保存。截图前后核对前台身份，跨窗口样本标成未知，避免把屏幕内容归给错误应用。

UIA 使用有界超时、节点数和正文预算，密码节点连同子树剪枝。仅当身份匹配、可读正文达到阈值、内容非画布或视频时跳过 OCR。其余样本按队列预算进入 PaddleOCR，记录选择、超时和最终状态。间隔、UIA 和 OCR 各自保留来源。

Windows 采集入口为 `CapturePipeline.windows(storage)`。默认使用交互触发，可传 `mode="timer"` 改用固定周期。可通过 `wgc` 注入实现 `Grabber` 协议的 WGC 适配器，GDI 提供显示器枚举与兼容抓帧。UIA 在调用时加载 `comtypes`，OCR 在首个任务时加载 PaddleOCR 3 和对应的 PaddlePaddle 运行时。`paddle_device` 可选 `cpu`、`gpu` 或 `gpu:<index>`。队列满时保留截图并将该观察行标记为 OCR 失败。原生调用超时后丢弃迟到结果，在原调用退出前保持单一调用，避免堆积线程。`stop()` 在排空预算耗尽时返回 `False`，可通过 `state` 查询后续状态。

截图、文本、索引都保存在独立 v2 数据目录。标准只读 MCP Server 默认关闭，授权撤回时取消进行中的读取。可选本地/私网视觉复核默认关闭，远程图片传输另设独立授权。

旧库兼容层对只读快照投影，保留旧 ID、时间和证据语义。迁移、只读 MCP 与运行时分别以[存储契约](contracts/storage-schema.md)、[本地 API](contracts/local-api.md)和[只读 MCP](contracts/read-only-mcp.md)为验收基础。
