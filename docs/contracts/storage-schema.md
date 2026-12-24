# SQLite v2 与图片契约

## 本地数据

个人自用版只维护采集库 `context.sqlite3`、原图/缩略图与兼容只读快照，不创建 `personal.sqlite3`、云端记忆卡或目标知识库表。授权窗口与 MCP 开关只保存在当前进程内，不写入版本库或云端。

新根使用 `%LOCALAPPDATA%\Shiguang\data`，数据库名 `context.sqlite3`，`user_version=2`。使用 WAL、单写者事务及外键检查。字段后缀 `_ms` 表示 UTC Unix 毫秒。

| 表 | 字段与约束 |
| --- | --- |
| `sessions` | `id TEXT PRIMARY KEY`, `at_ms INTEGER`, `source TEXT`, `fps INTEGER` |
| `events` | `id INTEGER PRIMARY KEY`, `at_ms INTEGER`, `kind TEXT`, `detail TEXT` |
| `observations` | `id INTEGER PRIMARY KEY`, `session TEXT REFERENCES sessions(id)`, `display TEXT`, `image TEXT UNIQUE`, `start_ms INTEGER`, `end_ms INTEGER`, `width INTEGER`, `height INTEGER`, `status TEXT`, `attempts INTEGER`, `text TEXT`, `result TEXT`, `error TEXT`, `elapsed_ms REAL`, `app_name TEXT`, `window_title TEXT`, `ui_text TEXT`, `trigger_kind TEXT`, `ocr_decision TEXT` |
| `observations_fts` | FTS5 external content 指向 `observations`，`content_rowid=id`，索引 `app_name,window_title,ui_text,text`，使用 `trigram` |

v1 必填约束在正常 v2 写入保留，`elapsed_ms` 和五个新增字段可为空。`end_ms >= start_ms`，尺寸为正。未来触发值为 `window_change/click/input_idle/scroll_idle/idle/timer`，OCR 决策为 `run/skip`；历史未知用 NULL。`result` 保存完整 OCR JSON，OCR 框以原图像素计。为日期查询索引 `(start_ms,id)`，为应用过滤索引 `(app_name,start_ms,id)`。FTS 插入、删除及更新与观察行同事务，导入之后重建并检查完整性。短于三字符的查询使用参数绑定的字面匹配兜底；只读 MCP 始终保持 v1 字面匹配语义。

新录制用 `frames/YYYY/MM/DD/<uuid>.jpg`，按 UTC 分目录，质量 82，保留原像素尺寸，写入同目录临时文件并原子改名后登记。登记失败保留可核对的孤儿文件，由恢复流程处理。媒体路径必须是根内相对路径，拒绝重解析越界、绝对路径及父路径跳转。缩略图按需生成，可单独淘汰。

## v1 映射

源根 `E:\PCA\Data` 使用 `context.sqlite3`，v1 的 `sessions`、`events`、`observations` 原有列同名逐字段保留。旧 `events.detail` 和 `observations.result` 按原始文本保存，包括前台证据、OCR 几何和失败记录。五个新增观察字段默认 NULL，派生元数据单独验证后填充。历史 PNG 及相对路径逐字节保留，JPEG 适用于新捕获。缺图、异常记录和孤儿会话先报告，保留原始值，不伪造关联或静默跳行。

旧 `sessions.source` 保存显示器的 JSON 表达，`observations.display` 保留原字符串。暂存导入连接在事务外关闭 `foreign_keys`，导入后用 `foreign_key_check` 报告保留的源孤儿行。只有可逐条追溯到源快照的孤儿例外才允许通过校验，正式写连接始终启用外键。

旧时间线还读取 `lifecycle.jsonl`、`foreground-events.jsonl`、`context-samples.jsonl`、`observation-context.jsonl`、`observation-continuation.jsonl` 和 `uia-status.jsonl`。迁移保留其会话归属、相对位置及原始字节；只读适配器优先用旧证据重建区间和缺口，SQLite 观察行仅提供截图证据。其他旧产品数据（例如独立的手动来源库）不属于此捕获库 Schema 的迁移范围。

在线读取用 SQLite URI `mode=ro` 与 `query_only`。活动 WAL 必须通过 `mode=ro` 读取且源目录须由文件系统保证零写入，否则使用授权产生的一致性快照。无 WAL 分支可使用 `mode=ro&immutable=1`，前提是能证明源在读取期间静止，并在打开前后确认 WAL 均未出现。迁移在新目录暂存，校验行数、主键、原始字段、文件哈希和 FTS 完整性后发布。重跑按源快照身份核对，避免覆盖已新增的 v2 数据。M1 使用合成 v1 WAL/PNG/失败记录样本验收。
