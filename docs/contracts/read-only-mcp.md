# 只读 MCP 服务契约

拾光提供标准只读 MCP Server，供 OpenClaw、Muse、Codex、Claude 等外部个人智能体接入。服务默认关闭，零云端强制绑定。Muse 可通过 Tailscale 私有 HTTPS（`tailscale serve`）访问本机 `127.0.0.1:8765/mcp`，见 [Muse 接入指南](../guides/muse-integration.md)。

服务保持 schema v1 的 `schema_version:1`、`dataset`（`shiguang-local-capture-v1` 或 `shiguang-synthetic-v1`）与 `dataset_label_source:"operator"`。启用后 `GET/PUT /v1/mcp` 在原有 `{enabled, url}` 基础上附带 `local_url`、`lan_urls`、`config`、`token_configured`、`token_state`（`configured/missing/unavailable`）与最近 20 条内存审计 `recent_calls`（仅 `at/tool/status/error_code`，绝不含查询、响应或令牌）；`url` 为当前主绑定地址（未启用时为 `null`），`local_url` 为本机回环地址，`lan_urls` 仅列出当前实际监听成功的普通局域网地址。首次开启且保管库无记录时，`PUT /v1/mcp` 会幂等生成并保存密钥，并在该次响应中一次性返回 `generated_token`，后续 `GET` 不再返回明文。范围和数据集由操作者显式指定。滑动窗口实时裁剪，最长单次查询 24 小时。时间带时区，区间右开；分页 `limit` 默认 10、范围 1–25，`cursor` 默认空串并绑定查询。

`tools/list` 的工具描述不声明 `outputSchema`。成功的 `tools/call` 返回 `isError: false` 和单个 `content` 文本块，`content[0].text` 是完整的 JSON 字符串。响应省略 `structuredContent`。

| 工具 | 输入 | 返回语义 |
| --- | --- | --- |
| `data_range` | 无 | 授权窗口、首末帧时间、`latest_observed_at`、`permissions` 与数据状态；帧边界不证明连续采集 |
| `recent_context` | `minutes?,max_segments?,include_snippets?` | 最近 5–180 分钟的覆盖、应用聚合、最近活跃区间和代表帧；可选脱敏简短摘录 |
| `timeline` | `start,end,limit,cursor` | 前台区间、`foreground_evidence`、`frame_evidence`、覆盖、缺口和有效边界 |
| `search` | `query,start,end,limit,cursor` | 1–100 字符字面匹配，保留应用命中与 `frame_only/frame_text` 截图命中 |
| `evidence` | `record_id,source?,query?,max_chars?` | 采集时间、来源、尺寸、OCR/UIA 状态；默认 `source:"ocr"` 兼容旧 320 字符行为；`uia`/`auto` 与 `query` 支持定向摘录 |
| `ocr_lines` | `record_id,region?,limit,cursor` | 原序 OCR 文本、原图坐标与置信度，可按原图像素或归一化区域过滤 |
| `visual_review` | `record_id` | 可选本地/私网视觉复核，仅返回结构化状态与受控摘要 |
| `activity_summary` | `start,end,max_segments?,max_anchors?` | 有界覆盖、应用聚合、代表区间和 OCR 锚点 |

`timeline` 的 `items` 每条包含 `interval_id,start,end,state,foreground_app,foreground_evidence,frame_evidence`。帧证据为 `{id,at,ocr_status,source}`。顶层包含 `coverage,gaps,effective_start,effective_end,coverage_limits,no_data_reason,database_verified,next_cursor`。`search` 的每条为 `interval_id,start,end,state,foreground_app,match,frame_ids`，顶层包含 `coverage,effective_start,effective_end,coverage_limits,text_search_status,next_cursor`。

`ocr_lines.region` 为 `{left,top,right,bottom,unit}`，默认 `pixels`，可用 `normalized`，须为原图内正面积矩形。`items` 每条为 `{line_order,text,box,confidence}`，`line_order` 从 1 开始，过滤后保留原编号。游标为不透明值，查询或结果变化时失效。

服务不注册 `get_image`，`images_enabled` 固定为 false。逐请求核验当前授权和记录范围。`Scope` 在原有 `dataset/fixed/hours/text` 上扩展 `allow_titles/allow_uia/allow_ocr/allow_ocr_lines/allow_visual/max_excerpt_chars/excluded_apps/excluded_title_keywords/redacted_keywords/use_default_exclusions/redact_sensitive`；未显式设置的文字权限默认跟随 `text`，`allow_visual` 默认 `false`。所有工具先按默认敏感应用/窗口标题及用户追加规则剔除记录；按 `record_id` 查询被排除记录时返回与不存在一致的不可用错误。所有返回的窗口标题、UIA/OCR 摘录、`ocr_lines` 和视觉摘要均统一脱敏；`allow_titles=false` 时不返回窗口标题。UIA 与截图 OCR 保持来源区分，不能把新 UIA 文本标为 `full_screen_ocr`。

## 最近上下文（`recent_context`）

基于服务端当前时钟取 `[now - minutes*60_000, now]` 并按授权滑动窗口裁剪。`minutes` 默认 `30`（5–180），`max_segments` 默认 `8`（1–20），`include_snippets` 默认 `false`。返回 `effective_start/effective_end/latest_observed_at/freshness_seconds`、`coverage`、`applications`（前台时长降序前 8）、`latest_segments`（按最近结束时间优先选 `max_segments` 个活跃区间，再按时间升序输出，避免漏掉刚发生的短暂报错窗口）和 `recent_anchors`。仅当 `include_snippets=true` 且获 `allow_uia` 或 `allow_ocr` 时，锚点附带脱敏简短摘录并明确 `excerpt_source: "uia"|"ocr"` 与 `redacted`。`permissions` 始终返回当前布尔权限摘要。

## 定向证据摘录（`evidence`）

`source` 为 `ocr`（默认）、`uia` 或 `auto`；`uia` 需 `allow_uia`，`ocr` 需 `allow_ocr`。`query` 为 1–100 字符字面关键词（大小写不敏感），在所选文本中定位首次命中并围绕命中截取上下文。`max_chars` 为 100–2000 的整数，最终裁剪到 `min(max_chars, scope.max_excerpt_chars)`；未传 `query` 且未传 `max_chars` 且 `source="ocr"` 时保持旧调用 320 字符行为。返回保留原有字段，并附加 `excerpt_source`、`has_uia`、`has_ocr`、`matched`、`truncated_before`、`truncated_after`、`redacted`。

## 有界活动概览

先调用 `data_range` 确认授权范围，再调用 `activity_summary`。时间参数沿用 `timeline` 的范围规则。`max_segments` 默认 12（1–25），`max_anchors` 默认 8（1–20），两者都要求整数。调用无需 `cursor`，结果无 `next_cursor`。

按开始时间、结束时间、区间 ID 排序后裁剪到有效窗口，先到的区间占据重叠时段，相邻的同应用同标题区间合并。`coverage.state` 为 `full`、`partial` 或 `none`。窗口、缺口总量和前台总量分别累加毫秒后向下取整，再通过减法计算覆盖和未知秒数。`coverage.unknown_ranges` 和 `gaps` 分别按时间返回至多 `max_segments` 条，同时提供各自的总数和截断标记。

`applications` 按前台毫秒数降序列出前 8 个应用。同长按应用名排序。`segments` 选择最长区间，再按时间排列并编号 `s1` 起。`anchors` 在每个入选区间选一帧，按区间顺序编号 `a1` 起。只有已获文字权限的完成态帧可返回至多 320 字符的摘录。

## 本地/私网视觉复核

经批准的视觉目标使用 `qwen3.8` OpenAI `/chat/completions` 协议。媒体适配器接受已登记的 v1 PNG 和 v2 JPEG，校验根目录、文件格式及原始尺寸后统一输出最长边 1280 像素的 JPEG。`messages[].content` 包含 `text` 和 `image_url` 数据 URI，`stream:false`，`max_tokens` 默认 `256`（可配置至 `64–4096`，并支持可选 `enable_thinking` 布尔值透传 `chat_template_kwargs`）。仅配置 API Key 时添加 Bearer。解析 `choices[0].message.content` 的字符串或文本块及可选 `<think>` / 围栏，提取 JSON `summary`，限制 600 字符，拒绝路径、凭据和编码数据。超时和不可用返回结构化状态。禁代理环境继承和重定向。

公网视觉目标仅允许 HTTPS；回环、RFC1918 与 `100.64.0.0/10` 私网目标可用 HTTP/HTTPS。远程或私网图像传输默认关闭，须显式 `--allow-remote-vision`（或配置 `allow_remote: true`）。需要 Bearer 时使用 `--vision-vault-key`（或 `vault_key: true`），密钥存放在 Windows 保管库逻辑服务 `Shiguang.Vision`，账号为完整入口 URL 的 UTF-8 SHA-256 十六进制值。

## 绑定、鉴权与配置

只读 MCP 服务默认关闭，首次启用由用户主动操作；一旦 `service-config.json` 中保存了 `mcp.enabled: true`，托管模式重启会自动恢复启用并绑定监听。若自动恢复失败（如端口占用、缺少令牌或保管库不可用），引擎仍正常启动，不覆盖磁盘上的 `enabled: true`，`GET /v1/mcp` 通过 `restore_error` 暴露非致命错误码。即使尚无 `service-config.json`，托管模式也会初始化默认关闭的本地配置（`127.0.0.1:8765/mcp`、`shiguang-local-capture-v1`、24 小时、所有内容权限关闭、默认敏感排除和脱敏开启、Windows 保管库令牌 `Shiguang.MCP/default`）。可配置内网/回环监听地址（`--mcp-host`，仅允许回环或私网 IPv4，禁止 `0.0.0.0` 与公网地址）、端口（`--mcp-port`）、路径（`--mcp-path`）、允许的 `Host` 列表（`--mcp-allowed-host`，Tailscale 场景填 `*.tailnet.ts.net` 域名）、自定义令牌头（`--mcp-auth-header`，同时兼容 `Authorization: Bearer`），以及从 Windows 保管库逻辑服务 `Shiguang.MCP`（账号 `default`）按需读取令牌（`--mcp-vault-token`）。`mcp.allow_lan` 默认 `false`；开启后在保留主回环监听的同时，对本机探测到的普通 RFC1918 局域网 IPv4（`10/8`、`172.16/12`、`192.168/16`）在同一端口增加监听，并自动放行对应的 `Host`。公网地址、`0.0.0.0` 与 `100.64.0.0/10`（Tailscale/CGNAT）不会被自动绑定；关闭开关或关闭 MCP 会立即回收局域网监听器，单个局域网监听绑定失败不影响回环监听。

仅对 `POST` 开放 MCP JSON-RPC；鉴权后的 `GET` 与 `DELETE` 返回 HTTP `405` 并带 `Allow: POST`。`initialize` 的 `instructions` 引导优先使用 `recent_context` 回答“刚才/最近在干嘛”，历史汇总用 `data_range → activity_summary`，查证报错/细节用 `search → evidence(source="auto", query=...)`。`visual_review` 必须显式 `allow_visual=true` 且视觉服务已配置，否则在 `tools/list` 受控隐藏并在调用时拒绝；`data_range.permissions.visual` 明确反映当前授权。

显式非机密配置可通过 `%LOCALAPPDATA%\Shiguang\service-config.json`（或 `SHIGUANG_SERVICE_CONFIG`）或 `--service-config` 提供，仅接受 `mcp`、`vision` 与 `capture` 三节；未配置的默认值为关闭。`vault-set --service Shiguang.MCP --account default` 可安全写入 MCP 令牌，`vault-set --service Shiguang.Vision --vision-endpoint <url>` 可写入视觉密钥，二者均不回显密钥。
