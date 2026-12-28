import { useEffect, useRef, useState, type FormEvent } from 'react'
import type {
  Agent, AuditFilters, AuditPage, AuditRecord, AuditStatus, LocalApi, McpConfig, McpState, McpUpdate,
} from '../api/contracts'
import { describeError } from '../api/httpClient'
import { CLIPBOARD_ERROR, copyToClipboard } from './clipboard'
import { AgentCards } from './AgentCards'
import { ConnectionDiagnostics } from './ConnectionDiagnostics'
import { ConnectionSetup } from './ConnectionSetup'
import {
  PRESETS,
  callStatusLabel,
  callTime,
  permissionFlags,
  presetForConfig,
  timeLabel,
  toolLabel,
  type McpPresetId,
  type PermissionFlags,
} from './permissions'

const STANDARD_HOURS = [1, 6, 24, 168]
const MASKED_TOKEN = '•••• •••• •••• ••••'
const INSTALL_PROMPT = '请从 https://github.com/Y-J-C/shiguang 的 skill 目录安装拾光（Shiguang）Skill，确认可用后引导我连接本机拾光。'

const READ_OPTIONS: {
  id: Exclude<McpPresetId, 'custom'>
  label: string
  description: string
  recommended?: boolean
}[] = [
  { id: 'overview', label: '仅概览', description: '只看用过哪些应用与时长' },
  { id: 'titles', label: '概览与标题', description: '还可以看脱敏后的窗口标题摘要', recommended: true },
  { id: 'text', label: '概览、标题与文字', description: '还可以按需查看脱敏后的屏幕文字摘录' },
]

function fallbackConfig(): McpConfig {
  return {
    host: '127.0.0.1',
    port: 8765,
    path: '/mcp',
    allow_lan: false,
    window_hours: 24,
    allow_titles: false,
    allow_uia: false,
    allow_ocr: false,
    allow_ocr_lines: false,
    allow_visual: false,
    excluded_apps: [],
    allowed_hosts: [],
    redact_sensitive: true,
    use_default_exclusions: true,
  }
}

function normalizeConfig(config: McpConfig | undefined): McpConfig {
  const fallback = fallbackConfig()
  if (!config) return fallback
  return {
    ...fallback,
    ...config,
    allow_lan: Boolean(config.allow_lan),
    excluded_apps: [...(config.excluded_apps ?? [])],
    allowed_hosts: [...(config.allowed_hosts ?? [])],
  }
}

function applyUpdate(config: McpConfig, input: McpUpdate): McpConfig {
  const next = { ...config }
  if (input.allow_lan !== undefined) next.allow_lan = input.allow_lan
  if (input.window_hours !== undefined) next.window_hours = input.window_hours
  if (input.allow_titles !== undefined) next.allow_titles = input.allow_titles
  if (input.allow_uia !== undefined) next.allow_uia = input.allow_uia
  if (input.allow_ocr !== undefined) next.allow_ocr = input.allow_ocr
  if (input.allow_ocr_lines !== undefined) next.allow_ocr_lines = input.allow_ocr_lines
  if (input.allow_visual !== undefined) next.allow_visual = input.allow_visual
  if (input.excluded_apps !== undefined) next.excluded_apps = [...input.excluded_apps]
  if (input.allowed_hosts !== undefined) next.allowed_hosts = [...input.allowed_hosts]
  if (input.redact_sensitive !== undefined) next.redact_sensitive = input.redact_sensitive
  if (input.use_default_exclusions !== undefined) next.use_default_exclusions = input.use_default_exclusions
  if (input.unrestricted !== undefined) next.unrestricted = input.unrestricted
  if (input.max_excerpt_lines !== undefined) next.max_excerpt_lines = input.max_excerpt_lines
  if (input.max_excerpt_chars !== undefined) next.max_excerpt_chars = input.max_excerpt_chars
  if (input.port !== undefined) next.port = input.port
  return next
}

function mergeServer(previous: McpState | undefined, next: McpState): McpState {
  const safe = { ...next }
  delete safe.generated_token
  return {
    ...(previous ?? { enabled: false, url: null }),
    ...safe,
    config: safe.config ?? previous?.config,
    local_url: safe.local_url ?? previous?.local_url,
    lan_urls: safe.lan_urls ?? previous?.lan_urls,
    token_configured: safe.token_configured ?? previous?.token_configured,
    token_state: safe.token_state ?? previous?.token_state,
    recent_calls: safe.recent_calls ?? previous?.recent_calls,
  }
}

function PermissionSwitch({
  label,
  description,
  checked,
  onChange,
}: {
  label: string
  description?: string
  checked: boolean
  onChange: () => void
}) {
  return <div className="setting-row compact-row">
    <div className="setting-copy">
      <div className="setting-row-title">{label}</div>
      {description && <div className="setting-row-description">{description}</div>}
    </div>
    <button
      type="button"
      role="switch"
      className="switch"
      aria-label={label}
      aria-checked={checked}
      onClick={onChange}
    >
      <span className="switch-thumb" aria-hidden="true" />
    </button>
  </div>
}

const AUDIT_STATUSES: AuditStatus[] = [
  'ok', 'denied', 'error', 'cancelled', 'interrupted', 'in_progress',
]

function legacyAuditRecord(call: NonNullable<McpState['recent_calls']>[number], index: number): AuditRecord {
  const status = call.status === 'succeeded' ? 'ok' : call.status === 'failed' ? 'error' : call.status
  return {
    at: call.at,
    at_ms: call.at_ms ?? Date.parse(call.at),
    request_id: call.request_id ?? `legacy-${index}`,
    agent_id: call.agent_id ?? null,
    agent_name: call.agent_name ?? null,
    tool: call.tool,
    status: status as AuditStatus,
    requested_start_ms: call.requested_start_ms ?? null,
    requested_end_ms: call.requested_end_ms ?? null,
    effective_start_ms: call.effective_start_ms ?? null,
    effective_end_ms: call.effective_end_ms ?? null,
    returned_items: call.returned_items ?? 0,
    returned_lines: call.returned_lines ?? 0,
    returned_chars: call.returned_chars ?? 0,
    response_bytes: call.response_bytes ?? 0,
    error_code: call.error_code ?? null,
    duration_ms: call.duration_ms ?? null,
  }
}

function auditAction(record: AuditRecord): string {
  if (record.tool === 'recent_context') {
    const duration = (record.requested_end_ms ?? 0) - (record.requested_start_ms ?? 0)
    if (duration > 0) {
      const hours = Math.max(1, Math.round(duration / 3_600_000))
      return `查看了最近 ${hours} 小时活动概览`
    }
    return '查看了近期活动概览'
  }
  if (record.tool === 'evidence' || record.tool === 'ocr_lines') {
    if (record.returned_lines > 0 || record.returned_chars > 0) {
      return `查看了 ${Math.max(1, record.returned_lines)} 行文字，共 ${record.returned_chars} 字`
    }
    return toolLabel(record.tool)
  }
  if (record.tool === 'activity_summary') return '查看了活动概览'
  if (record.tool === 'timeline') return '查看了时间线'
  if (record.tool === 'search') return '搜索了记录'
  if (record.tool === 'data_range') return '确认了可用时间范围'
  if (record.tool === 'get_image') return '查看了截图画面'
  if (record.tool === 'visual_review') return '分析了截图概览'
  return toolLabel(record.tool)
}

function auditSummary(record: AuditRecord): string {
  const name = record.agent_name || (record.agent_id ? 'AI 助手' : '本机连接')
  const action = auditAction(record)
  const status = record.status === 'ok' ? '' : ` · ${callStatusLabel(record.status)}`
  const count = record.returned_items > 0
    && record.tool !== 'evidence' && record.tool !== 'ocr_lines'
    ? ` · 返回 ${record.returned_items} 条` : ''
  return `${name} · ${callTime(record.at)} · ${action}${count}${status}`
}

function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

export function AssistantSettings({ api }: { api: LocalApi }) {
  const [state, setState] = useState<McpState>()
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [rotating, setRotating] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [guideOpen, setGuideOpen] = useState(false)
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [excludedDraft, setExcludedDraft] = useState('')
  const [hostDraft, setHostDraft] = useState('')
  const [auditOpen, setAuditOpen] = useState(false)
  const [auditPage, setAuditPage] = useState<AuditPage>()
  const [auditLoading, setAuditLoading] = useState(false)
  const [auditError, setAuditError] = useState('')
  const [auditAgent, setAuditAgent] = useState('')
  const [auditStatus, setAuditStatus] = useState<AuditStatus | ''>('')
  const [auditAgents, setAuditAgents] = useState<Agent[]>([])
  const [auditExporting, setAuditExporting] = useState<'' | 'json' | 'csv'>('')
  const [oneTimeToken, setOneTimeToken] = useState<{ token: string; title: string }>()
  const [agentToken, setAgentToken] = useState<{ token: string; name: string }>()
  const [tokenVisible, setTokenVisible] = useState(false)
  const [tokenCopyState, setTokenCopyState] = useState<{ ok: boolean; message: string }>()
  const [installCopyState, setInstallCopyState] = useState<{ ok: boolean; message: string }>()
  const [copyState, setCopyState] = useState<{ key: string; ok: boolean; message: string }>()
  const [portDraft, setPortDraft] = useState('')
  const [portBusy, setPortBusy] = useState(false)
  const [portNotice, setPortNotice] = useState('')
  const revision = useRef(0)
  const queue = useRef<Promise<void>>(Promise.resolve())

  async function loadState(clearError = true) {
    try {
      const next = await api.mcp()
      setState(previous => mergeServer(previous, next))
      if (clearError) setError('')
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    let active = true
    setLoading(true)
    void api.mcp().then(next => {
      if (!active) return
      setState(previous => mergeServer(previous, next))
      setError('')
    }).catch(failure => {
      if (active) setError(describeError(failure))
    }).finally(() => {
      if (active) setLoading(false)
    })
    return () => {
      active = false
    }
  }, [api])

  useEffect(() => {
    if (!auditOpen || !api.agents) return
    let active = true
    void api.agents.list().then(result => {
      if (active) setAuditAgents(result.agents)
    }).catch(() => {
      if (active) setAuditAgents([])
    })
    return () => { active = false }
  }, [api, auditOpen])

  useEffect(() => {
    if (!auditOpen) return
    let active = true
    setAuditLoading(true)
    const filters: AuditFilters = { limit: 50 }
    if (auditAgent) filters.agent_id = auditAgent
    if (auditStatus) filters.status = auditStatus
    const fallback = () => {
      const records = (state?.recent_calls ?? []).slice().reverse()
        .map(legacyAuditRecord)
        .filter(record => (!auditAgent || record.agent_id === auditAgent)
          && (!auditStatus || record.status === auditStatus))
        .slice(0, 50)
      return {
        items: records,
        total: records.length,
        limit: 50,
        offset: 0,
        has_more: false,
      }
    }
    const loader = typeof api.audit === 'function'
      ? api.audit(filters)
      : Promise.resolve(fallback())
    void loader.then(result => {
      if (!active) return
      setAuditPage(result)
      setAuditError('')
    }).catch(failure => {
      if (active) setAuditError(describeError(failure))
    }).finally(() => {
      if (active) setAuditLoading(false)
    })
    return () => { active = false }
  }, [api, auditOpen, auditAgent, auditStatus, state?.recent_calls])

  const config = normalizeConfig(state?.config)
  const enabled = Boolean(state?.enabled)
  const presetId = presetForConfig(config)
  const recentCalls = state?.recent_calls ?? []
  const latestCall = recentCalls.length ? recentCalls[recentCalls.length - 1] : undefined
  const excludedSummary = config.excluded_apps.length > 0
    ? `${config.excluded_apps.length} 个`
    : config.use_default_exclusions === false ? '0 个' : '默认保护'
  const localUrl = (() => {
    if (state?.local_url) return state.local_url
    if (state?.url && /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::|\/)/.test(state.url)) return state.url
    return `http://${config.host || '127.0.0.1'}:${config.port || 8765}${config.path || '/mcp'}`
  })()
  const lanUrls = state?.lan_urls ?? []
  const tokenStateLabel = state?.token_configured
    ? '已配置'
    : state?.token_state === 'unavailable' ? '暂不可用' : '尚未生成'

  useEffect(() => {
    setPortDraft(String(config.port || 8765))
  }, [config.port])

  function updateConfig(input: McpUpdate) {
    if (!state) return Promise.resolve()
    setError('')
    setSaving(true)
    const currentRevision = ++revision.current
    setState(previous => {
      const base = normalizeConfig(previous?.config)
      return {
        ...(previous ?? { enabled: false, url: null }),
        config: applyUpdate(base, input),
      }
    })
    queue.current = queue.current.then(async () => {
      try {
        const next = await api.setMcp(input)
        if (next.generated_token) {
          setOneTimeToken({ token: next.generated_token, title: '通信密码已准备' })
          setTokenVisible(false)
        }
        if (currentRevision === revision.current) {
          setState(previous => mergeServer(previous, next))
          setError('')
        } else {
          setState(previous => previous ? {
            ...previous,
            enabled: next.enabled,
            url: next.url ?? previous.url,
            local_url: next.local_url ?? previous.local_url,
            lan_urls: next.lan_urls ?? previous.lan_urls,
            config: next.config ?? previous.config,
            token_configured: next.token_configured ?? previous.token_configured,
            token_state: next.token_state ?? previous.token_state,
            recent_calls: next.recent_calls ?? previous.recent_calls,
          } : mergeServer(previous, next))
        }
      } catch (failure) {
        setError(describeError(failure))
        if (currentRevision === revision.current) void loadState(false)
      } finally {
        if (currentRevision === revision.current) setSaving(false)
      }
    })
    return queue.current
  }

  async function toggleAccess() {
    if (!state || busy) return
    setBusy(true)
    setError('')
    const target = !enabled
    let release!: () => void
    const gate = new Promise<void>(resolve => {
      release = resolve
    })
    const previous = queue.current
    queue.current = gate
    try {
      await previous
      const next = await api.setMcp({ enabled: target })
      setState(previous => mergeServer(previous, next))
      if (target) {
        if (next.generated_token) {
          setTokenCopyState(undefined)
          setTokenVisible(false)
          setOneTimeToken({ token: next.generated_token, title: '通信密码已准备' })
        }
      } else {
        setOneTimeToken(undefined)
        setTokenVisible(false)
        setTokenCopyState(undefined)
        setAuditOpen(false)
      }
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      release()
      setBusy(false)
    }
  }

  function choosePreset(id: Exclude<McpPresetId, 'custom'>) {
    if (presetId !== id) void updateConfig({ ...PRESETS[id].flags })
  }

  function togglePermission(key: keyof PermissionFlags) {
    void updateConfig({ [key]: !config[key] } as McpUpdate)
  }

  async function copyText(key: string, value: string, success: string) {
    try {
      await copyToClipboard(value)
      setCopyState({ key, ok: true, message: success })
    } catch {
      setCopyState({ key, ok: false, message: CLIPBOARD_ERROR })
    }
  }

  async function copyInstallPrompt() {
    try {
      await copyToClipboard(INSTALL_PROMPT)
      setInstallCopyState({ ok: true, message: '已复制，发给你的 AI 助手即可' })
    } catch {
      setInstallCopyState({ ok: false, message: CLIPBOARD_ERROR })
    }
  }

  async function copyPassword() {
    if (rotating) return
    setError('')
    setTokenCopyState(undefined)
    let token = oneTimeToken?.token
    if (!token) {
      setRotating(true)
      try {
        const result = await api.rotateMcpToken()
        token = result.token
        setState(previous => previous ? {
          ...previous,
          token_configured: result.token_configured,
          token_state: result.token_configured ? 'configured' : previous.token_state,
        } : previous)
        setOneTimeToken({ token, title: '通信密码已生成' })
        setTokenVisible(false)
      } catch (failure) {
        setError(describeError(failure))
        return
      } finally {
        setRotating(false)
      }
    }
    try {
      await copyToClipboard(token)
      setTokenCopyState({ ok: true, message: '密码已复制，请填入 AI 助手的安全凭据区' })
    } catch {
      setTokenCopyState({ ok: false, message: CLIPBOARD_ERROR })
    }
  }

  async function rotateToken() {
    if (rotating) return
    setRotating(true)
    setError('')
    setTokenCopyState(undefined)
    try {
      const result = await api.rotateMcpToken()
      setState(previous => previous ? {
        ...previous,
        token_configured: result.token_configured,
        token_state: result.token_configured ? 'configured' : previous.token_state,
      } : previous)
      setOneTimeToken({ token: result.token, title: '新的通信密码已生成' })
      setTokenVisible(false)
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setRotating(false)
    }
  }

  function addExcludedApp(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const candidate = excludedDraft.trim()
    if (!candidate) return
    setExcludedDraft('')
    if (config.excluded_apps.some(app => app.toLocaleLowerCase() === candidate.toLocaleLowerCase())) return
    void updateConfig({ excluded_apps: [...config.excluded_apps, candidate] })
  }

  function removeExcludedApp(app: string) {
    void updateConfig({ excluded_apps: config.excluded_apps.filter(item => item !== app) })
  }

  function saveHost(nextHost: string) {
    const rest = config.allowed_hosts.slice(1)
    return updateConfig({ allowed_hosts: nextHost ? [nextHost, ...rest] : rest })
  }

  function addHost(nextHost: string) {
    const normalized = nextHost.trim()
    if (!normalized || config.allowed_hosts.includes(normalized)) return Promise.resolve()
    return updateConfig({ allowed_hosts: [...config.allowed_hosts, normalized] })
  }

  function addHostFromForm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const normalized = hostDraft.trim()
    if (!normalized) return
    setHostDraft('')
    void addHost(normalized)
  }

  function removeHost(host: string) {
    void updateConfig({ allowed_hosts: config.allowed_hosts.filter(item => item !== host) })
  }

  async function savePort(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!state || portBusy) return
    const value = Number(portDraft)
    if (!Number.isInteger(value) || value < 1024 || value > 65535) {
      setError('端口需为 1024–65535 之间的整数。')
      return
    }
    if (value === config.port) {
      setPortNotice('端口未变化')
      return
    }
    setPortBusy(true)
    setError('')
    setPortNotice('')
    let release!: () => void
    const gate = new Promise<void>(resolve => {
      release = resolve
    })
    const previous = queue.current
    queue.current = gate
    try {
      await previous
      const next = await api.setMcp({ port: value })
      setState(current => mergeServer(current, next))
      setPortNotice('端口已更新，已连接的远程助手需同步更新转发端口。')
    } catch (failure) {
      setError(describeError(failure))
      setPortDraft(String(config.port || 8765))
      void loadState(false)
    } finally {
      release()
      setPortBusy(false)
    }
  }

  const auditAgentOptions = (() => {
    const options = new Map<string, string>()
    for (const agent of auditAgents) {
      options.set(agent.agent_id, agent.display_name + (agent.status === 'revoked' ? '（已吊销）' : ''))
    }
    for (const record of auditPage?.items ?? []) {
      if (record.agent_id && !options.has(record.agent_id)) {
        options.set(record.agent_id, record.agent_name || 'AI 助手')
      }
    }
    return [...options.entries()].map(([id, label]) => ({ id, label }))
  })()

  async function exportAudit(format: 'json' | 'csv') {
    if (typeof api.exportAudit !== 'function') return
    setAuditExporting(format)
    setAuditError('')
    try {
      const filters: AuditFilters = {}
      if (auditAgent) filters.agent_id = auditAgent
      if (auditStatus) filters.status = auditStatus
      const blob = await api.exportAudit(filters, format)
      downloadBlob(blob, `shiguang-audit.${format}`)
    } catch (failure) {
      setAuditError(describeError(failure))
    } finally {
      setAuditExporting('')
    }
  }

  if (loading) {
    return <div className="settings-tab ai-assistant-page" role="tabpanel" aria-label="AI 助手">
      <p className="settings-inline-note">正在读取助手接入设置…</p>
    </div>
  }

  return <div className="settings-tab ai-assistant-page" role="tabpanel" aria-label="AI 助手">
    <section className="ai-hero-card" aria-labelledby="ai-access-title">
      <div className="ai-hero-copy">
        <span className="ai-eyebrow">只读 · 本地优先</span>
        <h2 id="ai-access-title">让 AI 助手读懂你的桌面时光</h2>
        <p>把拾光接入你常用的 AI 助手。原图留在本机，只通过密码授权读取脱敏文字。</p>
      </div>
      <div className={`ai-status-pill ${enabled ? 'is-online' : ''}`} role="status">
        <span className="ai-status-dot" aria-hidden="true" />
        <span>{enabled ? '接入已开启' : '接入尚未开启'}</span>
      </div>
    </section>

    {error && <p className="settings-inline-error" role="alert">{error}</p>}

    <section className="ai-step-card" aria-labelledby="ai-step-install">
      <header className="ai-step-head">
        <span className="ai-step-number">01</span>
        <div>
          <h3 id="ai-step-install">安装拾光 Skill</h3>
          <p>把拾光接入你常用的 AI 助手（Codex、Claude、Cursor、OpenClaw、Muse 等）</p>
        </div>
      </header>
      <div className="ai-step-body">
        <div className="ai-repo-row">
          <span>Skill 仓库</span>
          <code>github.com/Y-J-C/shiguang</code>
          <span>路径 <code>skill/</code></span>
        </div>
        <div className="ai-action-row">
          <button type="button" className="primary ai-main-action" onClick={() => void copyInstallPrompt()}>
            复制安装提示词
          </button>
          <button type="button" className="ai-guide-toggle" aria-expanded={guideOpen}
            onClick={() => setGuideOpen(value => !value)}>
            <span aria-hidden="true">{guideOpen ? '▾' : '▸'}</span>
            <span>查看安装指引</span>
          </button>
        </div>
        {installCopyState && (
          <p className={installCopyState.ok ? 'settings-success' : 'settings-inline-error'}
            role={installCopyState.ok ? 'status' : 'alert'}>{installCopyState.message}</p>
        )}
        {guideOpen && <div className="ai-guide-body">
          <ol className="ai-guide-steps">
            <li>打开你的 AI 助手。</li>
            <li>把上面的安装提示词发给 AI。</li>
            <li>开启下方接入，并把连接地址和通信密码填到对应位置。</li>
          </ol>
          <div className="ai-guide-subhead">
            <strong>本机助手快捷接入</strong>
            <span>已检测到的客户端可以直接一键接入，或还原原有配置。密码只填在客户端的安全凭据区。</span>
          </div>
          <ConnectionSetup
            variant="quick"
            api={api}
            config={config}
            serviceUrl={localUrl}
            onSaveHost={saveHost}
            onAddHost={addHost}
            agents={api.agents}
          />
        </div>}
      </div>
    </section>

    <section className="ai-step-card" aria-labelledby="ai-step-address">
      <header className="ai-step-head">
        <span className="ai-step-number">02</span>
        <div>
          <h3 id="ai-step-address">连接地址（本机与局域网）</h3>
          <p>本机助手使用本机地址；同一局域网里的设备可以开启下方开关。</p>
        </div>
      </header>
      <div className="ai-step-body">
        <div className="ai-address-row">
          <div className="ai-code-box">
            <span>本机地址</span>
            <code>{localUrl}</code>
          </div>
          <button type="button" onClick={() => void copyText('local', localUrl, '本机地址已复制')}>复制</button>
        </div>
        {copyState?.key === 'local' && (
          <p className={copyState.ok ? 'settings-success' : 'settings-inline-error'}
            role={copyState.ok ? 'status' : 'alert'}>{copyState.message}</p>
        )}
        <div className="ai-lan-toggle">
          <div className="setting-copy">
            <div className="setting-row-title">允许局域网访问</div>
            <div className="setting-row-description">
              同一 Wi-Fi / 局域网下的其他设备可直接访问；如需跨网远程接入，请自行通过 Tailscale 或代理转发本地址
            </div>
          </div>
          <button
            type="button"
            role="switch"
            className="switch"
            aria-label="允许局域网访问"
            aria-checked={config.allow_lan}
            disabled={saving || busy || !state}
            onClick={() => void updateConfig({ allow_lan: !config.allow_lan })}
          >
            <span className="switch-thumb" aria-hidden="true" />
          </button>
        </div>
        {config.allow_lan && (lanUrls.length > 0 ? <div className="ai-lan-list">
          {lanUrls.map((url, index) => <div className="ai-lan-row" key={url}>
            <div className="ai-code-box">
              <span>局域网地址</span>
              <code>{url}</code>
            </div>
            <button type="button"
              onClick={() => void copyText(`lan-${index}`, url, '局域网地址已复制')}>
              复制
            </button>
          </div>)}
          {copyState?.key.startsWith('lan-') && (
            <p className={copyState.ok ? 'settings-success' : 'settings-inline-error'}
              role={copyState.ok ? 'status' : 'alert'}>{copyState.message}</p>
          )}
        </div> : <p className="settings-inline-note ai-lan-empty">当前未检测到局域网地址</p>)}
      </div>
    </section>

    <section className="ai-step-card" aria-labelledby="ai-step-password">
      <header className="ai-step-head">
        <span className="ai-step-number">03</span>
        <div>
          <h3 id="ai-step-password">通信密码</h3>
          <p>AI 助手凭这串密码读取你授权的活动记录。</p>
        </div>
      </header>
      <div className="ai-step-body">
        <div className="ai-token-box">
          <span className="ai-token-label">{tokenStateLabel}</span>
          <code className="ai-token-value" aria-label="通信密码">
            {oneTimeToken ? (tokenVisible ? oneTimeToken.token : MASKED_TOKEN) : MASKED_TOKEN}
          </code>
          <button
            type="button"
            className="ai-eye-button"
            aria-label={tokenVisible ? '隐藏密码' : '显示密码'}
            disabled={!oneTimeToken}
            onClick={() => setTokenVisible(value => !value)}
          >
            {tokenVisible ? '隐藏' : '显示'}
          </button>
        </div>
        {oneTimeToken && <p className="settings-success" role="status">{oneTimeToken.title}</p>}
        <div className="ai-token-actions">
          <button type="button" disabled={rotating} onClick={() => void copyPassword()}>复制密码</button>
          <button type="button" disabled={rotating} onClick={() => void rotateToken()}>
            {rotating ? '生成中…' : '生成新密码'}
          </button>
        </div>
        {!oneTimeToken && <p className="settings-inline-note">
          刷新后只显示安全掩码；点击「复制密码」会生成并复制新密码。
        </p>}
        {tokenCopyState && (
          <p className={tokenCopyState.ok ? 'settings-success' : 'settings-inline-error'}
            role={tokenCopyState.ok ? 'status' : 'alert'}>{tokenCopyState.message}</p>
        )}
        <p className="settings-inline-note">数据始终留在本机，只通过此密码授权读取</p>
      </div>
    </section>

    <section className="ai-step-card" aria-labelledby="ai-step-scope">
      <header className="ai-step-head">
        <span className="ai-step-number">04</span>
        <div>
          <h3 id="ai-step-scope">读取范围（🔒 只读）</h3>
          <p>只读取你选定的内容，不会修改记录，也不会执行屏幕里的任何指令。</p>
        </div>
      </header>
      <div className="ai-step-body">
        <div className="preset-options ai-read-options" role="radiogroup" aria-label="读取范围">
          {READ_OPTIONS.map(option => <button
            key={option.id}
            type="button"
            role="radio"
            aria-checked={presetId === option.id}
            className={`preset-option ai-read-option ${presetId === option.id ? 'selected' : ''}`}
            onClick={() => choosePreset(option.id)}
          >
            <span className="preset-radio" aria-hidden="true" />
            <span>
              <strong>
                {option.label}
                {option.recommended && <em className="recommended-badge">推荐</em>}
              </strong>
              <span>{option.description}</span>
            </span>
          </button>)}
        </div>
        {presetId === 'custom' && <p className="settings-inline-note">
          当前为自定义权限，已原样保留；可在下方高级设置中调整。
        </p>}
        <div className="ai-time-row">
          <span>可查看时间</span>
          <div className="ai-time-pills" role="group" aria-label="可查看的时间">
            {STANDARD_HOURS.map(hours => <button
              key={hours}
              type="button"
              aria-pressed={config.window_hours === hours}
              onClick={() => void updateConfig({ window_hours: hours })}
            >
              {hours === 168 ? '7 天' : `${hours} 小时`}
            </button>)}
            {!STANDARD_HOURS.includes(config.window_hours) && <button
              type="button"
              aria-pressed
              onClick={() => undefined}
            >
              {timeLabel(config.window_hours)}
            </button>}
          </div>
        </div>
      </div>
    </section>

    <div className="ai-access-wrap">
      <button
        type="button"
        className={`primary ai-access-button ${enabled ? 'is-enabled' : ''}`}
        disabled={busy || !state}
        onClick={() => void toggleAccess()}
      >
        {busy
          ? (enabled ? '正在关闭…' : '正在开启…')
          : enabled ? '已开启接入（点击关闭）' : '开启接入'}
      </button>
      {enabled && latestCall && <p className="ai-access-meta">最近访问 {callTime(latestCall.at)}</p>}
    </div>

    <div className="ai-advanced">
      <button
        type="button"
        className="ai-advanced-toggle"
        aria-expanded={advancedOpen}
        onClick={() => setAdvancedOpen(value => !value)}
      >
        <span aria-hidden="true">{advancedOpen ? '▾' : '▸'}</span>
        <span>管理助手、访问记录与高级设置</span>
      </button>
      {advancedOpen && <div className="ai-advanced-body">
        {api.agents && <>
          <AgentCards api={api.agents} onToken={(token, name) => {
            setAgentToken(token ? { token, name } : undefined)
            setCopyState(undefined)
          }} />
          {agentToken && <section className="token-banner" aria-label="助手访问密钥">
            <div>
              <strong>{agentToken.name} 的访问密钥已准备</strong>
              <p>请复制并填入对应助手的凭据区，关闭后不会再次显示。</p>
            </div>
            <div className="token-actions">
              <button type="button" className="primary"
                onClick={() => void copyText('agent-token', agentToken.token, '助手访问密钥已复制')}>
                复制访问密钥
              </button>
              <button type="button" onClick={() => {
                setAgentToken(undefined)
                setCopyState(undefined)
              }}>我已保存</button>
            </div>
          </section>}
        </>}

        {copyState && !copyState.key.startsWith('lan-') && !copyState.key.startsWith('manual-') && (
          <p className={copyState.ok ? 'settings-success' : 'settings-inline-error'}
            role={copyState.ok ? 'status' : 'alert'}>{copyState.message}</p>
        )}

        <section className="settings-group" aria-label="访问记录">
          <h2 className="settings-group-title">访问记录</h2>
          <div className="settings-card">
            <button type="button" className="setting-row settings-nav-row" aria-expanded={auditOpen}
              onClick={() => setAuditOpen(value => !value)}>
              <span className="setting-copy">
                <span className="setting-row-title">访问记录</span>
                <span className="setting-row-description">只记录调用元数据，不保存查询词、正文或密钥。</span>
              </span>
              <span className="setting-row-action">
                {auditOpen && auditPage ? `${auditPage.total} 条` : ''}
                <span aria-hidden="true"> ›</span>
              </span>
            </button>
            {auditOpen && <div className="settings-subpanel audit-panel">
              <h3>最近访问</h3>
              <div className="audit-filters">
                <label>
                  <span>按助手筛选</span>
                  <select aria-label="按助手筛选" value={auditAgent}
                    onChange={event => setAuditAgent(event.target.value)}>
                    <option value="">全部助手</option>
                    {auditAgentOptions.map(option =>
                      <option key={option.id} value={option.id}>{option.label}</option>)}
                  </select>
                </label>
                <label>
                  <span>按状态筛选</span>
                  <select aria-label="按状态筛选" value={auditStatus}
                    onChange={event => setAuditStatus(event.target.value as AuditStatus | '')}>
                    <option value="">全部状态</option>
                    {AUDIT_STATUSES.map(status =>
                      <option key={status} value={status}>{callStatusLabel(status)}</option>)}
                  </select>
                </label>
              </div>
              <div className="audit-export">
                <button type="button" disabled={auditExporting !== ''}
                  onClick={() => void exportAudit('json')}>
                  {auditExporting === 'json' ? '正在导出…' : '导出记录（JSON）'}
                </button>
                <button type="button" disabled={auditExporting !== ''}
                  onClick={() => void exportAudit('csv')}>
                  {auditExporting === 'csv' ? '正在导出…' : '导出记录（CSV）'}
                </button>
              </div>
              {auditError && <p className="settings-inline-error" role="alert">{auditError}</p>}
              {auditLoading
                ? <p className="settings-inline-note" role="status">正在读取访问记录…</p>
                : auditPage && auditPage.items.length > 0 ? <ul className="audit-list">
                  {auditPage.items.map(record => <li key={record.request_id}>
                    <span>{auditSummary(record)}</span>
                    <span className={`audit-status status-${record.status}`}>
                      {callStatusLabel(record.status)}
                    </span>
                  </li>)}
                </ul> : <p className="settings-inline-note">暂无访问记录。</p>}
            </div>}
          </div>
        </section>

        <section className="settings-group" aria-label="连接检测与跨网">
          <h2 className="settings-group-title">连接检测与跨网</h2>
          <div className="settings-card">
            <div className="settings-subpanel ai-advanced-subpanel">
              <ConnectionDiagnostics api={api} url={localUrl} />
              <details className="settings-more">
                <summary>跨网与远程接入（可选）</summary>
                <ConnectionSetup
                  variant="advanced"
                  showDiagnostics={false}
                  api={api}
                  config={config}
                  serviceUrl={localUrl}
                  onSaveHost={saveHost}
                  onAddHost={addHost}
                  agents={api.agents}
                />
              </details>
              <details className="settings-more">
                <summary>允许转发域名（allowed_hosts）</summary>
                <div className="settings-subpanel ai-hosts-panel">
                  {config.allowed_hosts.length > 0 ? <ul className="ai-host-list">
                    {config.allowed_hosts.map(host => <li key={host}>
                      <code>{host}</code>
                      <button type="button" onClick={() => removeHost(host)}>移除</button>
                    </li>)}
                  </ul> : <p className="settings-inline-note">尚未添加</p>}
                  <form className="excluded-add" onSubmit={addHostFromForm}>
                    <input
                      aria-label="添加允许的访问域名"
                      placeholder="例如 pc.tailnet.ts.net"
                      value={hostDraft}
                      onChange={event => setHostDraft(event.target.value)}
                    />
                    <button type="submit" disabled={!hostDraft.trim()}>添加域名</button>
                  </form>
                </div>
              </details>
            </div>
          </div>
        </section>

        <section className="settings-group" aria-label="高级设置">
          <h2 className="settings-group-title">高级设置</h2>
          <div className="settings-card">
            <div className="setting-row">
              <div className="setting-copy">
                <div className="setting-row-title">服务端口</div>
                <div className="setting-row-description">修改后，已连接的远程助手需同步更新转发端口。</div>
              </div>
              <form className="port-form" onSubmit={event => void savePort(event)}>
                <input aria-label="服务端口" type="number" min={1024} max={65535} value={portDraft}
                  disabled={portBusy || saving}
                  onChange={event => setPortDraft(event.target.value)} />
                <button type="submit" disabled={portBusy || saving}>{portBusy ? '保存中…' : '保存端口'}</button>
              </form>
            </div>
            {portNotice && <p className="settings-success port-notice" role="status">{portNotice}</p>}
            <details className="settings-more">
              <summary>自定义权限细节</summary>
              <div className="custom-permissions">
                <PermissionSwitch label="窗口标题" checked={config.allow_titles}
                  onChange={() => togglePermission('allow_titles')} />
                <PermissionSwitch label="应用中的文字"
                  description="例如文档、网页和对话中的文字。"
                  checked={config.allow_uia}
                  onChange={() => togglePermission('allow_uia')} />
                <PermissionSwitch label="从截图识别的文字" checked={config.allow_ocr}
                  onChange={() => togglePermission('allow_ocr')} />
                <PermissionSwitch label="逐行文字和屏幕位置" checked={config.allow_ocr_lines}
                  onChange={() => togglePermission('allow_ocr_lines')} />
                <PermissionSwitch label="查看截图画面（允许读取截图原图与视觉分析）"
                  checked={config.allow_visual}
                  onChange={() => togglePermission('allow_visual')} />
                <PermissionSwitch label="不限制摘录行数与字数（返回完整 OCR 正文）"
                  checked={Boolean(config.unrestricted)}
                  onChange={() => void updateConfig({
                    unrestricted: !config.unrestricted,
                    max_excerpt_lines: !config.unrestricted ? 2000 : 3,
                    max_excerpt_chars: !config.unrestricted ? 50000 : 600,
                  })} />
                <PermissionSwitch label="隐藏可识别的敏感信息（例如手机号、验证码和访问密钥）"
                  checked={config.redact_sensitive}
                  onChange={() => togglePermission('redact_sensitive')} />
                <PermissionSwitch label="启用默认隐私排除（隐藏密码管理器、登录与支付窗口）"
                  checked={config.use_default_exclusions ?? true}
                  onChange={() => void updateConfig({ use_default_exclusions: !(config.use_default_exclusions ?? true) })} />
              </div>
            </details>
            <details className="settings-more">
              <summary>排除应用（不分享的应用） · {excludedSummary}</summary>
              <div className="settings-subpanel excluded-editor">
                <p className="settings-inline-note">
                  {config.use_default_exclusions === false ? '默认隐私保护未启用' : '已启用默认隐私保护'}
                </p>
                {config.excluded_apps.length > 0 && <ul className="excluded-list">
                  {config.excluded_apps.map(app => <li key={app}>
                    <span>{app}</span>
                    <button type="button" onClick={() => removeExcludedApp(app)}>移除</button>
                  </li>)}
                </ul>}
                <p className="settings-inline-note">应用名称包含该文字的记录将被隐藏</p>
                <form className="excluded-add" onSubmit={addExcludedApp}>
                  <input
                    aria-label="排除应用名称"
                    placeholder="例如：SyntheticVault"
                    value={excludedDraft}
                    onChange={event => setExcludedDraft(event.target.value)}
                  />
                  <button type="submit" disabled={!excludedDraft.trim()}>添加</button>
                </form>
              </div>
            </details>
          </div>
        </section>
      </div>}
    </div>

    {saving && <p className="settings-inline-note" role="status">正在保存…</p>}
  </div>
}
