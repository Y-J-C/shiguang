# 本地 HTTP API 契约 v1

引擎使用 `127.0.0.1` 和由系统分配的端口。启动握手经私有通道交付地址与每次启动新生成的 256 位随机 Bearer Token，进程内复用至退出。所有业务接口都检查 `Authorization: Bearer <token>`、Host 和允许的桌面来源。凭据不进 URL、进程参数、日志或持久缓存。

Tauri 主窗口使用本地 IPC 命令 `runtime_handshake` 读取 `{baseUrl, token, captureExclusion, startupError, dataDir, dataDirFromEnv}`，其中 `baseUrl` 对应引擎握手的 `url`，`dataDir` 是当前生效的数据目录绝对路径，`dataDirFromEnv` 表示该目录是否由 `SHIGUANG_DATA_DIR` 环境变量覆盖。实时防录屏状态为 `{"status":"enabled"}`、`{"status":"disabled"}` 或 `{"status":"failed","code":错误码}`。引擎启动失败时返回防录屏状态、数据目录及启动错误。浏览器仍支持 `window.__SHIGUANG_RUNTIME__` 注入或手动输入握手。

主窗口调用 `set_capture_exclusion` 并传入 `{enabled: boolean}`，即时应用窗口防录屏设置并返回最新状态。Windows API 调用失败时返回 `failed` 和错误码。偏好文件默认位于 `%LOCALAPPDATA%\Shiguang\desktop-prefs.json`，可通过 `SHIGUANG_PREFS_PATH` 覆盖。文件缺失或无效时默认开启。

偏好文件字段为 `{"hideWindowFromCapture": boolean, "dataDir"?: string}`。`hideWindowFromCapture` 缺失时默认 `true`，旧版仅含该字段的文件保持兼容；写入任一字段时保留另一字段。数据目录解析优先级为：非空 `SHIGUANG_DATA_DIR` 环境变量、偏好文件中的非空绝对路径 `dataDir`、默认 `%LOCALAPPDATA%\Shiguang\data`。

主窗口调用 `set_data_dir` 并传入 `{newDir: string, migrate: boolean, removeOld: boolean}`，由后台阻塞线程执行安全切换，返回最新 `{baseUrl, token, captureExclusion, dataDir, dataDirFromEnv, migratedFiles?, cleanupWarning?}`。环境变量覆盖期间拒绝修改；新目录必须是非空绝对路径，不能与当前目录相同或互为父子目录，必须可创建可写，且 `migrate: true` 时目标目录已有 `context.sqlite3` 会拒绝覆盖。迁移会先优雅停止当前引擎，复制 `context.sqlite3` 及可选 `-wal`/`-shm`、`frames/`（跳过废弃 `personal.sqlite3` 与可重建的 `thumbnails/`），校验数据库字节数以及 `frames/` 文件数和字节数；复制或新目录启动失败时保留旧目录并尝试恢复旧引擎。新引擎启动成功后原子保存 `dataDir`，按 `removeOld` 清理旧目录的数据文件，若清理被占用则保留新目录并在 `cleanupWarning` 中提示。

桌面壳以 `serve --managed --enable-capture --exclude-pid <桌面进程PID>` 运行引擎，若存在显式非机密服务配置文件 `%LOCALAPPDATA%\Shiguang\service-config.json`（或 `SHIGUANG_SERVICE_CONFIG`），则额外传入 `--service-config <路径>`；通过私有 stdout 读取单行握手，保持 stdin 打开。`--exclude-pid` 可重复传入正整数。首次无配置时引擎为 `stopped`、只读 MCP 关闭；收到开始请求后采集。托管模式启动时会恢复 `service-config.json` 中保存的用户状态：`capture.enabled: true` 时在握手后、服务循环前安全开始采集（不重写配置），`mcp.enabled: true` 时在握手前安全启用只读 MCP。恢复失败（如 `port_in_use`、`missing_token`、`vault_unavailable` 或系统错误）不会导致引擎退出，也不会把磁盘上的 `enabled: true` 抹成 `false`；MCP 保持 `enabled: false` 并通过 `GET /v1/mcp` 的 `restore_error` 暴露非致命失败码。退出或切换数据目录时桌面端请求 `POST /v1/capture/stop?persist=false` 排空 OCR 队列，再关闭 stdin 使引擎退出；该停机排空绝不会覆盖用户保存的 `capture.enabled: true`。托管模式不读取旧运行目录或随机环境变量。默认允许 `localhost`、`127.0.0.1` HTTP(S) 开发来源，以及 `http://tauri.localhost`、`https://tauri.localhost`、`tauri://localhost`。`--desktop-origin` 可进一步限定开发来源。

JSON 为 UTF-8，wire 字段采用 snake_case。Unix 时间为毫秒，区间 `[start_ms,end_ms)`。本地日期为 `YYYY-MM-DD` 并带 IANA 时区；分页 `cursor` 为不透明字符串，`next_cursor` 无后页时为 null。列表按时间和 ID 稳定排序，游标绑定查询条件。默认 50 条，上限 100。

| 方法与路径 | 输入 | 输出 |
| --- | --- | --- |
| GET `/v1/health` | 无 | `Health {status: "ready" \| "scaffold", version, has_observations?, capture_enabled?, mcp_enabled?, onboarding_required?}`；`onboarding_required` 仅在尚无历史观察记录、未开启采集且未开启 MCP 时为 true，供首次三步引导决定是否展示 |
| GET `/v1/capture` | 无 | `CaptureState {state: "stopped" \| "running" \| "draining", paused?, pause_reason?, paused_app?, error?}` |
| POST `/v1/capture/start` 与 `/v1/capture/stop` | `stop` 支持可选查询参数 `persist=true|false|1|0`（默认 `true`） | `CaptureState`，重复请求返回当前态；`start` 成功后原子写入 `capture.enabled=true`，显式 `stop` 写入 `capture.enabled=false`；`persist=false` 仅排空/停止运行态而不改写用户偏好，其他取值返回 `400 invalid_request` |
| GET `/v1/capture/displays` | 无 | `CaptureDisplays {mode, selected_displays, displays}`，读取当前物理显示器、主屏/方位、友好型号与选中状态；`all` 模式所有已连接屏幕 `selected` 为 true |
| PUT `/v1/capture/displays` | `{mode: "all" \| "selected", selected_displays?: string[]}` | 校验后即时更新并同步运行中的采集过滤，原子写入 `service-config.json` 的 `capture` 节（保留 `mcp` 与 `vision`），返回最新 `CaptureDisplays`；`selected` 模式空选择返回 `400 invalid_request` |
| GET `/v1/capture/game-mode` | 无 | `{enabled: boolean, apps: string[], paused: boolean, pause_reason: "game" \| "manual" \| null, paused_app: string \| null}` |
| PUT `/v1/capture/game-mode` | `{enabled?: boolean, apps?: string[]}` | 校验应用名单（去重保序、最多 100 项、非空且不含 NUL）后即时热更新运行中的采集并原子写入 `service-config.json` 的 `capture` 节；至少提供一个字段，保留 `capture.enabled/display_mode/selected_displays`、`mcp` 与 `vision` |
| POST `/v1/capture/pause` | 空 body 或 `{duration_minutes?: int \| null}`，时长 1–1440 分钟或 null 表示直到手动恢复 | 暂停运行中的采集；返回最新 `CaptureState`，停止态直接返回当前态；不改写 `capture.enabled` |
| POST `/v1/capture/resume` | 空 body 或 `{}` | 恢复运行中的采集并返回 `CaptureState`；停止态直接返回当前态；若当前是游戏自动暂停，会临时忽略该游戏进程直到它退出 |
| GET `/v1/timeline` | `date, timezone, cursor?, limit?` | `Page<Segment>` |
| GET `/v1/timeline/day` | `date, timezone` | `TimelineDay {segments: Segment[], frames: Frame[]}`，单次返回全天数据 |
| GET `/v1/frames` | `start_ms, end_ms, cursor?, limit?` | `Page<Frame>` |
| GET `/v1/frames/{id}` | 无 | `FrameDetail`，不存在返回 404 |
| GET `/v1/frames/{id}/thumbnail` | 无 | `image/jpeg`，`Cache-Control: no-store` |
| GET `/v1/frames/{id}/image` | 无 | 原始 JPEG / PNG，`Cache-Control: no-store`，`X-Content-Type-Options: nosniff`；图像缺失或格式不符时返回 `404` |
| GET `/v1/search` | `query, start_ms?, end_ms?, app_name?, cursor?, limit?` | `Page<SearchHit>` |
| GET `/v1/mcp` | 无 | `McpState {enabled, url, local_url?, lan_urls?, config?, token_configured?, token_state?, recent_calls?, restore_error?}`，未启用时 `url` 为 `null`，`local_url` 始终给出本机回环地址，`lan_urls` 仅包含当前实际监听成功的普通局域网地址；`token_state` 为 `configured/missing/unavailable`；`restore_error` 仅在托管启动恢复失败时出现（如 `port_in_use`、`missing_token`、`vault_unavailable`）；旧调用方只读 `enabled/url` 兼容 |
| PUT `/v1/mcp` | `{enabled?, allow_lan?, window_hours?, allow_titles?, allow_uia?, allow_ocr?, allow_ocr_lines?, allow_visual?, excluded_apps?, allowed_hosts?, redact_sensitive?, port?, ...}`，`port` 允许 `1024–65535`（`0` 仅用于内部测试） | `McpState`，校验后热更新运行中 `Service` 并原子写回非机密 `service-config.json`（仅在提供配置路径时）；启用带 `vault_token` 的服务时若保管库无记录，会幂等准备高熵密钥并在响应中一次性附带 `generated_token`（`GET` 与配置文件永不返回明文）；主机或端口变更时先绑定并自检候选监听器，成功后才替换旧监听器并持久化，失败保留原监听器与原配置并返回 `port_in_use` 或 `port_forbidden`；`allow_lan=true` 在保留本机回环监听的同时仅额外绑定当前普通 RFC1918 局域网 IPv4，不绑定公网地址或 `0.0.0.0`，关闭开关或关闭 MCP 时立即回收局域网监听器；单个局域网监听绑定失败不中断回环监听 |
| POST `/v1/mcp/diagnose` | `{url?: string, agent_id?: string}`，均可选；默认诊断本机当前 MCP 服务 | `{ok, url, steps, conclusion, error_code}`，真实执行 `GET` → `POST initialize` → `notifications/initialized` → `tools/list` → `data_range` → `recent_context`；`url` 仅允许本机回环地址或 `allowed_hosts` 白名单中的 HTTPS 远程地址，防止 SSRF；指定 `agent_id` 时由后端从本地保管库读取对应凭据，不接受前端明文令牌，响应不回显令牌；`steps` 为 `{id, label, status: "ok" \| "failed" \| "skipped", detail, code?}`，`GET` 返回 `405` 视为正常并继续协议检测 |
| POST `/v1/mcp/token/rotate` | 空 JSON 对象 `{}` | `{token, token_configured}`，一次性返回新生成的高熵令牌并存入 Windows 保管库 `Shiguang.MCP/default`；明文不进 `GET /v1/mcp`、JSON 或日志 |

`CaptureState` 可附带 `error`，值为本次采集会话最近一次采集或 OCR 错误类别。停止请求排空期间可查询到 `draining`。暂停期间 `state` 保持 `running` 并附带 `paused: true`、`pause_reason: "game" | "manual"`；游戏自动暂停时 `paused_app` 为触发暂停的应用名。

`CaptureDisplays` 中的显示器按主屏优先、再按 `(left, top, id)` 稳定排序，`label` 依次为 `屏幕 1`、`屏幕 2`…；`position` 为主屏 `主屏` 或相对主屏中心的 `左侧/右侧/上方/下方`。`selected_displays` 中当前未连接的 ID 会追加在列表末尾，返回 `connected: false`、`selected: true`、`width/height: 0`、`label: "未连接屏幕"`，便于用户保留等待插回或取消勾选。采集引擎在所选屏幕全部临时断开时跳过本轮抓帧且不进入错误状态，屏幕插回后自动恢复。`capture` 节格式为 `{display_mode: "all" | "selected", selected_displays: string[], enabled: boolean, game_mode_enabled: boolean, game_mode_apps: string[]}`；旧配置缺少 `enabled` 时按 `false` 兼容，缺少 `game_mode_enabled` 时按 `true` 兼容，缺少 `game_mode_apps` 时按空列表兼容；启用 `selected` 时至少需要一项，更新显示器或游戏模式会保留其余字段并保留 `mcp`、`vision` 节。

游戏模式开启时，采集循环按约 1.5 秒节流或在前台变化时识别游戏（自定义应用、常见游戏库与内置网游/FPS 进程、Windows 独占全屏 D3D），命中后暂停采集、摘除 Raw Input 监听、清空待识别队列并将 OCR 模型驻留显存释放；游戏进程仍存活时 Alt+Tab 到其他窗口继续保持暂停，只有触发暂停的游戏进程退出且前台没有另一个游戏才自动恢复。关闭 `game_mode_enabled` 或手动恢复会立即结束游戏暂停。

`Page<T>` 含 `items: T[]` 和 `next_cursor: string|null`。`Segment` 含字符串 `id`、整数 `start_ms/end_ms`、可空 `app_name/window_title` 和 `state`（`foreground` 或 `unknown`）。`Frame` 含整数 `id/start_ms/end_ms/width/height`、字符串 `ocr_status` 和可空 `app_name/window_title`。`SearchHit` 含 `frame`、`source`（`app/title/uia/ocr`）和纯文本 `snippet`，客户端按文字渲染。

`Frame` 另含可空 `display`，为采集时的显示器标识；时间线在多屏日期下可按该字段筛选，单屏日期不展示筛选控件。

`GET /v1/timeline/day` 的 `segments` 和 `frames` 按时间与 ID 稳定排序；若 `Accept-Encoding` 含 `gzip` 且 JSON 响应体大于 1024 字节，响应带 `Content-Encoding: gzip` 与 `Vary: Origin, Accept-Encoding`。HTTP/1.1 连接可复用，CORS 预检返回 `Access-Control-Max-Age: 600`。

`FrameDetail` 包含全部 `Frame` 字段，以及 `ui_text`（UIA）、`ocr_text`（OCR）、`trigger_kind`、`ocr_decision`、`error`。`ui_text`、`trigger_kind` 和 `ocr_decision` 可为 null。`ocr_text` 和 `error` 在无内容时为空字符串。

普通错误返回 `{code,message}`：无有效凭证为 401，权限拒绝 403，资源缺失 404，参数错误 400，服务未就绪 503。保管库不可用返回 `vault_unavailable`，监听端口被其他程序占用（Windows `10048`）返回 `port_in_use` 并提示可改用其他端口，端口被系统保留或权限受限（Windows `10013`）返回 `port_forbidden` 并提示改用 `1024–65535` 范围内的其他端口，首次准备密钥失败返回 `missing_token`；上述服务错误均附中文可操作提示，不会主动结束其他进程。

只读 MCP 服务通过独立的 `POST /mcp`（或配置的挂载路径）提供 JSON-RPC 接口，使用 Bearer 或配置的自定义令牌头；服务关闭时监听端口释放，启用后授权撤回会立即取消在途读取。工具契约见[只读 MCP](read-only-mcp.md)。

`/v1/mcp` 的配置摘要仅含非机密字段：`host/port/path/allow_lan/window_hours/allow_titles/allow_uia/allow_ocr/allow_ocr_lines/allow_visual/excluded_apps/allowed_hosts/redact_sensitive`（以及默认排除、摘录上限等）。`allow_lan` 是普通局域网 IPv4 自动双监听的开关，默认 `false`；它不会把 `100.64.0.0/10`（Tailscale/CGNAT）当作局域网地址，既有的 Tailscale Serve 与 `allowed_hosts` 用法保持不变。权限变更立即撤销旧游标；主机、端口或 `allow_lan` 变化在启用态采用补偿式安全切换：先绑定并自检候选监听器，成功后才替换旧监听器并持久化，失败时原监听器继续服务且旧配置不变。`recent_calls` 为最近最多 20 条纯元数据审计 `{at, tool, status, error_code?}`，不记录参数、关键词、响应正文或令牌。`token/rotate` 仅存在于本机桌面控制 API，不在 MCP 监听端口暴露。保管库读取明确无记录时 `token_state` 为 `missing`；发生 I/O 或系统错误时为 `unavailable`，此时不会覆盖已有密钥并返回 `vault_unavailable`。`/v1/mcp/diagnose` 仅受本地会话 Bearer 令牌保护，不在 MCP 监听端口暴露；对 `401/403/404/POST 405/502/503/504`、TLS 证书与域名错误、连接超时、连接失败以及“连接正常但暂无记录”分别给出结构化步骤与中文结论。
