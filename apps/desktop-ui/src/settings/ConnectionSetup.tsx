import { useEffect, useRef, useState } from 'react'
import type { AgentApi, LocalApi, McpConfig } from '../api/contracts'
import {
  detectLocalAssistants,
  installLocalAssistant,
  nativeRuntime,
  restoreLocalAssistant,
  type LocalAssistantClient,
  type LocalAssistantDetection,
} from '../api/runtimeBridge'
import { CLIPBOARD_ERROR, copyToClipboard } from './clipboard'
import { ConnectionDiagnostics } from './ConnectionDiagnostics'
import {
  cloudflareSetup,
  frpSetup,
  recommendedPrompt,
  tailscaleSetup,
  type ConnectionChannel,
} from './connectionTemplates'

const statusLabels: Record<LocalAssistantDetection['status'], string> = {
  detected: '已发现，可一键接入',
  not_installed: '尚未安装',
  configured: '已接入',
  conflict: '配置冲突',
}

const clients: LocalAssistantClient[] = ['codex', 'claude_code', 'cursor', 'openclaw']

const channels: { id: ConnectionChannel; label: string }[] = [
  { id: 'local', label: '本机直连（OpenClaw / Codex 等）' },
  { id: 'tailscale', label: 'Tailscale 私网' },
  { id: 'frp', label: '自有云服务器（frp + Caddy）' },
  { id: 'cloudflare', label: 'Cloudflare Tunnel' },
]

function clientLabel(clientType: LocalAssistantClient): string {
  if (clientType === 'codex') return 'Codex'
  if (clientType === 'claude_code') return 'Claude Code'
  if (clientType === 'cursor') return 'Cursor'
  return 'OpenClaw'
}

function manualConfig(clientType: LocalAssistantClient): string {
  const command = 'shiguang-mcp-bridge.exe'
  if (clientType === 'codex') {
    return `[mcp_servers.shiguang]\ncommand = "${command}"\nargs = ["--agent-id", "<助手 ID>"]`
  }
  const node = `{\n  "command": "${command}",\n  "args": ["--agent-id", "<助手 ID>"]\n}`
  if (clientType === 'openclaw') {
    return `{\n  "mcp": {\n    "servers": {\n      "shiguang": ${node.replace(/\n/g, '\n      ')}\n    }\n  }\n}`
  }
  return `{\n  "mcpServers": {\n    "shiguang": ${node.replace(/\n/g, '\n    ')}\n  }\n}`
}

function portFromUrl(url: string, fallback: number) {
  try {
    const parsed = Number(new URL(url).port)
    return Number.isInteger(parsed) && parsed > 0 ? parsed : fallback
  } catch {
    return fallback
  }
}

export function ConnectionSetup({
  api,
  config,
  serviceUrl,
  onSaveHost,
  onAddHost,
  agents,
  variant = 'quick',
  showDiagnostics = true,
}: {
  api?: LocalApi
  config: McpConfig
  serviceUrl: string | null
  onSaveHost: (host: string) => void | Promise<void>
  onAddHost?: (host: string) => void | Promise<void>
  agents?: AgentApi
  variant?: 'quick' | 'advanced'
  showDiagnostics?: boolean
}) {
  const initialHost = config.allowed_hosts[0] ?? ''
  const [mode, setMode] = useState<ConnectionChannel>(variant === 'quick' ? 'local' : 'tailscale')
  const [host, setHost] = useState(initialHost)
  const [frpDomain, setFrpDomain] = useState('')
  const [frpRelayPort, setFrpRelayPort] = useState('18765')
  const [cloudflareDomain, setCloudflareDomain] = useState('')
  const [cloudflareTunnel, setCloudflareTunnel] = useState('')
  const [copyState, setCopyState] = useState<{ key: string; ok: boolean; message: string }>()
  const [assistants, setAssistants] = useState<LocalAssistantDetection[]>([])
  const [detectState, setDetectState] = useState<'idle' | 'loading' | 'ready' | 'error' | 'preview'>('idle')
  const [detectError, setDetectError] = useState('')
  const [busyClient, setBusyClient] = useState<LocalAssistantClient>()
  const [actionState, setActionState] = useState<{ key: string; ok: boolean; message: string }>()
  const lastSavedHost = useRef(initialHost)
  const hostTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const localUrl = serviceUrl || `http://${config.host}:${config.port}${config.path}`
  const port = portFromUrl(localUrl, config.port || 8765)
  const native = nativeRuntime()
  const normalizedHost = host.trim()
  const tailscale = tailscaleSetup(normalizedHost, port, config.path)
  const connectionAddress = tailscale.url
  const tailscaleCommand = tailscale.command
  const guide = tailscale.guide
  const frp = frpSetup({
    domain: frpDomain,
    relayPort: Number(frpRelayPort),
    mcpPort: port,
    path: config.path,
  })
  const cloudflare = cloudflareSetup({
    domain: cloudflareDomain,
    mcpPort: port,
    path: config.path,
    tunnelId: cloudflareTunnel,
  })
  const remoteUrl = mode === 'tailscale'
    ? (tailscale.url || localUrl)
    : mode === 'frp'
      ? (frpDomain.trim() ? frp.url : localUrl)
      : mode === 'cloudflare'
        ? (cloudflareDomain.trim() ? cloudflare.url : localUrl)
        : localUrl

  useEffect(() => () => {
    if (hostTimer.current) clearTimeout(hostTimer.current)
  }, [])

  useEffect(() => {
    if (variant !== 'quick' && mode !== 'local') return
    if (!native) {
      setDetectState('preview')
      return
    }
    let active = true
    setDetectState('loading')
    setDetectError('')
    void detectLocalAssistants().then(list => {
      if (!active) return
      setAssistants(list)
      setDetectState('ready')
    }).catch(failure => {
      if (!active) return
      setDetectError(typeof failure === 'string' ? failure : failure instanceof Error ? failure.message : '无法检测本机助手')
      setDetectState('error')
    })
    return () => {
      active = false
    }
  }, [mode, native, variant])

  async function commitHost(value: string) {
    const next = value.trim()
    if (next === lastSavedHost.current) return
    lastSavedHost.current = next
    await onSaveHost(next)
  }

  function updateHost(value: string) {
    setHost(value)
    if (hostTimer.current) clearTimeout(hostTimer.current)
    hostTimer.current = setTimeout(() => commitHost(value), 450)
  }

  async function copy(key: string, value: string, success: string) {
    try {
      await copyToClipboard(value)
      setCopyState({ key, ok: true, message: success })
    } catch {
      setCopyState({ key, ok: false, message: CLIPBOARD_ERROR })
    }
  }

  async function ensureHostSaved() {
    if (mode === 'tailscale') {
      const next = host.trim()
      if (next && next !== lastSavedHost.current) {
        lastSavedHost.current = next
        await onSaveHost(next)
      }
      return
    }
    if (mode === 'frp' || mode === 'cloudflare') {
      const domain = (mode === 'frp' ? frpDomain : cloudflareDomain).trim()
      if (domain && !config.allowed_hosts.includes(domain)) await onAddHost?.(domain)
    }
  }

  function replaceAssistant(clientType: LocalAssistantClient, patch: Partial<LocalAssistantDetection>) {
    setAssistants(rows => rows.map(row => row.clientType === clientType ? { ...row, ...patch } : row))
  }

  async function connectAssistant(detection: LocalAssistantDetection) {
    if (busyClient || !agents) return
    setBusyClient(detection.clientType)
    setActionState(undefined)
    let createdId: string | undefined
    try {
      const created = await agents.create({
        display_name: detection.displayName,
        client_type: detection.clientType,
        preset: 'titles',
        window_hours: 24,
      })
      createdId = created.agent_id
      const outcome = await installLocalAssistant(detection.clientType, created.agent_id)
      replaceAssistant(detection.clientType, { status: 'configured', agentId: created.agent_id })
      if (outcome.bridgeVerified === false) {
        setActionState({
          key: detection.clientType,
          ok: false,
          message: outcome.bridgeMessage || '配置已写入，但本机桥接校验未通过，请确认拾光已开启 AI 助手访问',
        })
      } else {
        setActionState({
          key: detection.clientType,
          ok: true,
          message: `已接入，打开助手直接问「我刚才在干嘛」即可${outcome.requiresRestart ? '（如助手已打开，请重启后再试）' : ''}`,
        })
      }
    } catch (failure) {
      if (createdId) {
        try {
          await agents.revoke(createdId)
        } catch {
          // 接入失败时尽力回收刚创建的授权
        }
      }
      setActionState({
        key: detection.clientType,
        ok: false,
        message: typeof failure === 'string' ? failure : failure instanceof Error ? failure.message : '接入失败',
      })
    } finally {
      setBusyClient(undefined)
    }
  }

  async function disconnectAssistant(detection: LocalAssistantDetection) {
    if (busyClient || !agents) return
    setBusyClient(detection.clientType)
    setActionState(undefined)
    try {
      const result = await restoreLocalAssistant(detection.clientType)
      const agentId = detection.agentId || result.agentId
      if (agentId) {
        try {
          await agents.revoke(agentId)
        } catch {
          // 配置已还原，吊销失败不阻断还原结果展示
        }
      }
      replaceAssistant(detection.clientType, { status: 'detected', agentId: undefined })
      setActionState({ key: detection.clientType, ok: true, message: result.message })
    } catch (failure) {
      setActionState({
        key: detection.clientType,
        ok: false,
        message: typeof failure === 'string' ? failure : failure instanceof Error ? failure.message : '还原配置失败',
      })
    } finally {
      setBusyClient(undefined)
    }
  }

  return <div className={`connection-setup connection-setup-${variant}`}>
    {variant === 'advanced' && <div className="connection-modes" role="tablist" aria-label="连接通道">
      {channels.map(channel => <button key={channel.id} type="button" role="tab"
        aria-selected={mode === channel.id} className={mode === channel.id ? 'selected' : ''}
        onClick={() => setMode(channel.id)}>{channel.label}</button>)}
    </div>}

    {variant === 'advanced' && mode === 'tailscale' && <>
      <label className="field-label" htmlFor="shiguang-connection-host">这台电脑的域名</label>
      <input
        id="shiguang-connection-host"
        aria-label="这台电脑的域名"
        placeholder="my-pc.tailnet.ts.net"
        value={host}
        onChange={event => updateHost(event.target.value)}
        onBlur={() => {
          if (hostTimer.current) clearTimeout(hostTimer.current)
          commitHost(host)
        }}
        onKeyDown={event => {
          if (event.key === 'Enter') {
            event.preventDefault()
            if (hostTimer.current) clearTimeout(hostTimer.current)
            commitHost(host)
          }
        }}
      />
      <p className="settings-inline-note">填写后自动保存到允许的访问域名，用于生成私网内可访问的 HTTPS 地址。</p>
      <p className="settings-inline-warning">{tailscale.trustBoundary}</p>
      <div className="connection-address">
        <span>连接地址</span>
        <code>{connectionAddress || '填写域名后生成'}</code>
      </div>
      <div className="connection-actions">
        <button type="button" onClick={() => void copy('command', tailscaleCommand, 'Tailscale 命令已复制')}>
          复制 Tailscale 命令
        </button>
        <button type="button" disabled={!normalizedHost}
          onClick={() => void copy('address', connectionAddress, '连接地址已复制')}>
          复制连接地址
        </button>
        <button type="button" disabled={!normalizedHost}
          onClick={() => void copy('guide', guide, '接入说明已复制')}>
          复制接入说明
        </button>
      </div>
    </>}

    {variant === 'advanced' && mode === 'frp' && <>
      <label className="field-label" htmlFor="shiguang-frp-domain">自有域名</label>
      <input id="shiguang-frp-domain" aria-label="自有域名" placeholder="shiguang.example.com"
        value={frpDomain} onChange={event => setFrpDomain(event.target.value)}
        onBlur={() => { if (frpDomain.trim()) onAddHost?.(frpDomain.trim()) }} />
      <label className="field-label" htmlFor="shiguang-frp-relay-port">中转端口</label>
      <input id="shiguang-frp-relay-port" aria-label="中转端口" type="number" min={1} max={65535}
        value={frpRelayPort} onChange={event => setFrpRelayPort(event.target.value)} />
      <p className="settings-inline-warning">{frp.trustBoundary}</p>
      <div className="connection-address">
        <span>连接地址</span>
        <code>{frpDomain.trim() ? frp.url : '填写自有域名后生成'}</code>
      </div>
      <div className="connection-template">
        <div className="connection-template-head">
          <span>frps.toml</span>
          <button type="button" onClick={() => void copy('frps', frp.frps, 'frps.toml 已复制')}>复制 frps.toml</button>
        </div>
        <pre>{frp.frps}</pre>
      </div>
      <div className="connection-template">
        <div className="connection-template-head">
          <span>frpc.toml</span>
          <button type="button" onClick={() => void copy('frpc', frp.frpc, 'frpc.toml 已复制')}>复制 frpc.toml</button>
        </div>
        <pre>{frp.frpc}</pre>
      </div>
      <div className="connection-template">
        <div className="connection-template-head">
          <span>Caddyfile</span>
          <button type="button" onClick={() => void copy('caddy', frp.caddyfile, 'Caddyfile 已复制')}>复制 Caddyfile</button>
        </div>
        <pre>{frp.caddyfile}</pre>
      </div>
    </>}

    {variant === 'advanced' && mode === 'cloudflare' && <>
      <label className="field-label" htmlFor="shiguang-cloudflare-domain">绑定域名</label>
      <input id="shiguang-cloudflare-domain" aria-label="绑定域名" placeholder="shiguang.example.com"
        value={cloudflareDomain} onChange={event => setCloudflareDomain(event.target.value)}
        onBlur={() => { if (cloudflareDomain.trim()) onAddHost?.(cloudflareDomain.trim()) }} />
      <label className="field-label" htmlFor="shiguang-cloudflare-tunnel">Tunnel UUID（可选）</label>
      <input id="shiguang-cloudflare-tunnel" aria-label="Tunnel UUID（可选）" placeholder="<TUNNEL_UUID>"
        value={cloudflareTunnel} onChange={event => setCloudflareTunnel(event.target.value)} />
      <p className="settings-inline-warning">{cloudflare.trustBoundary}</p>
      <div className="connection-address">
        <span>连接地址</span>
        <code>{cloudflareDomain.trim() ? cloudflare.url : '填写绑定域名后生成'}</code>
      </div>
      <div className="connection-template">
        <div className="connection-template-head">
          <span>cloudflared.yml</span>
          <button type="button" onClick={() => void copy('cloudflared', cloudflare.config, 'cloudflared 配置已复制')}>
            复制 cloudflared 配置
          </button>
        </div>
        <pre>{cloudflare.config}</pre>
      </div>
      <div className="connection-template">
        <div className="connection-template-head">
          <span>启动命令</span>
          <button type="button" onClick={() => void copy('cloudflared-command', cloudflare.command, 'cloudflared 命令已复制')}>
            复制 cloudflared 命令
          </button>
        </div>
        <pre>{cloudflare.command}</pre>
      </div>
    </>}

    {mode === 'local' && <>
      {variant === 'advanced' && <>
        <div className="connection-address">
          <span>本机地址</span>
          <code>{localUrl}</code>
        </div>
        <p className="settings-inline-note">本机桥接会自动读取拾光最新端口，配置文件里不保存明文访问密钥。</p>
        <div className="connection-actions">
          <button type="button" onClick={() => void copy('local', localUrl, '本机地址已复制')}>复制地址</button>
        </div>
      </>}

      {detectState === 'preview' && <div className="local-assistant-preview" role="status">
        <strong>浏览器预览模式</strong>
        <p className="settings-inline-note">自动检测与一键接入仅在拾光桌面端可用。以下可复制手工配置，配置文件不含明文令牌。</p>
        {clients.map(clientType => <details key={clientType}>
          <summary>{clientLabel(clientType)} 手工配置</summary>
          <pre className="local-assistant-snippet">{manualConfig(clientType)}</pre>
          <button type="button"
            onClick={() => void copy(`manual-${clientType}`, manualConfig(clientType), `${clientLabel(clientType)} 手工配置已复制`)}>
            复制手工配置
          </button>
        </details>)}
      </div>}

      {detectState === 'loading' && <p className="settings-inline-note" role="status">正在检测本机助手…</p>}
      {detectState === 'error' && <p className="settings-inline-error" role="alert">{detectError}</p>}
      {detectState === 'ready' && <div className="local-assistant-list">
        {assistants.map(detection => <div className="local-assistant-card" key={detection.clientType}>
          <div className="setting-copy">
            <strong className="setting-row-title">{detection.displayName}</strong>
            <span className="setting-row-description">
              {statusLabels[detection.status]} · <code>{detection.pathHint}</code>
            </span>
            {detection.status === 'conflict' && detection.detail &&
              <span className="settings-inline-warning">{detection.detail}</span>}
          </div>
          <div className="local-assistant-actions">
            {detection.status === 'detected' && <button type="button" className="primary"
              disabled={Boolean(busyClient) || !agents}
              onClick={() => void connectAssistant(detection)}>
              {busyClient === detection.clientType ? '接入中…' : '一键接入'}
            </button>}
            {detection.status === 'configured' && <button type="button"
              disabled={Boolean(busyClient) || !agents}
              onClick={() => void disconnectAssistant(detection)}>
              {busyClient === detection.clientType ? '还原中…' : '还原配置'}
            </button>}
            {(detection.status === 'conflict' || detection.status === 'not_installed') &&
              <details className="local-assistant-manual">
                <summary>手工配置</summary>
                <pre className="local-assistant-snippet">{manualConfig(detection.clientType)}</pre>
                <button type="button"
                  onClick={() => void copy(`manual-${detection.clientType}`, manualConfig(detection.clientType), `${detection.displayName} 手工配置已复制`)}>
                  复制手工配置
                </button>
              </details>}
          </div>
        </div>)}
        {actionState && <p className={actionState.ok ? 'settings-success' : 'settings-inline-error'}
          role={actionState.ok ? 'status' : 'alert'}>{actionState.message}</p>}
      </div>}
    </>}

    {variant === 'advanced' && <>
      <div className="connection-actions">
        <button type="button"
          onClick={() => void copy('prompt', recommendedPrompt(remoteUrl), '推荐提示词已复制')}>
          复制推荐提示词
        </button>
      </div>
      {showDiagnostics && <ConnectionDiagnostics api={api} url={remoteUrl} beforeRun={ensureHostSaved} />}
    </>}

    {copyState && (
      <p className={copyState.ok ? 'settings-success' : 'settings-inline-error'}
        role={copyState.ok ? 'status' : 'alert'}>{copyState.message}</p>
    )}
  </div>
}
