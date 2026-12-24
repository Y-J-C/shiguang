// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from '../src/App'
import type {
  AgentApi, LocalApi, McpConfig, McpDiagnoseResult, McpState, McpUpdate,
} from '../src/api/contracts'
import { LocalApiError } from '../src/api/httpClient'
import { Onboarding } from '../src/Onboarding'
import { AssistantSettings } from '../src/settings/AssistantSettings'
import type { CaptureController } from '../src/settings/capture'
import { ConnectionSetup } from '../src/settings/ConnectionSetup'
import {
  CLOUDFLARE_TRUST_BOUNDARY,
  FRP_TRUST_BOUNDARY,
  TAILSCALE_TRUST_BOUNDARY,
  cloudflareSetup,
  frpSetup,
  recommendedPrompt,
  tailscaleSetup,
} from '../src/settings/connectionTemplates'

vi.mock('@tauri-apps/api/core', () => ({ invoke: vi.fn(), isTauri: vi.fn(() => false) }))
vi.mock('@tauri-apps/api/event', () => ({ listen: vi.fn(async () => () => {}) }))

const overviewConfig: McpConfig = {
  host: '127.0.0.1', port: 8765, path: '/mcp', window_hours: 24,
  allow_titles: false, allow_uia: false, allow_ocr: false, allow_ocr_lines: false,
  allow_visual: false, redact_sensitive: true, excluded_apps: [], allowed_hosts: [],
  use_default_exclusions: true,
}

function makeApi(options: {
  state?: Partial<McpState>
  diagnose?: () => Promise<McpDiagnoseResult>
  failPort?: LocalApiError
} = {}) {
  let state: McpState = {
    enabled: true, url: 'http://127.0.0.1:8765/mcp', token_configured: true,
    token_state: 'configured', config: { ...overviewConfig, allowed_hosts: [] },
    ...options.state,
  }
  const setMcp = vi.fn(async (input: McpUpdate) => {
    if (input.port !== undefined && options.failPort) throw options.failPort
    const config: McpConfig = state.config
      ? { ...state.config, excluded_apps: [...state.config.excluded_apps], allowed_hosts: [...state.config.allowed_hosts] }
      : { ...overviewConfig, allowed_hosts: [] }
    if (input.port !== undefined) config.port = input.port
    if (input.allowed_hosts !== undefined) config.allowed_hosts = [...input.allowed_hosts]
    state = {
      ...state,
      enabled: input.enabled ?? state.enabled,
      url: input.enabled === false ? null : state.url ?? 'http://127.0.0.1:8765/mcp',
      config,
    }
    return { ...state, config: { ...config, excluded_apps: [...config.excluded_apps], allowed_hosts: [...config.allowed_hosts] } }
  })
  const diagnoseMcp = vi.fn(options.diagnose ?? (async () => ({
    ok: true, url: 'http://127.0.0.1:8765/mcp',
    steps: [
      { id: 'listener', label: '本机监听', status: 'ok', detail: 'GET 返回 405（当前服务使用 POST 查询），继续协议检测' },
      { id: 'initialize', label: '协议握手', status: 'ok', detail: '已完成 MCP 协议握手（shiguang 1.0.0）' },
      { id: 'tools_list', label: '工具列表', status: 'ok', detail: '已读取工具列表（8 个工具）' },
      { id: 'data_range', label: '授权范围', status: 'ok', detail: '已读取授权范围与权限' },
      { id: 'recent_context', label: '近期活动查询', status: 'ok', detail: '已成功读取近期活动' },
    ],
    conclusion: '连接正常，已完成 MCP 协议握手并成功读取授权范围与近期活动。',
    error_code: null,
  })))
  const api = {
    mcp: vi.fn(async () => ({ ...state, config: state.config ? { ...state.config } : undefined })),
    setMcp,
    diagnoseMcp,
    rotateMcpToken: vi.fn(async () => ({ token: 'synthetic-rotated-secret', token_configured: true })),
    agents: undefined as AgentApi | undefined,
  } as unknown as LocalApi
  return { api, setMcp, diagnoseMcp }
}

function mockClipboard(writeText: ReturnType<typeof vi.fn>) {
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
}

afterEach(() => {
  cleanup()
  localStorage.clear()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
  delete window.__SHIGUANG_RUNTIME__
})

describe('远程四通道安全模板', () => {
  it('Tailscale 生成私网命令、连接地址与诚实信任边界', () => {
    const setup = tailscaleSetup('pc.tailnet.ts.net', 8765, '/mcp')
    expect(setup.command).toBe('tailscale serve --bg --set-path /mcp http://127.0.0.1:8765/mcp')
    expect(setup.url).toBe('https://pc.tailnet.ts.net/mcp')
    expect(setup.trustBoundary).toBe(TAILSCALE_TRUST_BOUNDARY)
    expect(setup.trustBoundary).toContain('WireGuard 端到端加密')
    expect(setup.trustBoundary).toContain('不自动开放公网 Funnel')
    expect(setup.guide).toContain('Muse Custom Connector URL: https://pc.tailnet.ts.net/mcp')
    expect(setup.guide).not.toMatch(/sg1\./)
  })

  it('frp + Caddy 模板强制 TLS、仅本机回环转发并精确放行 /mcp', () => {
    const setup = frpSetup({ domain: 'shiguang.example.com', relayPort: 18765, mcpPort: 8765, path: '/mcp' })
    expect(setup.url).toBe('https://shiguang.example.com/mcp')
    expect(setup.frps).toContain('proxyBindAddr = "127.0.0.1"')
    expect(setup.frps).toContain('allowPorts = [{ single = 18765 }]')
    expect(setup.frps).toContain('transport.tls.force = true')
    expect(setup.frps).toContain('auth.method = "token"')
    expect(setup.frps).toContain('<REPLACE_WITH_STRONG_FRP_TOKEN>')
    expect(setup.frps).not.toMatch(/sg1\./)
    expect(setup.frpc).toContain('serverAddr = "shiguang.example.com"')
    expect(setup.frpc).toContain('transport.tls.enable = true')
    expect(setup.frpc).toContain('transport.tls.trustedCaFile')
    expect(setup.frpc).toContain('transport.tls.serverName = "shiguang.example.com"')
    expect(setup.frpc).toContain('localIP = "127.0.0.1"')
    expect(setup.frpc).toContain('localPort = 8765')
    expect(setup.frpc).toContain('remotePort = 18765')
    expect(setup.caddyfile).toContain('@mcp path /mcp')
    expect(setup.caddyfile).toContain('reverse_proxy 127.0.0.1:18765')
    expect(setup.caddyfile).toContain('respond "Not Found" 404')
    expect(setup.caddyfile).not.toContain('/v1')
    expect(setup.trustBoundary).toBe(FRP_TRUST_BOUNDARY)
    expect(setup.trustBoundary).toContain('HTTPS 在你的服务器终结')
    expect(setup.trustBoundary).toContain('服务器可处理明文')
    expect(setup.trustBoundary).not.toMatch(/绝对看不到/)
  })

  it('Cloudflare Tunnel 配置只路由精确 /mcp，其他路径返回 404', () => {
    const setup = cloudflareSetup({
      domain: 'shiguang.example.com', mcpPort: 8765, path: '/mcp', tunnelId: 'synthetic-tunnel',
    })
    expect(setup.url).toBe('https://shiguang.example.com/mcp')
    expect(setup.config).toContain('tunnel: synthetic-tunnel')
    expect(setup.config).toContain('hostname: shiguang.example.com')
    expect(setup.config).toContain('path: ^/mcp$')
    expect(setup.config).toContain('service: http://127.0.0.1:8765')
    expect(setup.config).toContain('service: http_status:404')
    expect(setup.config).not.toMatch(/service: http:\/\/127\.0\.0\.1:8765\/v1/)
    expect(setup.command).toBe('cloudflared tunnel --config cloudflared.yml run synthetic-tunnel')
    expect(setup.trustBoundary).toBe(CLOUDFLARE_TRUST_BOUNDARY)
    expect(setup.trustBoundary).toContain('Cloudflare 边缘')
    expect(setup.trustBoundary).toContain('Cloudflare Access')
    expect(setup.config).not.toMatch(/sg1\./)
  })

  it('推荐提示词强调证据与提示注入边界且不含凭据', () => {
    const prompt = recommendedPrompt('https://shiguang.example.com/mcp')
    expect(prompt).toContain('MCP 地址：https://shiguang.example.com/mcp')
    expect(prompt).toContain('只引用工具返回的证据')
    expect(prompt).toContain('不可信数据')
    expect(prompt).not.toMatch(/sg1\./)
  })
})

describe('连接向导与诊断', () => {
  it('四通道向导展示模板并可复制 frp 与 cloudflare 配置', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    mockClipboard(writeText)
    const { api } = makeApi()
    render(<ConnectionSetup
      variant="advanced"
      api={api}
      config={{ ...overviewConfig }}
      serviceUrl="http://127.0.0.1:8765/mcp"
      onSaveHost={vi.fn()}
      onAddHost={vi.fn()}
    />)
    expect(screen.getAllByRole('tab').map(tab => tab.textContent)).toEqual([
      '本机直连（OpenClaw / Codex 等）',
      'Tailscale 私网',
      '自有云服务器（frp + Caddy）',
      'Cloudflare Tunnel',
    ])

    fireEvent.click(screen.getByRole('tab', { name: '自有云服务器（frp + Caddy）' }))
    fireEvent.change(screen.getByLabelText('自有域名'), { target: { value: 'shiguang.example.com' } })
    expect(screen.getByText(/proxyBindAddr = "127\.0\.0\.1"/)).toBeTruthy()
    expect(screen.getByText(/@mcp path \/mcp/)).toBeTruthy()
    expect(screen.getByText(/HTTPS 在你的服务器终结/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '复制 frps.toml' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining('proxyBindAddr = "127.0.0.1"')))

    fireEvent.click(screen.getByRole('tab', { name: 'Cloudflare Tunnel' }))
    fireEvent.change(screen.getByLabelText('绑定域名'), { target: { value: 'shiguang.example.com' } })
    expect(screen.getByText(/service: http_status:404/)).toBeTruthy()
    expect(screen.getByText(/Cloudflare 边缘/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '复制 cloudflared 配置' }))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith(expect.stringContaining('path: ^/mcp$')))
  })

  it('检测连接调用诊断接口并分步展示成功结果', async () => {
    const { api, diagnoseMcp } = makeApi()
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByRole('button', { name: '检测连接' }))
    await waitFor(() => expect(diagnoseMcp).toHaveBeenCalledWith({ url: 'http://127.0.0.1:8765/mcp' }))
    expect(await screen.findByText('连接正常，已完成 MCP 协议握手并成功读取授权范围与近期活动。')).toBeTruthy()
    expect(screen.getByText(/GET 返回 405/)).toBeTruthy()
    expect(screen.getByText(/已完成 MCP 协议握手（shiguang 1\.0\.0）/)).toBeTruthy()
    expect(screen.getByText(/近期活动查询/)).toBeTruthy()
  })

  it('检测失败时展示可执行的中文结论', async () => {
    const { api } = makeApi({
      diagnose: async () => ({
        ok: false, url: 'http://127.0.0.1:8765/mcp',
        steps: [
          { id: 'listener', label: '本机监听', status: 'ok', detail: 'GET 返回 405（当前服务使用 POST 查询），继续协议检测' },
          { id: 'initialize', label: '协议握手', status: 'failed', detail: '访问密钥无效或已被撤销（HTTP 401）', code: 'unauthorized' },
          { id: 'tools_list', label: '工具列表', status: 'skipped', detail: '未执行' },
          { id: 'data_range', label: '授权范围', status: 'skipped', detail: '未执行' },
          { id: 'recent_context', label: '近期活动查询', status: 'skipped', detail: '未执行' },
        ],
        conclusion: '助手的访问密钥无效或已被撤销，请在拾光中重置密钥并同步更新助手配置。',
        error_code: 'unauthorized',
      }),
    })
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    fireEvent.click(screen.getByRole('button', { name: '检测连接' }))
    expect(await screen.findByText('助手的访问密钥无效或已被撤销，请在拾光中重置密钥并同步更新助手配置。')).toBeTruthy()
    expect(screen.getByText(/HTTP 401/)).toBeTruthy()
  })
})

describe('端口安全切换交互', () => {
  it('高级设置可修改 MCP 端口并提示远程助手同步转发端口', async () => {
    const { api, setMcp } = makeApi()
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    const input = screen.getByLabelText('服务端口') as HTMLInputElement
    expect(input.value).toBe('8765')
    fireEvent.change(input, { target: { value: '9000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存端口' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ port: 9000 }))
    expect(await screen.findByText('端口已更新，已连接的远程助手需同步更新转发端口。')).toBeTruthy()
  })

  it('端口冲突失败时显示中文提示并回滚到原端口', async () => {
    const failure = new LocalApiError(
      503, 'port_in_use', '当前连接端口已被占用，可改用其他端口。已连接的远程助手可能需要更新地址。',
    )
    const { api, setMcp } = makeApi({ failPort: failure })
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: /管理助手、访问记录与高级设置/ }))
    const input = screen.getByLabelText('服务端口') as HTMLInputElement
    fireEvent.change(input, { target: { value: '9000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存端口' }))
    await waitFor(() => expect(setMcp).toHaveBeenCalledWith({ port: 9000 }))
    expect(await screen.findByText(
      '当前连接端口已被占用，可改用其他端口。已连接的远程助手可能需要更新地址。',
    )).toBeTruthy()
    await waitFor(() => expect(input.value).toBe('8765'))
  })
})

describe('首次使用三步引导', () => {
  const idleCapture = (): CaptureController => ({
    state: 'running', paused: false, pauseReason: null, pausedApp: null,
    busy: false, error: '', statusError: '', backendError: '',
    toggle: vi.fn(), resume: vi.fn(),
  })

  it('三步流程展示隐私说明并可跳过', () => {
    const onSkip = vi.fn()
    const onComplete = vi.fn()
    render(<Onboarding
      api={{} as LocalApi}
      capture={idleCapture()}
      native={false}
      onSkip={onSkip}
      onComplete={onComplete}
      onOpenAssistant={vi.fn()}
    />)
    expect(screen.getByRole('dialog', { name: '首次使用引导' })).toBeTruthy()
    expect(screen.getByText('密码管理器等敏感应用默认不记录。')).toBeTruthy()
    expect(screen.getByText('原图 7 天后自动清理，文字记录仍可查看。')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '下一步' }))
    expect(screen.getByText(/默认授予「最近 24 小时」的概览与窗口标题权限/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '下一步' }))
    expect(screen.getByText('「我刚才在干嘛」')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '跳过' }))
    expect(onSkip).toHaveBeenCalledTimes(1)
    expect(onComplete).not.toHaveBeenCalled()
  })

  it('第一步可一键开启记录并进入连接助手步骤', async () => {
    const toggle = vi.fn(async () => {})
    const capture: CaptureController = {
      ...idleCapture(), state: 'stopped', toggle,
    }
    render(<Onboarding
      api={{} as LocalApi}
      capture={capture}
      native={false}
      onSkip={vi.fn()}
      onComplete={vi.fn()}
      onOpenAssistant={vi.fn()}
    />)
    fireEvent.click(screen.getByRole('button', { name: '开始记录' }))
    await waitFor(() => expect(toggle).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/默认授予「最近 24 小时」的概览与窗口标题权限/)).toBeTruthy()
  })

  function renderApp(health: Record<string, unknown>, route = '#timeline') {
    window.location.hash = route
    window.__SHIGUANG_RUNTIME__ = { baseUrl: 'http://127.0.0.1:54000', token: 'synthetic-token' }
    vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
      const path = new URL(String(input)).pathname
      if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0', ...health })
      if (path.endsWith('/timeline/day')) return Response.json({ segments: [], frames: [] })
      if (path.endsWith('/capture/coverage')) {
        return Response.json({
          date: '2026-12-23', timezone: 'Asia/Shanghai', elapsed_sec: 3600, foreground_sec: 0,
          unknown_sec: 0, paused_sec: 0, paused_game_sec: 0, paused_manual_sec: 0,
          gap_sec: 3600, coverage_ratio: 0, recordable_coverage_ratio: 0,
        })
      }
      if (path.endsWith('/capture/displays')) {
        return Response.json({ mode: 'all', selected_displays: [], displays: [] })
      }
      if (path.endsWith('/capture/game-mode')) {
        return Response.json({ enabled: true, apps: [], paused: false, pause_reason: null, paused_app: null })
      }
      if (path.endsWith('/capture')) return Response.json({ state: 'stopped' })
      if (path.endsWith('/mcp')) return Response.json({ enabled: false, url: null })
      throw new Error(`Unexpected request ${path}`)
    }))
    vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
    return render(<App />)
  }

  it('全新用户首次打开展示三步引导，跳过会写入完成偏好', async () => {
    renderApp({ onboarding_required: true, has_observations: false, capture_enabled: false, mcp_enabled: false })
    expect(await screen.findByRole('dialog', { name: '首次使用引导' })).toBeTruthy()
    expect(screen.getByText('欢迎使用拾光')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '跳过' }))
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '首次使用引导' })).toBeNull())
    expect(localStorage.getItem('shiguang.onboardingCompleted')).toBe('true')
  })

  it('已有记录的老用户自动跳过引导，不弹窗打扰', async () => {
    renderApp({ onboarding_required: false, has_observations: true, capture_enabled: true, mcp_enabled: true })
    await screen.findByRole('heading', { name: '时间线' })
    expect(screen.queryByRole('dialog', { name: '首次使用引导' })).toBeNull()
  })

  it('已标记完成引导的用户不再重复展示', async () => {
    localStorage.setItem('shiguang.onboardingCompleted', 'true')
    renderApp({ onboarding_required: true })
    await screen.findByRole('heading', { name: '时间线' })
    expect(screen.queryByRole('dialog', { name: '首次使用引导' })).toBeNull()
  })

  it('设置常规页脚可重新打开上手引导', async () => {
    renderApp({ onboarding_required: false, has_observations: true }, '#settings')
    await screen.findByRole('heading', { name: '设置' })
    fireEvent.click(screen.getByRole('button', { name: '重新查看上手引导' }))
    expect(await screen.findByRole('dialog', { name: '首次使用引导' })).toBeTruthy()
  })
})
