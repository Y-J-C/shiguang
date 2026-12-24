# 拾光远程连接向导与信任边界

拾光个人自用版的桌面记录默认保存在本机，MCP 服务只监听回环地址（默认 `127.0.0.1:8765/mcp`）。主画面是「安装 Skill → 连接地址 → 通信密码 → 读取范围」四步卡；同一局域网可在第 02 步直接打开「允许局域网访问」。更完整的本机一键接入与远程通道收在 **「管理助手、访问记录与高级设置」** 折叠区里，所有远程通道都只暴露 MCP 路径，不转发 `/v1/*` 本机管理接口，独立 Agent 凭据与权限仍由本机引擎校验。

## 四种通道

| 通道 | 适用场景 | 信任边界 |
| --- | --- | --- |
| 本机直连 | 同机 Codex、Claude Code、Cursor、OpenClaw | 连接留在本机回环，配置中不保存明文密钥 |
| Tailscale 私网 | 同一 Tailnet 内个人跨设备助手 | 节点间 WireGuard 端到端加密，仅私网可用 |
| 自有云服务器 `frp + Caddy` | 拥有云服务器和域名的用户 | HTTPS 在自有服务器终结，服务器可处理明文 |
| Cloudflare Tunnel | 不想直接开放本地端口的用户 | 公开 HTTPS 经 Cloudflare 边缘处理，可选配 Cloudflare Access |

连接方式不会改变助手自身的数据处理方式：本机或远程助手若把查询结果提交给其云模型，返回数据仍会离开电脑。

## 1. 本机直连

- 在「查看安装指引」或高级区的「跨网与远程接入」中选择「本机直连」，自动检测已安装的助手，一键写入独立授权与桥接配置；失败可一键还原。
- 浏览器预览或无法自动接入时，可复制对应客户端的 `mcpServers` 手工配置，配置文件中不保存明文访问密钥。
- 本机桥接自动读取拾光最新端口，修改服务端口后无需手改桥接配置。

## 2. Tailscale 私网

1. 在已登录 Tailscale 的电脑上运行：

   ```powershell
   tailscale serve --bg --set-path /mcp http://127.0.0.1:8765/mcp
   ```

2. 展开 **「管理助手、访问记录与高级设置」→「跨网与远程接入（可选）」→「Tailscale 私网」**，填写这台电脑的 MagicDNS 域名（例如 `my-pc.tailnet.ts.net`），自动写入 `allowed_hosts`，生成 `https://my-pc.tailnet.ts.net/mcp`。
3. 在助手中配置该 HTTPS 地址与 Bearer 密钥（密钥来自第 03 步「通信密码」，不写入说明文本）。局域网设备则直接使用第 02 步开启「允许局域网访问」后显示的地址。

**信任边界**：Tailscale 节点间使用 WireGuard 端到端加密，仅限同一私网内助手使用。向导不会自动开启公网 Funnel；只支持公网 HTTPS 的云端连接器无法直接访问普通私有 Serve 地址。

## 3. 自有云服务器 `frp + Caddy`

```text
远程助手 ── HTTPS ──▶ 自有服务器 Caddy ── 本机回环 ──▶ frps 127.0.0.1:中转端口
                                                         │ 经过证书验证的 TLS 隧道
                                                         ▼
                                                  拾光电脑 frpc ── 本机回环 ──▶ 127.0.0.1:8765
```

向导输入自有域名与中转端口后生成三份模板，均不含真实密钥：

### `frps.toml`

```toml
bindPort = 7000
proxyBindAddr = "127.0.0.1"
allowPorts = [{ single = 18765 }]

auth.method = "token"
auth.token = "<REPLACE_WITH_STRONG_FRP_TOKEN>"

transport.tls.force = true
transport.tls.certFile = "/etc/frp/server.crt"
transport.tls.keyFile = "/etc/frp/server.key"
transport.tls.trustedCaFile = "/etc/frp/ca.crt"
```

### `frpc.toml`

```toml
serverAddr = "shiguang.example.com"
serverPort = 7000

auth.method = "token"
auth.token = "<REPLACE_WITH_STRONG_FRP_TOKEN>"

transport.tls.enable = true
transport.tls.trustedCaFile = "/etc/ssl/certs/ca-certificates.crt"
transport.tls.serverName = "shiguang.example.com"

[[proxies]]
name = "shiguang-mcp"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8765
remotePort = 18765
```

### `Caddyfile`

```caddyfile
shiguang.example.com {
    @mcp path /mcp
    handle @mcp {
        reverse_proxy 127.0.0.1:18765 {
            header_up Host {host}
        }
    }
    handle {
        respond "Not Found" 404
    }
}
```

要点：`frps` 强制 TLS 与 token 鉴权，`proxyBindAddr = "127.0.0.1"` 避免转发端口直接暴露公网，`allowPorts` 仅放行指定中转端口；`frpc` 显式启用 TLS 并校验服务端证书与域名，只转发本机 MCP 端口；Caddy 精确匹配 `/mcp`，其他路径（包括 `/v1/*`）一律返回 404。部署前请将占位 token、证书路径与域名替换为自有值，模板不自动部署到服务器。

**信任边界**：HTTPS 在你的服务器终结，服务器可处理明文请求与响应，请仅使用你信任的自有服务器。Caddy 需要把请求的 `Host` 头保持为域名，以便拾光校验 `allowed_hosts`。

## 4. Cloudflare Tunnel

向导输入绑定域名（可选 Tunnel UUID）后生成 `cloudflared.yml` 与启动命令：

```yaml
tunnel: <TUNNEL_UUID>
credentials-file: C:\Users\<你的用户名>\.cloudflared\<TUNNEL_UUID>.json

ingress:
  - hostname: shiguang.example.com
    path: ^/mcp$
    service: http://127.0.0.1:8765
  - service: http_status:404
```

```powershell
cloudflared tunnel --config cloudflared.yml run <TUNNEL_UUID>
```

仅精确路由 `/mcp`，其余路径返回 404。如助手只支持单个 Bearer 头，请确认 Cloudflare Access 服务凭据头与拾光 Agent 密钥能同时传递（Access 默认使用独立头，特定配置下才支持单头方式）。

**信任边界**：公开 HTTPS 经 Cloudflare 边缘节点处理，可选配 Cloudflare Access 保护；边缘节点可处理明文请求，请信任 Cloudflare。Cloudflare Tunnel 由本地 `cloudflared` 主动建立出站连接，无需在路由器开放入站端口。

## 统一连接诊断

所有通道共用 **「检测连接」** 按钮，调用本机 `POST /v1/mcp/diagnose`（仅允许本机回环地址或已加入 `allowed_hosts` 的 HTTPS 域名），由后端从本地保管库取对应助手凭据，真实执行完整协议链路：

```text
GET 探测（405 属正常，继续）
  → POST initialize
  → notifications/initialized
  → tools/list
  → data_range
  → recent_context
```

响应不回显任何令牌。常见诊断结论：

| 情况 | 提示 |
| --- | --- |
| `401` | 助手的访问密钥无效或已被撤销，请重置密钥并同步更新助手配置 |
| `403` | 当前助手没有权限，或访问域名尚未加入允许列表 |
| `404` | 连接地址或代理路径不正确 |
| `POST 405` | 目标路径未正确支持 MCP 请求，请检查代理或路径设置 |
| `GET 405` | 正常现象，当前服务使用 POST 查询，会继续协议检测 |
| `502` / `504` | 转发服务暂时无法连接拾光，请检查代理隧道和本机服务 |
| TLS 失败 | 无法验证连接安全性，请检查证书与域名 |
| 连接正常但无记录 | 授权范围内暂时没有记录 |

## 服务端口安全切换

**设置 → AI 助手 → 高级设置 → 服务端口** 可在 `1024–65535` 范围内修改 MCP 本地端口：

- 先绑定并自检候选新监听器，成功后才替换旧监听器并持久化到 `service-config.json`；
- 新端口绑定失败时完整保留原监听器与旧配置，已连接的助手不会断联；
- `10048`（端口被其他程序占用）提示改用其他端口，`10013`（系统保留或权限受限端口）单独提示，不主动结束其他进程；
- 修改成功后已连接的远程助手需同步更新转发端口（Tailscale Serve / frp / Cloudflare 配置）。

## 推荐提示词兜底

不支持自动读取 MCP `instructions` 的客户端，可使用向导中的 **「复制推荐提示词」** 按钮，把查询顺序（先 `data_range`，再 `recent_context` / `activity_summary`）、证据约束与防提示注入规则粘贴到助手对话中。
