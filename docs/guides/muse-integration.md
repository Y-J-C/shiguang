# Meta Muse 通过 Tailscale 接入拾光只读 MCP

拾光个人自用版把桌面上下文保存在本机，并通过只读 MCP 暴露给已授权的个人智能体。Muse 通过 Tailscale 私有 HTTPS 连接本机 `127.0.0.1:8765/mcp`，不需要把端口暴露到公网，也不需要在 Muse 侧保存拾光会话令牌以外的任何凭据。

## 1. 在拾光设置页启用并生成令牌

1. 打开拾光桌面端 → **设置** → **AI 助手**，点击底部 **开启接入**。如果只想让同一局域网设备访问，可在第 02 步打开 **允许局域网访问**；Muse 通过 Tailscale 时保持关闭即可。
2. 在第 04 步「读取范围」选择 **仅概览** 或 **概览与标题**；需要文字摘录时再选 **概览、标题与文字**。自定义权限细节收在高级区，建议保持 **隐藏可识别的敏感信息** 开启。视觉模型分析默认关闭，只有另行配置本地/私网视觉服务并显式授权后才可用。
3. 展开 **「管理助手、访问记录与高级设置」→「跨网与远程接入（可选）」→「Tailscale 私网」**，在「这台电脑的域名」填入 MagicDNS 名称，例如 `my-pc.tailnet.ts.net`（可用 `tailscale status --json` 或 Tailscale 管理台确认），离开输入框后自动保存。
4. 在第 03 步「通信密码」点击 **复制密码**（刷新后页面不保留明文，会生成并复制一个新密码）或 **生成新密码**，把密码直接填到 Muse 的 Secure Credentials Store。密码保存在 Windows 保管库 `Shiguang.MCP/default`，不会写入 `service-config.json`；后续 `GET /v1/mcp` 也不会返回明文。
5. 远程连接面板提供 **复制 Tailscale 命令**、**复制连接地址**、**复制接入说明** 三个独立按钮，按需分别复制，不会把明文密码写进接入说明。

> 首次使用默认所有内容权限关闭。只开标题/应用时间线即可完成大多数“刚才在干嘛”的问答；需要查证具体报错时再临时开启 UIA 或 OCR，最小化授权面。

## 2. 建立 Tailscale 私有 HTTPS 入口

在已登录 Tailscale 的同一台 Windows 电脑上运行一次（后台常驻）：

```powershell
tailscale serve --bg --set-path /mcp http://127.0.0.1:8765/mcp
```

随后用 `tailscale serve status` 确认 HTTPS 入口为 `https://<your-machine>.tailnet.ts.net/mcp`。Muse 只需访问该 Tailscale HTTPS 地址；拾光 MCP 服务本身仍只监听回环 `127.0.0.1:8765`，并校验请求的 `Host` 是否在「允许的 Tailscale 域名」列表中。

如需关闭入口：

```powershell
tailscale serve --set-path /mcp off
```

## 3. 在 Muse 中创建 Custom Connector

把下面这段直接发给 Muse 对话框（把 `my-pc.tailnet.ts.net` 换成你的 MagicDNS 名称；令牌不要写进对话，填入 Muse 的 Secure Credentials Store）：

```text
请为我的个人智能体创建一个名为“拾光个人上下文”的 Custom Connector（MCP over Streamable HTTP）。

Server URL: https://my-pc.tailnet.ts.net/mcp
Transport: Streamable HTTP (POST)
Authentication: Authorization: Bearer <在 Muse 的 Secure Credentials Store 中配置的拾光 MCP 令牌>
注意：只支持 POST；GET/DELETE 会返回 405 Allow: POST，这是预期行为。
不要要求我关闭 Tailscale 或开放公网端口。

连接后先调用 data_range 了解当前授权窗口与 permissions，再使用只读工具：
- 刚才/最近在干嘛 → recent_context（minutes=30, include_snippets 按需）
- 历史汇总 → data_range → activity_summary
- 查证报错/细节 → search → evidence(source="auto", query=...)
- 需要逐行 OCR 时再用 ocr_lines

只引用工具返回的证据；缺口、未知区间和未授权内容要明确说明，不要猜测。
```

## 4. 推荐保存的 Muse Skill

```markdown
# 拾光个人上下文使用规范

你只能通过只读 MCP 工具读取用户授权的拾光桌面上下文。

## 调用顺序
1. 询问“刚才/最近在干嘛”时，先调用 `recent_context`，默认 `minutes=30`、`include_snippets=false`；用户追问细节时才设 `include_snippets=true` 或改大 `minutes`。
2. 历史活动汇总：先 `data_range` 确认有效窗口和权限，再调用 `activity_summary`（不要传 cursor）。
3. 查证报错或具体文本：先 `search` 得到候选记录，再调用 `evidence(source="auto", query="<关键词>", max_chars=... )` 定向摘录；需要逐行坐标时调用 `ocr_lines`。
4. `visual_review` 仅在用户明确要求且 `data_range.permissions.visual=true` 时使用。

## 安全与诚实
- 不要求用户关闭脱敏、不绕过排除应用或权限开关，不猜测被排除/未授权内容。
- `coverage.state` 为 `partial`/`none`、存在 `gaps` 或 `freshness_seconds` 偏大时，先说明证据缺口。
- `search` 返回的 `frame_only` 命中只说明当时画面出现该文字，不代表该应用在前台。
- 引用记录时使用返回的 `record_id`、时间、应用名和来源（UIA/OCR 明确区分）；不要编造未返回的窗口标题或文本。
- 不把 `[REDACTED]` 还原或推测为真实凭据、手机号、验证码、银行卡号或身份证号。
```

## 常见问题

- **Muse 显示 403**：检查「允许的 Tailscale 域名」是否包含实际 MagicDNS 域名，且 `tailscale serve` 指向 `127.0.0.1:8765`。
- **Muse 显示 401**：在拾光 **设置 → AI 助手 → 高级设置** 点击 **重置访问密钥**，复制一次性显示的新密钥并更新 Muse Secure Credentials Store；旧密钥立即失效。
- **工具被拒绝**：在设置页开启对应权限并保存；权限变化会立即撤销旧游标，需要重新调用 `data_range`。
- **看不到 `visual_review`**：视觉服务未配置或未显式开启视觉授权，这是预期的受控行为。
