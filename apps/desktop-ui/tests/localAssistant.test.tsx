// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { invoke, isTauri } from '@tauri-apps/api/core'
import type { Agent, AgentApi, LocalApi, McpConfig, McpState } from '../src/api/contracts'
import { AssistantSettings } from '../src/settings/AssistantSettings'

vi.mock('@tauri-apps/api/core', () => ({ invoke: vi.fn(), isTauri: vi.fn(() => false) }))

const overviewConfig: McpConfig = {
  host: '127.0.0.1', port: 8765, path: '/mcp', window_hours: 24,
  allow_titles: false, allow_uia: false, allow_ocr: false, allow_ocr_lines: false,
  allow_visual: false, redact_sensitive: true, excluded_apps: [], allowed_hosts: [],
  use_default_exclusions: true,
}

const createdAgentId = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
const cursorAgentId = '00112233445566778899aabbccddeeff'

const cursorAgent: Agent = {
  ...overviewConfig, agent_id: cursorAgentId, display_name: 'Cursor', client_type: 'cursor',
  allowed_apps: [], status: 'active', revision: 1, preset: 'titles', last_used_ms: null,
  max_excerpt_lines: 3, max_excerpt_chars: 600,
}

const detections = [
  { clientType: 'codex', displayName: 'Codex', status: 'detected', pathHint: '~/.codex/config.toml' },
  { clientType: 'claude_code', displayName: 'Claude Code', status: 'not_installed', pathHint: '~/.claude.json' },
  { clientType: 'cursor', displayName: 'Cursor', status: 'configured', agentId: cursorAgentId, pathHint: '~/.cursor/mcp.json' },
  {
    clientType: 'openclaw', displayName: 'OpenClaw', status: 'conflict',
    pathHint: '$OPENCLAW_CONFIG_PATH', detail: '存在同名但并非拾光的 shiguang 配置节点',
  },
]

function makeApi() {
  const state: McpState = {
    enabled: true, url: 'http://127.0.0.1:8765/mcp', agent_mode: true,
    token_configured: true, token_state: 'configured', config: overviewConfig,
  }
  const agents: AgentApi = {
    list: vi.fn(async () => ({ agents: [cursorAgent] })),
    create: vi.fn(async () => ({ ...cursorAgent, agent_id: createdAgentId, display_name: 'Codex', token: 'one-time' })),
    update: vi.fn(async () => cursorAgent),
    rotate: vi.fn(async () => ({ ...cursorAgent, token: 'rotated' })),
    revoke: vi.fn(async () => ({ ...cursorAgent, status: 'revoked' as const })),
  }
  const api = {
    health: vi.fn(), capture: vi.fn(), startCapture: vi.fn(), stopCapture: vi.fn(),
    captureDisplays: vi.fn(), setCaptureDisplays: vi.fn(), coverage: vi.fn(),
    gameMode: vi.fn(), setGameMode: vi.fn(), pauseCapture: vi.fn(), resumeCapture: vi.fn(),
    timeline: vi.fn(), frames: vi.fn(), frameDetail: vi.fn(), thumbnail: vi.fn(),
    frameImage: vi.fn(), search: vi.fn(), agents,
    mcp: vi.fn(async () => ({ ...state })),
    setMcp: vi.fn(async () => ({ ...state })),
    rotateMcpToken: vi.fn(),
  } as unknown as LocalApi
  return { api, agents }
}

async function openLocalAssistants() {
  render(<AssistantSettings api={makeApi().api} />)
  await screen.findByText('接入已开启')
  fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
}

afterEach(() => {
  cleanup()
  vi.mocked(invoke).mockReset()
  vi.mocked(isTauri).mockReturnValue(false)
  vi.restoreAllMocks()
})

describe('本机助手自动检测与一键接入', () => {
  it('列出四种客户端状态，并在冲突或未安装时提供手工配置', async () => {
    vi.mocked(isTauri).mockReturnValue(true)
    vi.mocked(invoke).mockImplementation(async command => {
      if (command === 'detect_local_assistants') return detections.map(item => ({ ...item }))
      throw new Error(`Unexpected command ${command}`)
    })
    await openLocalAssistants()

    const codexCard = (await screen.findByText('Codex', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    expect(within(codexCard).getByText(/已发现，可一键接入/)).toBeTruthy()
    expect(within(codexCard).getByText('~/.codex/config.toml')).toBeTruthy()
    expect(within(codexCard).getByRole('button', { name: '一键接入' })).toBeTruthy()

    const claudeCard = (screen.getByText('Claude Code', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    expect(within(claudeCard).getByText(/尚未安装/)).toBeTruthy()
    expect(within(claudeCard).getByText('手工配置')).toBeTruthy()
    expect(claudeCard.textContent).toContain('mcpServers')

    const cursorCard = (screen.getByText('Cursor', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    expect(within(cursorCard).getByText(/已接入/)).toBeTruthy()
    expect(within(cursorCard).getByRole('button', { name: '还原配置' })).toBeTruthy()

    const openclawCard = (screen.getByText('OpenClaw', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    expect(within(openclawCard).getByText(/配置冲突/)).toBeTruthy()
    expect(within(openclawCard).getByText('存在同名但并非拾光的 shiguang 配置节点')).toBeTruthy()
    expect(within(openclawCard).getByText('$OPENCLAW_CONFIG_PATH')).toBeTruthy()
    expect(openclawCard.textContent).toContain('"servers"')
  })

  it('一键接入先创建独立授权再写入助手配置并提示直接提问', async () => {
    vi.mocked(isTauri).mockReturnValue(true)
    const { api, agents } = makeApi()
    vi.mocked(invoke).mockImplementation(async (command, args) => {
      if (command === 'detect_local_assistants') return detections.map(item => ({ ...item }))
      if (command === 'install_local_assistant') {
        const input = args as { clientType: string; agentId: string }
        expect(input).toEqual({ clientType: 'codex', agentId: createdAgentId })
        return {
          clientType: 'codex', agentId: createdAgentId, targetPathHint: '~/.codex/config.toml',
          requiresRestart: true,
          receipt: {
            clientType: 'codex', agentId: createdAgentId, targetPathHint: '~/.codex/config.toml',
            originalExisted: true, originalSha256: 'aaa', writtenSha256: 'bbb',
          },
          bridgeVerified: true, bridgeMessage: '桥接与拾光 MCP 协议校验通过',
        }
      }
      throw new Error(`Unexpected command ${command}`)
    })
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
    const codexCard = (await screen.findByText('Codex', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    fireEvent.click(within(codexCard).getByRole('button', { name: '一键接入' }))

    await waitFor(() => expect(agents.create).toHaveBeenCalledWith({
      display_name: 'Codex', client_type: 'codex', preset: 'titles', window_hours: 24,
    }))
    await waitFor(() => expect(invoke).toHaveBeenCalledWith('install_local_assistant', {
      clientType: 'codex', agentId: createdAgentId,
    }))
    expect(await screen.findByText(/已接入，打开助手直接问「我刚才在干嘛」即可/)).toBeTruthy()
    expect(within(codexCard).getByRole('button', { name: '还原配置' })).toBeTruthy()
    expect(agents.revoke).not.toHaveBeenCalled()
  })

  it('接入失败时回收刚创建的独立授权并显示错误', async () => {
    vi.mocked(isTauri).mockReturnValue(true)
    const { api, agents } = makeApi()
    vi.mocked(invoke).mockImplementation(async command => {
      if (command === 'detect_local_assistants') return detections.map(item => ({ ...item }))
      if (command === 'install_local_assistant') throw '已有同名非拾光 shiguang 配置节点'
      throw new Error(`Unexpected command ${command}`)
    })
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
    const codexCard = (await screen.findByText('Codex', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    fireEvent.click(within(codexCard).getByRole('button', { name: '一键接入' }))

    expect(await screen.findByText('已有同名非拾光 shiguang 配置节点')).toBeTruthy()
    await waitFor(() => expect(agents.revoke).toHaveBeenCalledWith(createdAgentId))
    expect(within(codexCard).getByRole('button', { name: '一键接入' })).toBeTruthy()
  })

  it('还原配置后同时吊销该助手独立授权并刷新状态', async () => {
    vi.mocked(isTauri).mockReturnValue(true)
    const { api, agents } = makeApi()
    vi.mocked(invoke).mockImplementation(async (command, args) => {
      if (command === 'detect_local_assistants') return detections.map(item => ({ ...item }))
      if (command === 'restore_local_assistant') {
        expect(args).toEqual({ clientType: 'cursor' })
        return {
          clientType: 'cursor', agentId: cursorAgentId, restoredExact: true,
          removedNode: false, message: '已精确恢复写入前的原始配置',
        }
      }
      throw new Error(`Unexpected command ${command}`)
    })
    render(<AssistantSettings api={api} />)
    await screen.findByText('接入已开启')
    fireEvent.click(screen.getByRole('button', { name: '查看安装指引' }))
    const cursorCard = (await screen.findByText('Cursor', { selector: '.local-assistant-card strong' })).closest('.local-assistant-card') as HTMLElement
    fireEvent.click(within(cursorCard).getByRole('button', { name: '还原配置' }))

    await waitFor(() => expect(agents.revoke).toHaveBeenCalledWith(cursorAgentId))
    expect(await screen.findByText('已精确恢复写入前的原始配置')).toBeTruthy()
    expect(within(cursorCard).getByRole('button', { name: '一键接入' })).toBeTruthy()
    expect(cursorCard.textContent).toContain('已发现，可一键接入')
  })

  it('浏览器预览态优雅降级为手工配置且不调用桌面检测', async () => {
    vi.mocked(isTauri).mockReturnValue(false)
    await openLocalAssistants()

    expect(await screen.findByText('浏览器预览模式')).toBeTruthy()
    expect(screen.getByText(/自动检测与一键接入仅在拾光桌面端可用/)).toBeTruthy()
    expect(screen.getByText('Codex 手工配置')).toBeTruthy()
    expect(screen.getByText('OpenClaw 手工配置')).toBeTruthy()
    expect(screen.getAllByText(/shiguang-mcp-bridge\.exe/).length).toBeGreaterThan(0)
    expect(document.body.textContent).not.toContain('sg1.')
    expect(invoke).not.toHaveBeenCalled()
  })
})
