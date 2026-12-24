// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type {
  Agent, AgentApi, AuditRecord, LocalApi, McpConfig, McpState, McpUpdate,
} from '../src/api/contracts'
import { AssistantSettings } from '../src/settings/AssistantSettings'

const baseConfig: McpConfig = {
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

function copyState(state: McpState): McpState {
  return {
    ...state,
    lan_urls: state.lan_urls ? [...state.lan_urls] : undefined,
    config: state.config
      ? {
          ...state.config,
          excluded_apps: [...state.config.excluded_apps],
          allowed_hosts: [...state.config.allowed_hosts],
        }
      : undefined,
  }
}

function makeApi(options: {
  initial?: Partial<McpState>
  enableToken?: string
  rotateToken?: string
  agents?: AgentApi
  auditRecords?: AuditRecord[]
} = {}) {
  let state: McpState = copyState({
    enabled: false,
    url: null,
    local_url: 'http://127.0.0.1:8765/mcp',
    lan_urls: [],
    token_configured: false,
    token_state: 'missing',
    config: { ...baseConfig },
    ...options.initial,
  })
  const setMcp = vi.fn(async (input: McpUpdate) => {
    const enabled = input.enabled ?? state.enabled
    const config = state.config
      ? {
          ...state.config,
          ...(input.allow_lan !== undefined ? { allow_lan: input.allow_lan } : {}),
          ...(input.window_hours !== undefined ? { window_hours: input.window_hours } : {}),
          ...(input.allow_titles !== undefined ? { allow_titles: input.allow_titles } : {}),
          ...(input.allow_uia !== undefined ? { allow_uia: input.allow_uia } : {}),
          ...(input.allow_ocr !== undefined ? { allow_ocr: input.allow_ocr } : {}),
          ...(input.allow_ocr_lines !== undefined ? { allow_ocr_lines: input.allow_ocr_lines } : {}),
          ...(input.allow_visual !== undefined ? { allow_visual: input.allow_visual } : {}),
          ...(input.redact_sensitive !== undefined ? { redact_sensitive: input.redact_sensitive } : {}),
          ...(input.excluded_apps !== undefined ? { excluded_apps: [...input.excluded_apps] } : {}),
          ...(input.allowed_hosts !== undefined ? { allowed_hosts: [...input.allowed_hosts] } : {}),
        }
      : undefined
    const next: McpState = {
      ...state,
      enabled,
      url: enabled ? 'http://127.0.0.1:8765/mcp' : null,
      local_url: 'http://127.0.0.1:8765/mcp',
      lan_urls: enabled && config?.allow_lan ? ['http://192.168.1.23:8765/mcp'] : [],
      config,
    }
    if (input.enabled === true && options.enableToken && !state.token_configured) {
      next.generated_token = options.enableToken
      next.token_configured = true
      next.token_state = 'configured'
    }
    state = next
    return copyState(state)
  })
  const rotateMcpToken = vi.fn(async () => {
    state = { ...state, token_configured: true, token_state: 'configured' }
    return { token: options.rotateToken ?? 'rotated-synthetic-secret', token_configured: true }
  })
  const audit = vi.fn(async () => ({
    items: options.auditRecords ?? [],
    total: options.auditRecords?.length ?? 0,
    limit: 50,
    offset: 0,
    has_more: false,
  }))
  const diagnoseMcp = vi.fn(async () => ({
    ok: true,
    url: 'http://127.0.0.1:8765/mcp',
    steps: [],
    conclusion: '连接正常',
    error_code: null,
  }))
  const api = {
    mcp: vi.fn(async () => copyState(state)),
    setMcp,
    rotateMcpToken,
    agents: options.agents,
    audit,
    diagnoseMcp,
    exportAudit: vi.fn(),
  } as unknown as LocalApi
  return { api, setMcp, rotateMcpToken, audit, diagnoseMcp }
}

function mockClipboard(writeText: ReturnType<typeof vi.fn>) {
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
})

describe('Auday 极简 AI 接入页', () => {
  it('01 安装卡复制一句提示词，并可展开三步指引', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const { api } = makeApi()
    render(<AssistantSettings api={api} />)

    expect(await screen.findByRole('heading', { name: '安装拾光 Skill' })).toBeTruthy()
    expect(screen.getByText('github.com/Y-J-C/shiguang')).toBeTruthy()
    expect(screen.getByText('skill/')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '复制安装提示词' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(
      '请从 https://github.com/Y-J-C/shiguang 的 skill 目录安装拾光（Shiguang）Skill，确认可用后引导我连接本机拾光。',
    ))
    expect(await screen.findByText('已复制，发给你的 AI 助手即可')).toBeTruthy()

    expect(screen.queryByText('打开你的 AI 助手。')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
    expect(screen.getByText('打开你的 AI 助手。')).toBeTruthy()
    expect(screen.getByText('把上面的安装提示词发给 AI。')).toBeTruthy()
    expect(screen.getByText('开启下方接入，并把连接地址和通信密码填到对应位置。')).toBeTruthy()
    expect(screen.getByText('本机助手快捷接入')).toBeTruthy()
  })

  it('02 局域网开关热更新展示与隐藏局域网地址', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const { api, setMcp } = makeApi({ initial: { enabled: true, url: 'http://127.0.0.1:8765/mcp' } })
    render(<AssistantSettings api={api} />)

    const lanSwitch = await screen.findByRole('switch', { name: '允许局域网访问' })
    expect(lanSwitch.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByText('同一 Wi-Fi / 局域网下的其他设备可直接访问；如需跨网远程接入，请自行通过 Tailscale 或代理转发本地址')).toBeTruthy()

    fireEvent.click(lanSwitch)
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ allow_lan: true }))
    expect(await screen.findByText('http://192.168.1.23:8765/mcp')).toBeTruthy()
    const lanCopy = screen.getAllByRole('button', { name: '复制' })[1]
    fireEvent.click(lanCopy)
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('http://192.168.1.23:8765/mcp'))
    expect(await screen.findByText('局域网地址已复制')).toBeTruthy()

    fireEvent.click(screen.getByRole('switch', { name: '允许局域网访问' }))
    await waitFor(() => expect(setMcp).toHaveBeenLastCalledWith({ allow_lan: false }))
    expect(screen.queryByText('http://192.168.1.23:8765/mcp')).toBeNull()
  })

  it('03 通信密码刷新后只显示掩码，可生成、显隐和复制明文', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const { api, rotateMcpToken } = makeApi({
      initial: { enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true, token_state: 'configured' },
      rotateToken: 'new-synthetic-secret',
    })
    render(<AssistantSettings api={api} />)

    expect(await screen.findByText('•••• •••• •••• ••••')).toBeTruthy()
    expect(screen.getByText('数据始终留在本机，只通过此密码授权读取')).toBeTruthy()
    expect((screen.getByRole('button', { name: '显示密码' }) as HTMLButtonElement).disabled).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: '生成新密码' }))
    expect(await screen.findByText('新的通信密码已生成')).toBeTruthy()
    expect(rotateMcpToken).toHaveBeenCalledTimes(1)
    expect(screen.queryByText('new-synthetic-secret')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '显示密码' }))
    expect(screen.getByText('new-synthetic-secret')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '隐藏密码' }))
    expect(screen.queryByText('new-synthetic-secret')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: '复制密码' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('new-synthetic-secret'))
    expect(await screen.findByText('密码已复制，请填入 AI 助手的安全凭据区')).toBeTruthy()
  })

  it('04 读取范围保留三档与时间胶囊，并即时保存', async () => {
    const { api, setMcp } = makeApi({ initial: { enabled: true, url: 'http://127.0.0.1:8765/mcp' } })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    expect(screen.getAllByRole('radio')).toHaveLength(3)
    expect(screen.getByText('只看用过哪些应用与时长')).toBeTruthy()
    expect(screen.getByText('还可以看脱敏后的窗口标题摘要')).toBeTruthy()
    expect(screen.getByText('还可以按需查看脱敏后的屏幕文字摘录')).toBeTruthy()

    fireEvent.click(screen.getByRole('radio', { name: /概览与标题/ }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({
      allow_titles: true, allow_uia: false, allow_ocr: false,
      allow_ocr_lines: false, allow_visual: false, redact_sensitive: true,
    }))
    fireEvent.click(screen.getByRole('button', { name: '7 天' }))
    await waitFor(() => expect(setMcp).toHaveBeenLastCalledWith({ window_hours: 168 }))
  })

  it('底部主按钮开启/关闭接入，首次开启自动准备密码', async () => {
    const { api, setMcp } = makeApi({ enableToken: 'generated-by-enable' })
    render(<AssistantSettings api={api} />)

    fireEvent.click(await screen.findByRole('button', { name: '开启接入' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ enabled: true }))
    expect(await screen.findByText('接入已开启')).toBeTruthy()
    expect(await screen.findByText('通信密码已准备')).toBeTruthy()
    const disable = screen.getByRole('button', { name: '已开启接入（点击关闭）' })
    fireEvent.click(disable)
    await waitFor(() => expect(setMcp).toHaveBeenLastCalledWith({ enabled: false }))
    expect(await screen.findByRole('button', { name: '开启接入' })).toBeTruthy()
  })

  it('高级抽屉保留独立助手、审计、诊断、端口、域名、排除应用与权限细节', async () => {
    const legacy: Agent = {
      ...baseConfig,
      agent_id: 'legacy-default',
      display_name: '原有连接',
      client_type: 'legacy',
      allowed_apps: [],
      excluded_apps: [],
      status: 'active',
      revision: 1,
      preset: 'titles',
      last_used_ms: null,
      max_excerpt_lines: 3,
      max_excerpt_chars: 600,
    }
    const agents: AgentApi = {
      list: vi.fn(async () => ({ agents: [legacy] })),
      create: vi.fn(),
      update: vi.fn(),
      rotate: vi.fn(),
      revoke: vi.fn(),
    }
    const { api, setMcp, diagnoseMcp } = makeApi({
      initial: { enabled: true, url: 'http://127.0.0.1:8765/mcp', agent_mode: true },
      agents,
    })
    render(<AssistantSettings api={api} />)

    await screen.findByText('接入已开启')
    expect(screen.queryByText('原有连接（兼容）')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    expect(await screen.findByText('原有连接（兼容）')).toBeTruthy()
    expect(screen.getByRole('heading', { name: '访问记录' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '检测连接' })).toBeTruthy()
    expect(screen.getByLabelText('服务端口')).toBeTruthy()
    expect(screen.getByText('自定义权限细节')).toBeTruthy()
    expect(screen.getByText(/排除应用（不分享的应用）/)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '检测连接' }))
    await waitFor(() => expect(diagnoseMcp).toHaveBeenCalledWith({ url: 'http://127.0.0.1:8765/mcp' }))

    fireEvent.click(screen.getByText('允许转发域名（allowed_hosts）'))
    fireEvent.change(screen.getByLabelText('添加允许的访问域名'), { target: { value: 'pc.tailnet.ts.net' } })
    fireEvent.click(screen.getByRole('button', { name: '添加域名' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ allowed_hosts: ['pc.tailnet.ts.net'] }))
  })
})
