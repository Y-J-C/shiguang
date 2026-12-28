// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type {
  Agent, AgentSettings, AuditFilters, AuditRecord, CaptureDisplays, CaptureDisplaysUpdate,
  CoverageToday, GameModeState, GameModeUpdate, LocalApi, McpConfig, McpState, McpUpdate,
  PrivacyPolicy, PrivacyPolicyUpdate, PurgePreview, PurgeResult, PurgeScope, StoragePolicyUpdate,
  StorageStats,
} from '../src/api/contracts'
import type { CaptureController } from '../src/settings/capture'
import { AssistantSettings } from '../src/settings/AssistantSettings'
import { Settings } from '../src/settings/Settings'
import { StorageSettings } from '../src/settings/StorageSettings'

const overviewConfig: McpConfig = {
  host: '127.0.0.1', port: 8765, path: '/mcp', window_hours: 24,
  allow_titles: false, allow_uia: false, allow_ocr: false, allow_ocr_lines: false,
  allow_visual: false, redact_sensitive: true, excluded_apps: [], allowed_hosts: [],
  use_default_exclusions: true,
}

const coverageFixture: CoverageToday = {
  date: '2026-12-22', timezone: 'Asia/Shanghai',
  elapsed_sec: 36_000, foreground_sec: 25_200, unknown_sec: 1_800,
  paused_sec: 3_600, paused_game_sec: 3_600, paused_manual_sec: 0,
  gap_sec: 5_400, coverage_ratio: 0.7, recordable_coverage_ratio: 25_200 / 32_400,
}

function auditRecord(overrides: Partial<AuditRecord> = {}): AuditRecord {
  const at = overrides.at ?? '2026-12-18T01:05:00+00:00'
  return {
    at,
    at_ms: overrides.at_ms ?? Date.parse(at),
    request_id: overrides.request_id ?? 'audit-1',
    agent_id: overrides.agent_id ?? 'agent-a',
    agent_name: overrides.agent_name ?? 'Muse',
    tool: overrides.tool ?? 'recent_context',
    status: overrides.status ?? 'ok',
    requested_start_ms: overrides.requested_start_ms ?? 0,
    requested_end_ms: overrides.requested_end_ms ?? 7_200_000,
    effective_start_ms: overrides.effective_start_ms ?? 0,
    effective_end_ms: overrides.effective_end_ms ?? 7_200_000,
    returned_items: overrides.returned_items ?? 0,
    returned_lines: overrides.returned_lines ?? 0,
    returned_chars: overrides.returned_chars ?? 0,
    response_bytes: overrides.response_bytes ?? 0,
    error_code: overrides.error_code ?? null,
    duration_ms: overrides.duration_ms ?? 4,
  }
}

function copyConfig(config: McpConfig | undefined): McpConfig | undefined {
  return config ? { ...config, excluded_apps: [...config.excluded_apps], allowed_hosts: [...config.allowed_hosts] } : undefined
}

function applyInput(config: McpConfig, input: McpUpdate): McpConfig {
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
  if (input.port !== undefined) next.port = input.port
  return next
}

const overviewDisplays: CaptureDisplays = {
  mode: 'all',
  selected_displays: [],
  displays: [
    {
      id: '\\\\.\\DISPLAY2', label: '屏幕 1', name: 'F27G30Q Pro', width: 2560, height: 1440,
      left: 0, top: 0, primary: true, position: '主屏', selected: true, connected: true,
    },
    {
      id: '\\\\.\\DISPLAY1', label: '屏幕 2', name: '', width: 1600, height: 900,
      left: -1600, top: 0, primary: false, position: '左侧', selected: true, connected: true,
    },
  ],
}

function copyDisplays(state: CaptureDisplays): CaptureDisplays {
  return {
    ...state,
    selected_displays: [...state.selected_displays],
    displays: state.displays.map(display => ({ ...display })),
  }
}

function makeMcpApi(initial: McpState, options: {
  enableToken?: string
  rotateToken?: string
  coverage?: CoverageToday
  privacy?: Partial<PrivacyPolicy>
  storage?: Partial<StorageStats>
  audit?: AuditRecord[]
  purgePreview?: Partial<PurgePreview>
  purgeResult?: Partial<PurgeResult>
} = {}) {
  let state: McpState = {
    ...initial,
    local_url: initial.local_url ?? 'http://127.0.0.1:8765/mcp',
    lan_urls: initial.lan_urls ? [...initial.lan_urls] : [],
    config: copyConfig(initial.config),
  }
  let displays = copyDisplays(overviewDisplays)
  let gameMode: GameModeState = {
    enabled: true, apps: [], paused: false, pause_reason: null, paused_app: null,
  }
  let privacy: PrivacyPolicy = {
    default_level: 'content',
    protect_private_windows: true,
    use_default_rules: true,
    app_rules: [],
    personal_terms_enabled: true,
    redaction_version: 1,
    policy_revision: 0,
    personal_terms: [],
    personal_terms_count: 0,
    personal_terms_available: true,
    rules_version: 1,
    ...options.privacy,
  }
  let privacyRevision = privacy.policy_revision
  let storageStats: StorageStats = {
    originals_bytes: 256 * 1024 * 1024,
    database_bytes: 16 * 1024 * 1024,
    total_bytes: 272 * 1024 * 1024,
    max_bytes: 10240 * 1024 * 1024,
    image_retention_days: 7,
    max_media_mb: 10240,
    available_originals: 12,
    expired_originals: 0,
    encryption_available: true,
    ...options.storage,
  }
  const copyPrivacy = (): PrivacyPolicy => ({
    ...privacy,
    app_rules: privacy.app_rules.map(rule => ({ ...rule })),
    personal_terms: privacy.personal_terms.map(term => ({ ...term })),
  })
  const privacyPolicy = vi.fn(async () => copyPrivacy())
  const setPrivacyPolicy = vi.fn(async (input: PrivacyPolicyUpdate) => {
    privacyRevision += 1
    privacy = {
      ...privacy,
      ...input,
      app_rules: input.app_rules ? input.app_rules.map(rule => ({ ...rule })) : privacy.app_rules,
      policy_revision: privacyRevision,
    }
    return copyPrivacy()
  })
  const addPrivacyTerm = vi.fn(async (term: string) => {
    privacyRevision += 1
    const summary = term.length <= 2 ? '*'.repeat(term.length) : `${term[0]}***${term[term.length - 1]}`
    const personalTerms = [
      ...privacy.personal_terms,
      { id: String(privacyRevision).padStart(16, '0'), summary, length: term.length },
    ]
    privacy = {
      ...privacy,
      personal_terms: personalTerms,
      personal_terms_count: personalTerms.length,
      policy_revision: privacyRevision,
      added: true,
    }
    return copyPrivacy()
  })
  const removePrivacyTerm = vi.fn(async (id: string) => {
    privacyRevision += 1
    const personalTerms = privacy.personal_terms.filter(term => term.id !== id)
    privacy = {
      ...privacy,
      personal_terms: personalTerms,
      personal_terms_count: personalTerms.length,
      policy_revision: privacyRevision,
      removed: true,
    }
    return copyPrivacy()
  })
  const storageStatsRead = vi.fn(async () => ({ ...storageStats }))
  const storagePolicy = vi.fn(async () => ({ ...storageStats }))
  const setStoragePolicy = vi.fn(async (input: StoragePolicyUpdate) => {
    storageStats = {
      ...storageStats,
      ...input,
      max_bytes: (input.max_media_mb ?? storageStats.max_media_mb) * 1024 * 1024,
    }
    return { ...storageStats }
  })
  const auditRecords = [...(options.audit ?? [])]
  const filteredAudit = (filters: AuditFilters) => auditRecords.filter(record =>
    (!filters.agent_id || record.agent_id === filters.agent_id)
    && (!filters.status || record.status === filters.status)
    && (!filters.tool || record.tool === filters.tool))
  const audit = vi.fn(async (filters: AuditFilters = {}) => {
    const items = filteredAudit(filters)
    return {
      items,
      total: items.length,
      limit: filters.limit ?? 50,
      offset: filters.offset ?? 0,
      has_more: false,
    }
  })
  const exportAudit = vi.fn(async (filters: AuditFilters, format: 'json' | 'csv') => {
    const items = filteredAudit(filters)
    return new Blob(
      [format === 'json' ? JSON.stringify(items) : 'request_id\n'],
      { type: format === 'json' ? 'application/json' : 'text/csv' },
    )
  })
  const purgePreview = vi.fn(async (input: { scope: PurgeScope; timezone?: string }): Promise<PurgePreview> => ({
    scope: input.scope,
    timezone: input.timezone ?? 'UTC',
    cutoff_ms: 2_000,
    start_ms: input.scope === 'all' ? null : 1_000,
    end_ms: input.scope === 'all' ? null : 2_000,
    observations: input.scope === 'all' ? 3 : 1,
    records: input.scope === 'all' ? 3 : 1,
    events: 0,
    searchable_records: 1,
    media_files: input.scope === 'all' ? 2 : 1,
    thumbnail_files: 0,
    estimated_bytes: 2048,
    active_agents: input.scope === 'all' ? 2 : 1,
    revoked_agents: input.scope === 'all' ? 2 : 0,
    retained_agents: input.scope === 'all' ? 0 : 1,
    boundary_records: 0,
    capture_enabled: true,
    mcp_enabled: true,
    authorization_impact: input.scope === 'all'
      ? '将同时吊销所有 AI 助手授权并停止记录；已发给助手的外部内容无法追回。'
      : '保留所有 AI 助手授权和更早记录。',
    ...options.purgePreview,
  }))
  const purgeStorage = vi.fn(async (
    input: { scope: PurgeScope; timezone?: string; cutoff_ms?: number },
  ): Promise<PurgeResult> => {
    if (input.scope === 'all') {
      const verification = {
        observations: 0, media_files: 0, thumbnail_files: 0, searchable_records: 0,
        active_agents: 0, audit_records: 0, capture_enabled: false, mcp_enabled: false,
        verified_empty: true,
      }
      return {
        job_id: 'job-all', scope: 'all', status: 'completed', partial: false,
        ...verification, verification,
        deleted: { observations: 3, audit_records: 1, pending_files: 0 },
        bytes_freed: 2048, ...options.purgeResult,
      }
    }
    return {
      job_id: `job-${input.scope}`, scope: input.scope, status: 'completed', partial: false,
      observations_deleted: 1, events_deleted: 0, media_files_deleted: 1,
      thumbnail_files_deleted: 0, bytes_freed: 2048, active_agents: 1,
      ...options.purgeResult,
    }
  })
  const setMcp = vi.fn(async (input: McpUpdate) => {
    const enabled = input.enabled ?? state.enabled
    const config = state.config ? applyInput(state.config, input) : undefined
    const next: McpState = {
      ...state,
      enabled,
      url: input.enabled === false ? null : state.url ?? (input.enabled ? 'http://127.0.0.1:8765/mcp' : state.url),
      local_url: state.local_url ?? 'http://127.0.0.1:8765/mcp',
      lan_urls: config?.allow_lan && enabled ? ['http://192.168.1.23:8765/mcp'] : [],
      config,
    }
    if (input.enabled === true && options.enableToken) {
      next.generated_token = options.enableToken
      next.token_configured = true
      next.token_state = 'configured'
    }
    state = next
    return {
      ...state,
      config: copyConfig(state.config),
      lan_urls: state.lan_urls ? [...state.lan_urls] : state.lan_urls,
    }
  })
  const captureDisplays = vi.fn(async () => copyDisplays(displays))
  const setCaptureDisplays = vi.fn(async (input: CaptureDisplaysUpdate) => {
    const selected = input.selected_displays ?? displays.selected_displays
    displays = {
      mode: input.mode,
      selected_displays: [...selected],
      displays: displays.displays.map(display => ({
        ...display,
        selected: input.mode === 'all' ? display.connected : selected.includes(display.id),
      })),
    }
    return copyDisplays(displays)
  })
  const gameModeState = vi.fn(async () => ({ ...gameMode, apps: [...gameMode.apps] }))
  const coverage = vi.fn(async () => ({ ...(options.coverage ?? coverageFixture) }))
  const setGameMode = vi.fn(async (input: GameModeUpdate) => {
    gameMode = {
      ...gameMode,
      enabled: input.enabled ?? gameMode.enabled,
      apps: input.apps ? [...input.apps] : gameMode.apps,
    }
    return { ...gameMode, apps: [...gameMode.apps] }
  })
  const api = {
    health: vi.fn(), capture: vi.fn(), startCapture: vi.fn(), stopCapture: vi.fn(),
    captureDisplays, setCaptureDisplays,
    coverage,
    gameMode: gameModeState, setGameMode,
    pauseCapture: vi.fn(), resumeCapture: vi.fn(),
    timeline: vi.fn(), frames: vi.fn(), frameDetail: vi.fn(), thumbnail: vi.fn(),
    frameImage: vi.fn(), search: vi.fn(),
    mcp: vi.fn(async () => ({
      ...state,
      config: copyConfig(state.config),
      lan_urls: state.lan_urls ? [...state.lan_urls] : state.lan_urls,
    })),
    setMcp,
    rotateMcpToken: vi.fn(async () => ({
      token: options.rotateToken ?? 'synthetic-rotated-secret', token_configured: true,
    })),
    privacyPolicy, setPrivacyPolicy, addPrivacyTerm, removePrivacyTerm,
    storageStats: storageStatsRead, storagePolicy, setStoragePolicy,
    audit, exportAudit, purgePreview, purgeStorage,
  } as unknown as LocalApi
  return {
    api, setMcp, captureDisplays, setCaptureDisplays, gameModeState, setGameMode, coverage,
    privacyPolicy, setPrivacyPolicy, addPrivacyTerm, removePrivacyTerm,
    storageStats: storageStatsRead, storagePolicy, setStoragePolicy,
    audit, exportAudit, purgePreview, purgeStorage,
  }
}

function mockClipboard(writeText: ReturnType<typeof vi.fn>) {
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true,
  })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
})

const capture: CaptureController = {
  state: 'running', paused: false, pauseReason: null, pausedApp: null,
  busy: false, error: '', statusError: '', backendError: '', toggle: vi.fn(), resume: vi.fn(),
}

function settingsProps(api: LocalApi, overrides: Partial<Parameters<typeof Settings>[0]> = {}): Parameters<typeof Settings>[0] {
  return {
    api,
    native: true,
    autoStart: false,
    autoStartBusy: false,
    autoStartError: '',
    onToggleAutoStart: vi.fn(),
    capture,
    captureExclusion: { status: 'enabled' },
    exclusionBusy: false,
    exclusionDisabled: false,
    exclusionError: '',
    onToggleExclusion: vi.fn(),
    dataDir: 'E:\\ShiguangData',
    dataDirFromEnv: false,
    onChangeDataDir: vi.fn(async () => '已更改保存位置至 E:\\ShiguangData'),
    ...overrides,
  }
}

describe('设置页信息架构', () => {
  it('默认进入常规标签，只展示消费者级记录与窗口保护设置', async () => {
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    expect(screen.getByRole('tab', { name: '常规' }).getAttribute('aria-selected')).toBe('true')
    expect(screen.getByRole('tab', { name: '隐私与存储' })).toBeTruthy()
    expect(screen.getByRole('tab', { name: 'AI 助手' })).toBeTruthy()
    expect(screen.getByText('正在记录')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '停止记录' })).toBeNull()
    expect(screen.queryByRole('button', { name: '开始记录' })).toBeNull()
    expect(screen.getByText('截屏时隐藏拾光')).toBeTruthy()
    expect(screen.getByText('开启后录屏及 UU 远程、向日葵等远程桌面也看不到拾光窗口（可从系统托盘右键随时关闭）。')).toBeTruthy()
    expect(screen.getByRole('switch', { name: '截屏时隐藏拾光' }).getAttribute('aria-checked')).toBe('true')
    expect(screen.getByText('关于拾光 · v0.2.0')).toBeTruthy()
    expect(screen.queryByText(/MCP|OCR|UIA|令牌/)).toBeNull()
  })

  it('切换三个标签，并从隐私与存储快捷前往 AI 助手权限', async () => {
    const { api } = makeMcpApi({ enabled: false, url: null, config: overviewConfig })
    render(<Settings {...settingsProps(api)} />)

    fireEvent.click(screen.getByRole('tab', { name: '隐私与存储' }))
    expect(screen.getByText('保存位置')).toBeTruthy()
    expect(screen.getByText('E:\\ShiguangData')).toBeTruthy()
    expect(screen.getByText('屏幕记录和识别出的文字保存在这台电脑上。')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /AI 助手的读取权限/ }))
    expect(await screen.findByRole('button', { name: '开启接入' })).toBeTruthy()
    expect(screen.getByRole('tab', { name: 'AI 助手' }).getAttribute('aria-selected')).toBe('true')

    fireEvent.click(screen.getByRole('tab', { name: '常规' }))
    expect(screen.getByText('正在记录')).toBeTruthy()
  })

  it('窗口保护失败时显示保护未生效，浏览器模式禁用开关', () => {
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api, { captureExclusion: { status: 'failed', code: 5 } })} />)
    expect(screen.getByText('保护未生效')).toBeTruthy()
    cleanup()
    render(<Settings {...settingsProps(api, {
      native: false,
      captureExclusion: { status: 'disabled' },
      exclusionDisabled: true,
      onDisconnect: vi.fn(),
    })} />)
    expect(screen.getAllByText('仅桌面端支持')).toHaveLength(2)
    expect((screen.getByRole('switch', { name: '截屏时隐藏拾光' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('switch', { name: '随电脑启动' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByRole('button', { name: '断开连接' })).toBeTruthy()
  })

  it('展示今日记录概览与随电脑启动开关', async () => {
    const onToggleAutoStart = vi.fn()
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api, { onToggleAutoStart })} />)

    expect(await screen.findByText(
      '今天已记录 70%（7 小时） · 游戏暂停 1 小时 · 另有 1 小时 30 分钟未记录',
    )).toBeTruthy()
    expect(screen.getByText('随电脑启动')).toBeTruthy()
    expect(screen.getByText('开机后在后台静默运行，不打扰桌面')).toBeTruthy()
    const toggle = screen.getByRole('switch', { name: '随电脑启动' })
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(toggle)
    expect(onToggleAutoStart).toHaveBeenCalledTimes(1)
  })

  it('没有记录数据时展示今天暂无记录', async () => {
    const { api } = makeMcpApi({ enabled: false, url: null }, {
      coverage: {
        ...coverageFixture,
        elapsed_sec: 36_000, foreground_sec: 0, unknown_sec: 0,
        paused_sec: 0, paused_game_sec: 0, paused_manual_sec: 0,
        gap_sec: 36_000, coverage_ratio: 0, recordable_coverage_ratio: 0,
      },
    })
    render(<Settings {...settingsProps(api)} />)
    expect(await screen.findByText('今天暂无记录')).toBeTruthy()
  })

  it('状态卡展示停止引导和独立异常副标题，不重复展示启停按钮', () => {
    const { api } = makeMcpApi({ enabled: false, url: null })
    const view = render(<Settings {...settingsProps(api, {
      capture: { ...capture, state: 'stopped' },
    })} />)
    expect(screen.getByText('已停止')).toBeTruthy()
    expect(screen.getByText('可在时间线右上角或系统托盘随时开启记录')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '开始记录' })).toBeNull()
    view.unmount()

    render(<Settings {...settingsProps(api, {
      capture: { ...capture, state: 'running', backendError: 'ocr_failed' },
    })} />)
    expect(screen.getByText('正在记录')).toBeTruthy()
    expect(screen.getByText('OCR 识别失败')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '停止记录' })).toBeNull()
  })

  it('切换标签不会丢失已保存的记录屏幕与助手设置', async () => {
    const { api, setMcp, setCaptureDisplays } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: overviewConfig,
    })
    render(<Settings {...settingsProps(api)} />)

    await screen.findByText('F27G30Q Pro')
    fireEvent.click(screen.getByRole('switch', { name: '记录 屏幕 2' }))
    await waitFor(() => expect(setCaptureDisplays).toHaveBeenCalledWith({
      mode: 'selected', selected_displays: ['\\\\.\\DISPLAY2'],
    }))

    fireEvent.click(screen.getByRole('tab', { name: 'AI 助手' }))
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: '7 天' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ window_hours: 168 }))
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByText(/排除应用（不分享的应用）/))
    fireEvent.change(screen.getByLabelText('排除应用名称'), { target: { value: 'SyntheticVault' } })
    fireEvent.click(screen.getByRole('button', { name: '添加' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ excluded_apps: ['SyntheticVault'] }))
    fireEvent.click(screen.getByText('跨网与远程接入（可选）'))
    const hostInput = screen.getByLabelText('这台电脑的域名')
    fireEvent.change(hostInput, { target: { value: 'pc.tailnet.ts.net' } })
    fireEvent.blur(hostInput)
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({
      allowed_hosts: ['pc.tailnet.ts.net'],
    }))

    fireEvent.click(screen.getByRole('tab', { name: '常规' }))
    expect(screen.getByRole('button', { name: '指定屏幕' }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByRole('switch', { name: '记录 屏幕 2' }).getAttribute('aria-checked')).toBe('false')

    fireEvent.click(screen.getByRole('tab', { name: 'AI 助手' }))
    expect(screen.getByRole('button', { name: '7 天' }).getAttribute('aria-pressed')).toBe('true')
    const advanced = screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ })
    if (advanced.getAttribute('aria-expanded') === 'false') fireEvent.click(advanced)
    expect(screen.getByText(/排除应用（不分享的应用） · 1 个/)).toBeTruthy()
    const remote = screen.getByText('跨网与远程接入（可选）')
    if (remote.closest('details')?.open === false) fireEvent.click(remote)
    expect((screen.getByLabelText('这台电脑的域名') as HTMLInputElement).value).toBe('pc.tailnet.ts.net')
    expect(screen.getByText('https://pc.tailnet.ts.net/mcp')).toBeTruthy()
  })
})

describe('记录屏幕', () => {
  it('显示友好名称与分辨率，并在全部屏幕和指定屏幕之间即时切换', async () => {
    const { api, setCaptureDisplays } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    expect(await screen.findByText('F27G30Q Pro')).toBeTruthy()
    expect(screen.getByText('主屏')).toBeTruthy()
    expect(screen.getByText('2560 × 1440')).toBeTruthy()
    expect(screen.getByText('1600 × 900 · 左侧')).toBeTruthy()
    expect(screen.getByRole('button', { name: '全部屏幕' }).getAttribute('aria-pressed')).toBe('true')

    fireEvent.click(screen.getByRole('button', { name: '指定屏幕' }))
    await waitFor(() => expect(setCaptureDisplays).toHaveBeenCalledWith({
      mode: 'selected',
      selected_displays: ['\\\\.\\DISPLAY2', '\\\\.\\DISPLAY1'],
    }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '指定屏幕' }).getAttribute('aria-pressed')).toBe('true'))
  })

  it('在全部屏幕模式下关闭某块屏幕会自动切入指定屏幕并保存剩余屏幕', async () => {
    const { api, setCaptureDisplays } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    await screen.findByText('F27G30Q Pro')
    fireEvent.click(screen.getByRole('switch', { name: '记录 屏幕 2' }))
    await waitFor(() => expect(setCaptureDisplays).toHaveBeenCalledWith({
      mode: 'selected',
      selected_displays: ['\\\\.\\DISPLAY2'],
    }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '指定屏幕' }).getAttribute('aria-pressed')).toBe('true'))
    expect(screen.getByRole('switch', { name: '记录 屏幕 2' }).getAttribute('aria-checked')).toBe('false')
  })

  it('阻止取消最后一块已选屏幕并显示温和内联提示', async () => {
    const { api, setCaptureDisplays } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    await screen.findByText('F27G30Q Pro')
    fireEvent.click(screen.getByRole('switch', { name: '记录 屏幕 2' }))
    await waitFor(() => expect(setCaptureDisplays).toHaveBeenCalledTimes(1))
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: '记录 屏幕 2' }).getAttribute('aria-checked')).toBe('false'))

    fireEvent.click(screen.getByRole('switch', { name: '记录 屏幕 1' }))
    expect(await screen.findByText('请至少保留一个要记录的屏幕')).toBeTruthy()
    expect(screen.getByRole('switch', { name: '记录 屏幕 1' }).getAttribute('aria-checked')).toBe('true')
    expect(setCaptureDisplays).toHaveBeenCalledTimes(1)
  })

  it('刷新会重新读取屏幕列表，保存失败时展示清晰中文错误', async () => {
    const { api, captureDisplays, setCaptureDisplays } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    await screen.findByText('F27G30Q Pro')
    expect(captureDisplays).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: '刷新屏幕列表' }))
    await waitFor(() => expect(captureDisplays).toHaveBeenCalledTimes(2))

    setCaptureDisplays.mockRejectedValueOnce(new Error('无法保存记录屏幕'))
    fireEvent.click(screen.getByRole('switch', { name: '记录 屏幕 2' }))
    expect(await screen.findByText('无法保存记录屏幕')).toBeTruthy()
    expect(screen.getByRole('switch', { name: '记录 屏幕 2' }).getAttribute('aria-checked')).toBe('true')
  })

  it('展示未连接的已选屏幕并标注未连接', async () => {
    const { api, captureDisplays } = makeMcpApi({ enabled: false, url: null })
    captureDisplays.mockResolvedValueOnce({
      mode: 'selected',
      selected_displays: ['\\\\.\\DISPLAY2', '\\\\.\\DISPLAY9'],
      displays: [
        overviewDisplays.displays[0],
        {
          id: '\\\\.\\DISPLAY9', label: '未连接屏幕', name: '', width: 0, height: 0,
          left: 0, top: 0, primary: false, position: '未连接', selected: true, connected: false,
        },
      ],
    })
    render(<Settings {...settingsProps(api)} />)

    expect(await screen.findByText('未连接屏幕')).toBeTruthy()
    expect(screen.getAllByText('未连接').length).toBeGreaterThan(0)
    expect(screen.getByRole('switch', { name: '记录 未连接屏幕' }).getAttribute('aria-checked')).toBe('true')
  })
})

describe('游戏模式与暂停状态', () => {
  it('切换自动暂停并即时保存自定义应用胶囊增删', async () => {
    const { api, setGameMode, gameModeState } = makeMcpApi({ enabled: false, url: null })
    render(<Settings {...settingsProps(api)} />)

    expect(await screen.findByText('游戏模式')).toBeTruthy()
    expect(await screen.findByText('检测到游戏时彻底休眠并释放显卡资源，游戏退出后自动恢复。')).toBeTruthy()
    const toggle = screen.getByRole('switch', { name: '打游戏时自动暂停' })
    expect(toggle.getAttribute('aria-checked')).toBe('true')

    fireEvent.click(screen.getByRole('button', { name: /自定义暂停应用/ }))
    const input = screen.getByLabelText('自定义暂停应用名称')
    fireEvent.change(input, { target: { value: 'cs2.exe' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(setGameMode).toHaveBeenCalledWith({ apps: ['cs2.exe'] }))
    expect(await screen.findByText('cs2.exe')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '移除 cs2.exe' }))
    await waitFor(() => expect(setGameMode).toHaveBeenLastCalledWith({ apps: [] }))
    await waitFor(() => expect(screen.queryByText('cs2.exe')).toBeNull())

    fireEvent.click(toggle)
    await waitFor(() => expect(setGameMode).toHaveBeenLastCalledWith({ enabled: false }))
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))
    expect(gameModeState).toHaveBeenCalledTimes(1)
  })

  it('游戏自动暂停显示应用名和立即恢复，手动暂停显示已暂停记录', async () => {
    const resume = vi.fn(async () => undefined)
    const { api } = makeMcpApi({ enabled: false, url: null })
    const view = render(<Settings {...settingsProps(api, {
      capture: { ...capture, paused: true, pauseReason: 'game', pausedApp: 'cs2.exe', resume },
    })} />)
    expect(screen.getByText('游戏暂停中 · cs2.exe')).toBeTruthy()
    expect(screen.getByText('游戏退出后自动恢复')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '立即恢复' }))
    await waitFor(() => expect(resume).toHaveBeenCalledTimes(1))
    view.unmount()

    render(<Settings {...settingsProps(api, {
      capture: { ...capture, paused: true, pauseReason: 'manual', pausedApp: null },
    })} />)
    expect(screen.getByText('已暂停记录')).toBeTruthy()
    expect(screen.queryByText('游戏退出后自动恢复')).toBeNull()
    expect(screen.getByRole('button', { name: '立即恢复' })).toBeTruthy()
  })
})

describe('隐私与存储', () => {
  it('更改保存位置默认收起，并在两种方式间切换动态按钮文案', async () => {
    const onChangeDataDir = vi.fn(async () => '已更改保存位置至 E:\\NewShiguangData，新记录将保存在新位置')
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={onChangeDataDir}
      onOpenAssistant={vi.fn()}
    />)

    expect(screen.queryByRole('dialog', { name: '更改保存位置' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'D:\\ShiguangData' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'E:\\ShiguangData' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '更改' }))
    expect(screen.getByRole('dialog', { name: '更改保存位置' })).toBeTruthy()
    expect(screen.getByPlaceholderText('例如 E:\\ShiguangData')).toBeTruthy()
    expect(screen.getByRole('button', { name: '确认移动' })).toBeTruthy()
    expect(screen.getByText('完成后将清理原位置中的已迁移文件。')).toBeTruthy()
    expect(screen.getByText('更改位置期间，拾光会暂时停止记录。')).toBeTruthy()

    fireEvent.click(screen.getByRole('radio', { name: /仅在新位置开始记录/ }))
    expect(screen.getByRole('button', { name: '确认更改' })).toBeTruthy()
    expect(screen.getByText('已有记录保留在原位置。')).toBeTruthy()

    fireEvent.click(screen.getByRole('radio', { name: /移动已有记录/ }))
    expect(screen.getByRole('button', { name: '确认移动' })).toBeTruthy()
    fireEvent.click(screen.getByRole('radio', { name: /仅在新位置开始记录/ }))
    fireEvent.change(screen.getByLabelText('新位置'), { target: { value: 'E:\\NewShiguangData' } })
    fireEvent.click(screen.getByRole('button', { name: '确认更改' }))
    await waitFor(() => expect(onChangeDataDir).toHaveBeenCalledWith('E:\\NewShiguangData', false))
    expect(await screen.findByText(/已更改保存位置至/)).toBeTruthy()
    expect(screen.queryByRole('dialog', { name: '更改保存位置' })).toBeNull()
  })

  it('环境变量覆盖时明确提示且不能修改保存位置', () => {
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)
    expect(screen.getByText(/环境变量 SHIGUANG_DATA_DIR 指定/)).toBeTruthy()
    expect((screen.getByRole('button', { name: '更改' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('应用记录规则支持添加、切换档位和移除', async () => {
    const { api, setPrivacyPolicy } = makeMcpApi(
      { enabled: false, url: null },
      { privacy: { app_rules: [{ match: 'wechat.exe', level: 'usage' }] } },
    )
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)

    const rulesButton = await screen.findByRole('button', { name: /应用记录规则/ })
    expect(rulesButton.textContent).toContain('1 个自定义')
    fireEvent.click(rulesButton)
    expect(screen.getByText('密码管理器')).toBeTruthy()
    expect(screen.getByText('聊天应用')).toBeTruthy()
    expect(screen.getByText('wechat.exe')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('wechat.exe 的记录方式'), { target: { value: 'deny' } })
    await waitFor(() => expect(setPrivacyPolicy).toHaveBeenCalledWith({
      app_rules: [{ match: 'wechat.exe', level: 'deny' }],
    }))

    fireEvent.change(screen.getByLabelText('自定义应用名称'), { target: { value: 'Telegram' } })
    fireEvent.change(screen.getByLabelText('自定义应用的记录方式'), { target: { value: 'title' } })
    fireEvent.click(screen.getByRole('button', { name: '＋ 添加应用' }))
    await waitFor(() => expect(setPrivacyPolicy).toHaveBeenLastCalledWith({
      app_rules: [
        { match: 'wechat.exe', level: 'deny' },
        { match: 'Telegram.exe', level: 'title' },
      ],
    }))
    expect(await screen.findByText('Telegram.exe')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '移除 wechat.exe' }))
    await waitFor(() => expect(setPrivacyPolicy).toHaveBeenLastCalledWith({
      app_rules: [{ match: 'Telegram.exe', level: 'title' }],
    }))
    await waitFor(() => expect(screen.queryByText('wechat.exe')).toBeNull())

    fireEvent.change(screen.getByLabelText('聊天应用记录方式'), { target: { value: 'content' } })
    await waitFor(() => expect(setPrivacyPolicy).toHaveBeenLastCalledWith({
      use_default_rules: true,
      chat_app_level: 'content',
    }))

    fireEvent.change(screen.getByLabelText('隐私与支付窗口记录方式'), { target: { value: 'normal' } })
    await waitFor(() => expect(setPrivacyPolicy).toHaveBeenLastCalledWith({
      protect_private_windows: false,
    }))
  })

  it('个人敏感词支持添加和移除并明确提示仅加密保存在本机', async () => {
    const { api, addPrivacyTerm, removePrivacyTerm } = makeMcpApi({ enabled: false, url: null })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)

    const keywordsButton = await screen.findByRole('button', { name: /个人敏感词保护/ })
    expect(keywordsButton.textContent).toContain('0 个')
    fireEvent.click(keywordsButton)
    expect(screen.getByText('仅加密保存在本机，入库前自动替换为 [自定义]，不可还原。')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('个人敏感词'), { target: { value: 'my-secret-code' } })
    fireEvent.click(screen.getByRole('button', { name: '添加' }))
    await waitFor(() => expect(addPrivacyTerm).toHaveBeenCalledWith('my-secret-code'))
    expect(await screen.findByText('m***e')).toBeTruthy()
    expect(screen.queryByText('my-secret-code')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '移除敏感词 m***e' }))
    await waitFor(() => expect(removePrivacyTerm).toHaveBeenCalledWith('0000000000000001'))
    await waitFor(() => expect(screen.queryByText('m***e')).toBeNull())
  })

  it('原图留存与空间支持查看占用并调整保留时长和容量上限', async () => {
    const { api, setStoragePolicy } = makeMcpApi({ enabled: false, url: null })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)
    expect(await screen.findByText('已用 272.0 MB / 上限 10.0 GB')).toBeTruthy()
    expect(screen.getByText(/可访问原图 12 张/)).toBeTruthy()

    fireEvent.change(screen.getByLabelText('原图保留时长'), { target: { value: '0' } })
    await waitFor(() => expect(setStoragePolicy).toHaveBeenCalledWith({ image_retention_days: 0 }))
    expect(await screen.findByText('将自动清理已有原图，文字记录与搜索不受影响。')).toBeTruthy()

    fireEvent.change(screen.getByLabelText('空间上限'), { target: { value: '5120' } })
    await waitFor(() => expect(setStoragePolicy).toHaveBeenLastCalledWith({ max_media_mb: 5120 }))
  })

  it('清理记录提供三项入口并先预览再确认', async () => {
    const { api, purgePreview, purgeStorage } = makeMcpApi({ enabled: false, url: null })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)
    expect(await screen.findByRole('heading', { name: '清理记录' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '清理最近 1 小时' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '清理今天' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '一键清空全部数据' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '清理今天' }))
    await waitFor(() => expect(purgePreview).toHaveBeenCalledWith(expect.objectContaining({
      scope: 'today',
    })))
    const dialog = await screen.findByRole('dialog', { name: '确认清理记录' })
    expect(within(dialog).getByText('确认清理今天？')).toBeTruthy()
    expect(within(dialog).getByText(/预计删除 1 条记录、1 个媒体文件/)).toBeTruthy()
    expect(within(dialog).getByText('保留所有 AI 助手授权和更早记录。')).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: '确认清理' }))
    await waitFor(() => expect(purgeStorage).toHaveBeenCalledWith(expect.objectContaining({
      scope: 'today', cutoff_ms: 2_000,
    })))
    expect(await screen.findByText('已清理 1 条记录 · 1 个媒体文件')).toBeTruthy()
  })

  it('一键全删明确警告并在完成后展示可验证空状态', async () => {
    const onPurgeComplete = vi.fn()
    const { api, purgePreview, purgeStorage, storagePolicy, privacyPolicy } = makeMcpApi({
      enabled: false, url: null,
    })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
      onPurgeComplete={onPurgeComplete}
    />)
    await screen.findByText('已用 272.0 MB / 上限 10.0 GB')
    fireEvent.click(screen.getByRole('button', { name: '一键清空全部数据' }))
    await waitFor(() => expect(purgePreview).toHaveBeenCalledWith(expect.objectContaining({
      scope: 'all',
    })))
    const dialog = await screen.findByRole('dialog', { name: '确认清理记录' })
    expect(within(dialog).getByText('确认清空全部数据？')).toBeTruthy()
    expect(within(dialog).getByText(/预计删除 3 条记录、2 个媒体文件/)).toBeTruthy()
    expect(within(dialog).getByText(
      '同时吊销所有 AI 助手授权并停止记录，已发给助手的外部内容无法追回',
    )).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: '确认清空全部数据' }))
    await waitFor(() => expect(purgeStorage).toHaveBeenCalledWith(expect.objectContaining({
      scope: 'all', cutoff_ms: 2_000,
    })))
    expect(await screen.findByText('已清空：0 条记录 · 0 个媒体文件 · 0 个有效授权')).toBeTruthy()
    expect(storagePolicy).toHaveBeenCalledTimes(2)
    expect(privacyPolicy).toHaveBeenCalledTimes(2)
    expect(onPurgeComplete).toHaveBeenCalled()
  })

  it('全删部分失败时不谎称已清空', async () => {
    const { api } = makeMcpApi({ enabled: false, url: null }, {
      purgeResult: {
        status: 'partial',
        partial: true,
        verified_empty: false,
        observations: 1,
        media_files: 2,
        active_agents: 0,
        verification: {
          observations: 1,
          media_files: 2,
          thumbnail_files: 0,
          searchable_records: 1,
          active_agents: 0,
          audit_records: 0,
          capture_enabled: false,
          mcp_enabled: false,
          verified_empty: false,
        },
      },
    })
    render(<StorageSettings
      api={api}
      native
      dataDir="E:\\ShiguangData"
      dataDirFromEnv={false}
      onChangeDataDir={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)
    await screen.findByRole('heading', { name: '清理记录' })
    fireEvent.click(screen.getByRole('button', { name: '一键清空全部数据' }))
    const dialog = await screen.findByRole('dialog', { name: '确认清理记录' })
    fireEvent.click(within(dialog).getByRole('button', { name: '确认清空全部数据' }))
    expect(await screen.findByText('部分内容待清理：1 条记录 · 2 个媒体文件 · 0 个有效授权')).toBeTruthy()
    expect(screen.queryByText('已清空：0 条记录 · 0 个媒体文件 · 0 个有效授权')).toBeNull()
  })
})

describe('AI 助手', () => {
  it('独立助手沿用标题默认值，切换时间不扩大权限，轮换与吊销只作用于当前助手', async () => {
    const { api } = makeMcpApi({ enabled: true, agent_mode: true, config: overviewConfig })
    const copy = vi.fn().mockResolvedValue(undefined)
    mockClipboard(copy)
    const base: Agent = {
      ...overviewConfig, agent_id: 'legacy-default', display_name: '原有连接', client_type: 'legacy',
      allowed_apps: [], status: 'active', revision: 1, preset: 'overview', last_used_ms: null,
      max_excerpt_lines: 3, max_excerpt_chars: 600,
    }
    let assistant: Agent = { ...base, agent_id: 'a', display_name: 'Muse', preset: 'titles', allow_titles: true }
    api.agents = {
      list: async () => ({ agents: [base] }),
      create: vi.fn(async () => ({ ...assistant, token: 'fixture-created' })),
      update: vi.fn(async (_id: string, input: Partial<AgentSettings>) => {
        assistant = { ...assistant, ...input }
        return assistant
      }),
      rotate: vi.fn(async () => ({ ...assistant, token: 'fixture-rotated' })),
      revoke: vi.fn(async () => ({ ...assistant, status: 'revoked' as const })),
    }
    render(<AssistantSettings api={api} />)
    fireEvent.click(await screen.findByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    expect(await screen.findByText('原有连接（兼容）')).toBeTruthy()
    expect(screen.getByText(/原有连接可能由多个助手共用/)).toBeTruthy()
    fireEvent.click(screen.getByText('＋ 添加助手'))
    fireEvent.change(screen.getByLabelText('助手名称'), { target: { value: 'Muse' } })
    fireEvent.click(screen.getByText('创建助手'))
    const card = within((await screen.findByText('Muse')).closest('details')!)
    expect(api.agents.create).toHaveBeenCalledWith({ display_name: 'Muse', preset: 'titles', window_hours: 24 })
    expect(card.getByText(/最近 24 小时 · 概览与标题/)).toBeTruthy()
    expect(screen.queryByText('fixture-created')).toBeNull()
    fireEvent.click(screen.getByText('复制访问密钥'))
    await waitFor(() => expect(copy).toHaveBeenCalledWith('fixture-created'))
    fireEvent.click(screen.getByText('我已保存'))
    fireEvent.click(screen.getByText('Muse'))
    fireEvent.change(card.getByLabelText('可查看的时间'), { target: { value: '168' } })
    expect(await card.findByText(/最近 7 天 · 概览与标题/)).toBeTruthy()
    expect(api.agents.update).toHaveBeenCalledWith('a', { window_hours: 168 })
    fireEvent.change(card.getByLabelText('可读取的内容'), { target: { value: 'excerpts' } })
    expect(await card.findByText(/最近 7 天 · 允许文字摘录/)).toBeTruthy()
    fireEvent.click(card.getByText('重置此助手密钥'))
    fireEvent.click(await screen.findByText('复制访问密钥'))
    await waitFor(() => expect(copy).toHaveBeenLastCalledWith('fixture-rotated'))
    fireEvent.click(card.getByText('吊销访问'))
    await waitFor(() => expect(screen.queryByText('Muse')).toBeNull())
    expect(api.agents.revoke).toHaveBeenCalledWith('a')
    expect(screen.getByText('原有连接（兼容）')).toBeTruthy()
    expect(screen.queryByText('复制访问密钥')).toBeNull()
  })

  it('主画面保持四步极简，域名、助手与审计都收进一个折叠区', async () => {
    const { api } = makeMcpApi({
      enabled: false, url: null, token_configured: false, token_state: 'missing', config: overviewConfig,
    })
    render(<AssistantSettings api={api} />)

    expect(await screen.findByRole('heading', { name: '安装拾光 Skill' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '连接地址（本机与局域网）' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '通信密码' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '读取范围（🔒 只读）' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '复制安装提示词' })).toBeTruthy()
    expect(screen.getByText('http://127.0.0.1:8765/mcp')).toBeTruthy()
    expect(screen.getByRole('switch', { name: '允许局域网访问' }).getAttribute('aria-checked')).toBe('false')
    expect(screen.getByText('•••• •••• •••• ••••')).toBeTruthy()
    expect(screen.getAllByRole('radio')).toHaveLength(3)
    expect(screen.getByRole('button', { name: '24 小时' }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByRole('button', { name: '开启接入' })).toBeTruthy()
    expect(screen.queryByText('允许转发域名（allowed_hosts）')).toBeNull()
    expect(screen.queryByText('访问记录')).toBeNull()
    expect(screen.queryByText('已授权的助手')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
    expect(screen.getByText('打开你的 AI 助手。')).toBeTruthy()
    expect(screen.getByText('本机助手快捷接入')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    expect(screen.getByRole('heading', { name: '访问记录' })).toBeTruthy()
    expect(screen.getByText('连接检测与跨网')).toBeTruthy()
    expect(screen.getByText('高级设置')).toBeTruthy()
    expect(screen.getByRole('button', { name: '保存端口' })).toBeTruthy()
  })

  it('首次开启自动准备通信密码，可复制且刷新后只留掩码', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const secret = 'synthetic-generated-secret-value'
    const { api } = makeMcpApi({
      enabled: false, url: null, token_configured: false, token_state: 'missing', config: overviewConfig,
    }, { enableToken: secret })
    render(<AssistantSettings api={api} />)

    fireEvent.click(await screen.findByRole('button', { name: '开启接入' }))
    expect(await screen.findByText('通信密码已准备')).toBeTruthy()
    expect(screen.getByText('接入已开启')).toBeTruthy()
    expect(screen.getByRole('button', { name: '已开启接入（点击关闭）' })).toBeTruthy()
    expect(screen.queryByText(secret)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '显示密码' }))
    expect(screen.getByText(secret)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '隐藏密码' }))
    expect(screen.queryByText(secret)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '复制密码' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(secret))
    expect(await screen.findByText('密码已复制，请填入 AI 助手的安全凭据区')).toBeTruthy()
  })

  it('剪贴板失败时真实报错，允许再次尝试复制', async () => {
    const writeText = vi.fn()
      .mockRejectedValueOnce(new Error('clipboard denied'))
      .mockResolvedValueOnce(undefined)
    mockClipboard(writeText)
    const secret = 'synthetic-generated-secret-value'
    const { api } = makeMcpApi({
      enabled: false, url: null, token_configured: false, token_state: 'missing', config: overviewConfig,
    }, { enableToken: secret })
    render(<AssistantSettings api={api} />)

    fireEvent.click(await screen.findByRole('button', { name: '开启接入' }))
    await screen.findByText('通信密码已准备')
    fireEvent.click(screen.getByRole('button', { name: '复制密码' }))
    expect((await screen.findByRole('alert')).textContent).toContain('复制失败')
    expect(screen.queryByText('密码已复制，请填入 AI 助手的安全凭据区')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '复制密码' }))
    expect(await screen.findByText('密码已复制，请填入 AI 助手的安全凭据区')).toBeTruthy()
    expect(writeText).toHaveBeenCalledTimes(2)
  })

  it('三档读取范围即时保存，自定义组合原样保留', async () => {
    const { api, setMcp } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: overviewConfig,
    })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('radio', { name: /概览与标题/ }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({
      allow_titles: true, allow_uia: false, allow_ocr: false,
      allow_ocr_lines: false, allow_visual: false, redact_sensitive: true,
    }))
    fireEvent.click(screen.getByRole('radio', { name: /概览、标题与文字/ }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({
      allow_titles: true, allow_uia: true, allow_ocr: true,
      allow_ocr_lines: false, allow_visual: false, redact_sensitive: true,
    }))
    cleanup()

    const custom = {
      ...overviewConfig,
      allow_titles: true, allow_uia: true, allow_ocr: false,
    }
    const second = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: custom,
    })
    render(<AssistantSettings api={second.api} />)
    await screen.findByText('接入已开启')
    expect(screen.getByText(/当前为自定义权限/)).toBeTruthy()
    expect(second.setMcp).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByText('自定义权限细节'))
    fireEvent.click(screen.getByRole('switch', { name: '应用中的文字' }))
    await waitFor(() => expect(second.setMcp).toHaveBeenCalledWith({ allow_uia: false }))
  })

  it('高级权限细节保留人话开关与可折叠选项', async () => {
    const custom = {
      ...overviewConfig,
      allow_titles: true, allow_ocr: true, allow_ocr_lines: true,
    }
    const { api, setMcp } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: custom,
    })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    const details = screen.getByText('自定义权限细节').closest('details')!
    expect(details.open).toBe(false)
    fireEvent.click(screen.getByText('自定义权限细节'))
    expect(screen.getByRole('switch', { name: '窗口标题' })).toBeTruthy()
    expect(screen.getByText('例如文档、网页和对话中的文字。')).toBeTruthy()
    expect(screen.getByRole('switch', { name: '从截图识别的文字' })).toBeTruthy()
    expect(screen.getByRole('switch', { name: '逐行文字和屏幕位置' })).toBeTruthy()
    expect(screen.getByRole('switch', { name: '查看截图画面（允许读取截图原图与视觉分析）' })).toBeTruthy()
    const redact = screen.getByRole('switch', { name: '隐藏可识别的敏感信息（例如手机号、验证码和访问密钥）' })
    fireEvent.click(redact)
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ redact_sensitive: false }))
  })

  it('时间胶囊即时保存并保留非标准小时数选项', async () => {
    const customHours = { ...overviewConfig, window_hours: 12 }
    const { api, setMcp } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: customHours,
    })
    render(<AssistantSettings api={api} />)

    const group = await screen.findByRole('group', { name: '可查看的时间' })
    expect(within(group).getByRole('button', { name: '最近 12 小时' }).getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(within(group).getByRole('button', { name: '7 天' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ window_hours: 168 }))
  })

  it('排除应用支持即时移除、添加与自动去重', async () => {
    const config = { ...overviewConfig, excluded_apps: ['SyntheticVault'] }
    const { api, setMcp } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config,
    })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    const summary = screen.getByText(/排除应用（不分享的应用） · 1 个/)
    fireEvent.click(summary)
    expect(screen.getByText('已启用默认隐私保护')).toBeTruthy()
    expect(screen.getByText('应用名称包含该文字的记录将被隐藏')).toBeTruthy()
    expect(document.querySelector('textarea')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '移除' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ excluded_apps: [] }))
    await waitFor(() => expect(screen.queryByText('SyntheticVault')).toBeNull())

    fireEvent.change(screen.getByLabelText('排除应用名称'), { target: { value: 'ExtraApp' } })
    fireEvent.click(screen.getByRole('button', { name: '添加' }))
    await waitFor(() => expect(setMcp).toHaveBeenLastCalledWith({ excluded_apps: ['ExtraApp'] }))
    const calls = setMcp.mock.calls.length
    fireEvent.change(screen.getByLabelText('排除应用名称'), { target: { value: 'extraapp' } })
    fireEvent.click(screen.getByRole('button', { name: '添加' }))
    expect(setMcp).toHaveBeenCalledTimes(calls)
  })

  it('访问记录用大白话展示元数据并隐藏内部工具名', async () => {
    const records = [
      auditRecord({ request_id: 'audit-1', tool: 'data_range', returned_items: 1 }),
      auditRecord({
        request_id: 'audit-2', requested_start_ms: 0, requested_end_ms: 7_200_000,
        returned_items: 8,
      }),
      auditRecord({
        request_id: 'audit-3', agent_id: 'agent-b', agent_name: 'Codex',
        tool: 'evidence', returned_lines: 2, returned_chars: 126,
      }),
    ]
    const { api } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true,
      config: overviewConfig,
      recent_calls: [{ at: '2026-12-18T01:05:00+00:00', tool: 'recent_context', status: 'succeeded' }],
    }, { audit: records })
    render(<AssistantSettings api={api} />)

    expect(await screen.findByText(/最近访问/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByRole('button', { name: /^访问记录/ }))
    expect(screen.getByRole('heading', { name: '最近访问' })).toBeTruthy()
    expect(await screen.findByText(/Muse · .* · 查看了最近 2 小时活动概览 · 返回 8 条/)).toBeTruthy()
    expect(screen.getByText(/Codex · .* · 查看了 2 行文字，共 126 字/)).toBeTruthy()
    expect(screen.queryByText('recent_context')).toBeNull()
    expect(screen.queryByText('evidence')).toBeNull()
    expect(screen.getByText('只记录调用元数据，不保存查询词、正文或密钥。')).toBeTruthy()
  })

  it('访问记录支持按助手和状态筛选并导出 JSON / CSV', async () => {
    const records = [
      auditRecord({ request_id: 'a1', agent_id: 'agent-a', agent_name: 'Muse' }),
      auditRecord({
        request_id: 'a2', agent_id: 'agent-b', agent_name: 'Codex',
        status: 'error', tool: 'evidence', error_code: 'invalid_parameters',
      }),
    ]
    const { api, audit, exportAudit } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true,
      config: overviewConfig,
    }, { audit: records })
    const originalCreate = URL.createObjectURL
    const originalRevoke = URL.revokeObjectURL
    const createObjectURL = vi.fn(() => 'blob:synthetic-audit')
    const revokeObjectURL = vi.fn()
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true })
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    try {
      render(<AssistantSettings api={api} />)
      await screen.findByText('接入已开启')
      fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
      fireEvent.click(screen.getByRole('button', { name: /^访问记录/ }))
      await waitFor(() => expect(audit).toHaveBeenCalledWith({ limit: 50 }))

      fireEvent.change(screen.getByLabelText('按助手筛选'), { target: { value: 'agent-b' } })
      await waitFor(() => expect(audit).toHaveBeenLastCalledWith({
        limit: 50, agent_id: 'agent-b',
      }))
      fireEvent.change(screen.getByLabelText('按状态筛选'), { target: { value: 'error' } })
      await waitFor(() => expect(audit).toHaveBeenLastCalledWith({
        limit: 50, agent_id: 'agent-b', status: 'error',
      }))

      fireEvent.click(screen.getByRole('button', { name: '导出记录（JSON）' }))
      await waitFor(() => expect(exportAudit).toHaveBeenCalledWith(
        { agent_id: 'agent-b', status: 'error' }, 'json',
      ))
      expect(createObjectURL).toHaveBeenCalledTimes(1)
      expect(click).toHaveBeenCalled()
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:synthetic-audit')

      fireEvent.click(screen.getByRole('button', { name: '导出记录（CSV）' }))
      await waitFor(() => expect(exportAudit).toHaveBeenLastCalledWith(
        { agent_id: 'agent-b', status: 'error' }, 'csv',
      ))
    } finally {
      Object.defineProperty(URL, 'createObjectURL', { value: originalCreate, configurable: true })
      Object.defineProperty(URL, 'revokeObjectURL', { value: originalRevoke, configurable: true })
    }
  })

  it('连接助手支持保存域名、分别复制命令地址说明，并切换本机助手', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const { api, setMcp } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: overviewConfig,
    })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByText('跨网与远程接入（可选）'))
    const hostInput = screen.getByLabelText('这台电脑的域名')
    fireEvent.change(hostInput, { target: { value: 'pc.tailnet.ts.net' } })
    fireEvent.blur(hostInput)
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ allowed_hosts: ['pc.tailnet.ts.net'] }))
    await screen.findByText('https://pc.tailnet.ts.net/mcp')

    fireEvent.click(screen.getByRole('button', { name: '复制 Tailscale 命令' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(
      'tailscale serve --bg --set-path /mcp http://127.0.0.1:8765/mcp',
    ))
    fireEvent.click(screen.getByRole('button', { name: '复制连接地址' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('https://pc.tailnet.ts.net/mcp'))
    fireEvent.click(screen.getByRole('button', { name: '复制接入说明' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining('Muse Custom Connector URL: https://pc.tailnet.ts.net/mcp')))
    const guide = writeText.mock.calls.at(-1)?.[0] as string
    expect(guide).not.toMatch(/synthetic|secret|generated_token/i)

    fireEvent.click(screen.getByRole('tab', { name: '本机直连（OpenClaw / Codex 等）' }))
    expect(screen.getAllByText('http://127.0.0.1:8765/mcp').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '复制地址' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('http://127.0.0.1:8765/mcp'))
  })

  it('生成新密码时保留高级区里未保存的输入与展开状态', async () => {
    const rotated = 'synthetic-rotated-secret-value'
    const { api } = makeMcpApi({
      enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, config: overviewConfig,
    }, { rotateToken: rotated })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByText(/排除应用（不分享的应用）/))
    fireEvent.change(screen.getByLabelText('排除应用名称'), { target: { value: 'DraftApp' } })
    fireEvent.click(screen.getByText('自定义权限细节'))
    expect(screen.getByRole('switch', { name: '窗口标题' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '生成新密码' }))
    expect(await screen.findByText('新的通信密码已生成')).toBeTruthy()
    expect(screen.getByLabelText('排除应用名称')).toHaveProperty('value', 'DraftApp')
    expect(screen.getByRole('switch', { name: '窗口标题' })).toBeTruthy()
    expect(screen.queryByText(rotated)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '显示密码' }))
    expect(screen.getByText(rotated)).toBeTruthy()
  })

  it('兼容只返回 enabled 和 url 的旧服务响应', async () => {
    const { api } = makeMcpApi({ enabled: false, url: null })
    render(<AssistantSettings api={api} />)
    fireEvent.click(await screen.findByRole('button', { name: '开启接入' }))
    expect(await screen.findByText('接入已开启')).toBeTruthy()
    expect(api.setMcp).toHaveBeenCalledWith({ enabled: true })
  })
})
