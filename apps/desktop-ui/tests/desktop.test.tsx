// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { App } from '../src/App'
import type { EngineStateEvent, Frame } from '../src/api/contracts'

const tray = vi.hoisted(() => ({
  changed: (_event: { payload: { status: string } }) => {},
  engine: (_event: { payload: EngineStateEvent }) => {},
}))
vi.mock('@tauri-apps/api/event', () => ({
  listen: async (name: string, callback: ((event: { payload: unknown }) => void)) => {
    if (name === 'capture-exclusion-changed') tray.changed = callback as typeof tray.changed
    if (name === 'engine-state-changed') tray.engine = callback as typeof tray.engine
    return () => {}
  },
}))

vi.mock('@tauri-apps/api/core', () => ({ invoke: vi.fn(), isTauri: vi.fn(() => false) }))

const now = new Date()
now.setHours(12, 0, 0, 0)
const start = now.getTime()
const frame: Frame = {
  id: 1, start_ms: start, end_ms: start + 1000, width: 20, height: 15,
  app_name: 'Synthetic editor', window_title: 'Synthetic title', ocr_status: 'done',
}
const second = { ...frame, id: 2, start_ms: start + 1000, end_ms: start + 2000 }
const third = { ...frame, id: 3, start_ms: start + 1500, end_ms: start + 1900 }
const page = (items: unknown[]) => ({ items, next_cursor: null })
const captureDisplays = () => ({
  mode: 'all',
  selected_displays: [],
  displays: [
    {
      id: '\\\\.\\DISPLAY1', label: '屏幕 1', name: '', width: 1600, height: 900,
      left: -1600, top: 0, primary: false, position: '左侧', selected: true, connected: true,
    },
    {
      id: '\\\\.\\DISPLAY2', label: '屏幕 2', name: 'F27G30Q Pro', width: 2560, height: 1440,
      left: 0, top: 0, primary: true, position: '主屏', selected: true, connected: true,
    },
  ],
})

const emptyPrivacyPolicy = () => ({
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
})

const emptyStorageStats = () => ({
  originals_bytes: 0,
  database_bytes: 1024,
  total_bytes: 1024,
  max_bytes: 10240 * 1024 * 1024,
  image_retention_days: 7,
  max_media_mb: 10240,
  available_originals: 0,
  expired_originals: 0,
  encryption_available: true,
})

afterEach(() => {
  cleanup()
  vi.mocked(invoke).mockReset()
  vi.mocked(isTauri).mockReturnValue(false)
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  delete window.__SHIGUANG_RUNTIME__
})

const exclusionTitle = '截屏时隐藏拾光'

it('changes the data directory, reconnects with the new handshake and refreshes the timeline', async () => {
  window.location.hash = '#settings'
  vi.mocked(isTauri).mockReturnValue(true)
  let currentPort = 54000
  const invoked: string[] = []
  vi.mocked(invoke).mockImplementation(async (command, args) => {
    invoked.push(command)
    if (command === 'runtime_handshake') {
      return {
        baseUrl: `http://127.0.0.1:${currentPort}`,
        token: 'initial-token',
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\Users\\synthetic\\AppData\\Local\\Shiguang\\data',
        dataDirFromEnv: false,
      }
    }
    if (command === 'set_data_dir') {
      const input = args as { newDir: string; migrate: boolean; removeOld: boolean }
      expect(input).toEqual({ newDir: 'E:\\ShiguangData', migrate: true, removeOld: true })
      currentPort = 55000
      return {
        baseUrl: `http://127.0.0.1:${currentPort}`,
        token: 'new-token',
        captureExclusion: { status: 'enabled' },
        dataDir: 'E:\\ShiguangData',
        dataDirFromEnv: false,
        migratedFiles: 42,
      }
    }
    throw new Error(`Unexpected command ${command}`)
  })
  const fetcher = vi.fn<typeof fetch>(async (input, options) => {
    const requestUrl = new URL(String(input))
    expect(requestUrl.port).toBe(String(currentPort))
    const expectedToken = currentPort === 54000 ? 'Bearer initial-token' : 'Bearer new-token'
    expect(new Headers(options?.headers).get('Authorization')).toBe(expectedToken)
    const path = requestUrl.pathname
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/timeline/day')) return Response.json({
      segments: [{ ...frame, id: '1', state: 'foreground' }],
      frames: [frame],
    })
    if (path.endsWith('/capture')) return Response.json({ state: 'stopped' })
    if (path.endsWith('/capture/displays')) return Response.json(captureDisplays())
    if (path.endsWith('/thumbnail') || path.endsWith('/image')) {
      return new Response('synthetic', { headers: { 'Content-Type': 'image/jpeg' } })
    }
    if (path.endsWith('/mcp')) return Response.json({ enabled: false })
    if (path.endsWith('/storage/policy') || path.endsWith('/storage/stats')) {
      return Response.json(emptyStorageStats())
    }
    if (path.includes('/frames/')) return Response.json({
      ...frame, ui_text: 'synthetic', ocr_text: 'synthetic', trigger_kind: 'timer',
      ocr_decision: 'run', error: '',
    })
    throw new Error(`Unexpected request ${path}`)
  })
  vi.stubGlobal('fetch', fetcher)
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  render(<App />)
  await screen.findByRole('heading', { name: '设置' })
  expect(screen.queryByText('本地引擎已连接')).toBeNull()
  fireEvent.click(screen.getByRole('tab', { name: '隐私与存储' }))
  await screen.findByText('C:\\Users\\synthetic\\AppData\\Local\\Shiguang\\data')
  fireEvent.click(screen.getByRole('button', { name: '更改' }))
  expect(screen.getByRole('dialog', { name: '更改保存位置' })).toBeTruthy()
  fireEvent.change(screen.getByLabelText('新位置'), { target: { value: 'E:\\ShiguangData' } })
  fireEvent.click(screen.getByRole('button', { name: '确认移动' }))
  await screen.findByText('已移动 42 个文件并切换至 E:\\ShiguangData')
  expect(screen.getByText('E:\\ShiguangData')).toBeTruthy()
  expect(invoked.filter(command => command === 'set_data_dir')).toHaveLength(1)
  expect(fetcher.mock.calls.some(([url]) => String(url).includes(':55000/'))).toBe(true)
})

const emptyCoverage = {
  date: '2026-12-22', timezone: 'Asia/Shanghai',
  elapsed_sec: 36_000, foreground_sec: 0, unknown_sec: 0,
  paused_sec: 0, paused_game_sec: 0, paused_manual_sec: 0,
  gap_sec: 36_000, coverage_ratio: 0, recordable_coverage_ratio: 0,
}

function timelineFetch(activePort: () => number, expectedToken: () => string) {
  return vi.fn<typeof fetch>(async (input, options) => {
    const requestUrl = new URL(String(input))
    expect(requestUrl.port).toBe(String(activePort()))
    expect(new Headers(options?.headers).get('Authorization')).toBe(`Bearer ${expectedToken()}`)
    const path = requestUrl.pathname
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/capture/coverage')) return Response.json(emptyCoverage)
    if (path.endsWith('/capture/displays')) return Response.json(captureDisplays())
    if (path.endsWith('/capture/game-mode')) return Response.json({
      enabled: true, apps: [], paused: false, pause_reason: null, paused_app: null,
    })
    if (path.endsWith('/timeline/day')) return Response.json({
      segments: [{ ...frame, id: '1', state: 'foreground' }],
      frames: [frame],
    })
    if (path.endsWith('/capture')) return Response.json({ state: 'running' })
    if (path.endsWith('/mcp')) return Response.json({ enabled: false })
    if (path.endsWith('/thumbnail') || path.endsWith('/image')) {
      return new Response('synthetic', { headers: { 'Content-Type': 'image/jpeg' } })
    }
    if (path.includes('/frames/')) return Response.json({
      ...frame, ui_text: 'synthetic', ocr_text: 'synthetic', trigger_kind: 'timer',
      ocr_decision: 'run', error: '',
    })
    if (path.endsWith('/search')) return Response.json(page([]))
    throw new Error(`Unexpected request ${path}`)
  })
}

it('reconnects automatically on a new ready generation and preserves route, date and search state', async () => {
  window.location.hash = '#timeline'
  vi.mocked(isTauri).mockReturnValue(true)
  let generation = 1
  let currentPort = 54000
  let currentToken = 'token-one'
  vi.mocked(invoke).mockImplementation(async command => {
    if (command === 'runtime_handshake') {
      return {
        baseUrl: `http://127.0.0.1:${currentPort}`,
        token: currentToken,
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\SyntheticData',
        dataDirFromEnv: false,
        generation,
        engineState: 'ready',
        autoStart: false,
      }
    }
    throw new Error(`Unexpected command ${command}`)
  })
  const fetcher = timelineFetch(() => currentPort, () => currentToken)
  vi.stubGlobal('fetch', fetcher)
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  render(<App />)
  await screen.findByRole('img', { name: /截图/ })

  fireEvent.change(screen.getByLabelText('时间线日期'), { target: { value: '2026-01-02' } })
  await waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).includes('date=2026-01-02'))).toBe(true))
  window.location.hash = '#search'
  await screen.findByRole('heading', { name: '搜索' })
  fireEvent.change(screen.getByLabelText('关键词'), { target: { value: '保留关键词' } })
  fireEvent.change(screen.getByLabelText('应用名'), { target: { value: 'SyntheticApp' } })

  act(() => tray.engine({ payload: { generation: 1, state: 'backoff', error: 'synthetic' } }))
  expect(await screen.findByText('本地服务正在自动恢复…')).toBeTruthy()
  expect(window.location.hash).toBe('#search')

  generation = 2
  currentPort = 55000
  currentToken = 'token-two'
  act(() => tray.engine({ payload: { generation: 2, state: 'ready', error: null } }))
  await waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).includes(':55000/'))).toBe(true))
  expect(window.location.hash).toBe('#search')
  expect((screen.getByLabelText('关键词') as HTMLInputElement).value).toBe('保留关键词')
  expect((screen.getByLabelText('应用名') as HTMLInputElement).value).toBe('SyntheticApp')
  expect(screen.queryByText('本地服务正在自动恢复…')).toBeNull()

  window.location.hash = '#timeline'
  await waitFor(() => expect(
    (screen.getByLabelText('时间线日期') as HTMLInputElement).value,
  ).toBe('2026-01-02'))
})

it('shows degraded recovery and invokes retry_engine from the retry button', async () => {
  window.location.hash = '#timeline'
  vi.mocked(isTauri).mockReturnValue(true)
  let currentPort = 54000
  let currentToken = 'token-one'
  let generation = 1
  vi.mocked(invoke).mockImplementation(async command => {
    if (command === 'runtime_handshake') {
      return {
        baseUrl: `http://127.0.0.1:${currentPort}`,
        token: currentToken,
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\SyntheticData',
        dataDirFromEnv: false,
        generation,
        engineState: 'ready',
        autoStart: false,
      }
    }
    if (command === 'retry_engine') {
      generation = 2
      currentPort = 55000
      currentToken = 'token-two'
      return {
        baseUrl: `http://127.0.0.1:${currentPort}`,
        token: currentToken,
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\SyntheticData',
        dataDirFromEnv: false,
        generation,
        engineState: 'ready',
        autoStart: false,
      }
    }
    throw new Error(`Unexpected command ${command}`)
  })
  const fetcher = timelineFetch(() => currentPort, () => currentToken)
  vi.stubGlobal('fetch', fetcher)
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  render(<App />)
  await screen.findByRole('img', { name: /截图/ })

  act(() => tray.engine({ payload: { generation: 1, state: 'degraded', error: '本地服务暂时不可用' } }))
  const retry = await screen.findByRole('button', { name: '重试' })
  fireEvent.click(retry)
  await waitFor(() => expect(invoke).toHaveBeenCalledWith('retry_engine'))
  await waitFor(() => expect(fetcher.mock.calls.some(([url]) => String(url).includes(':55000/'))).toBe(true))
  await waitFor(() => expect(screen.queryByRole('button', { name: '重试' })).toBeNull())
})

it('shows data directory migration errors and keeps the existing connection', async () => {
  window.location.hash = '#settings'
  vi.mocked(isTauri).mockReturnValue(true)
  vi.mocked(invoke).mockImplementation(async command => {
    if (command === 'runtime_handshake') {
      return {
        baseUrl: 'http://127.0.0.1:54000',
        token: 'initial-token',
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\SyntheticData',
        dataDirFromEnv: false,
      }
    }
    if (command === 'set_data_dir') throw '目标目录已存在 context.sqlite3，请选择空目录或新路径'
    throw new Error(`Unexpected command ${command}`)
  })
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/timeline/day')) return Response.json({ segments: [], frames: [] })
    if (path.endsWith('/capture')) return Response.json({ state: 'stopped' })
    if (path.endsWith('/capture/displays')) return Response.json(captureDisplays())
    if (path.endsWith('/privacy/policy')) return Response.json(emptyPrivacyPolicy())
    if (path.endsWith('/storage/policy') || path.endsWith('/storage/stats')) {
      return Response.json(emptyStorageStats())
    }
    if (path.endsWith('/mcp')) return Response.json({ enabled: false })
    throw new Error(`Unexpected request ${path}`)
  }))
  render(<App />)
  await screen.findByRole('heading', { name: '设置' })
  fireEvent.click(screen.getByRole('tab', { name: '隐私与存储' }))
  await screen.findByText('C:\\SyntheticData')
  fireEvent.click(screen.getByRole('button', { name: '更改' }))
  fireEvent.change(screen.getByLabelText('新位置'), { target: { value: 'E:\\ShiguangData' } })
  fireEvent.click(screen.getByRole('button', { name: '确认移动' }))
  expect((await screen.findByRole('alert')).textContent).toContain('目标目录已存在 context.sqlite3')
  expect(screen.getAllByText('C:\\SyntheticData').length).toBeGreaterThan(0)
})

it('turns native capture exclusion off and on and shows an affinity failure', async () => {
  window.location.hash = '#settings'
  vi.mocked(isTauri).mockReturnValue(true)
  let exclusionCalls = 0
  vi.mocked(invoke).mockImplementation(async command => {
    if (command === 'runtime_handshake') {
      return {
        baseUrl: 'http://127.0.0.1:54000',
        token: 'synthetic-token',
        captureExclusion: { status: 'enabled' },
        startupError: null,
        dataDir: 'C:\\SyntheticData',
        dataDirFromEnv: false,
      }
    }
    if (command === 'set_capture_exclusion') {
      exclusionCalls += 1
      if (exclusionCalls === 1) return { status: 'disabled' }
      if (exclusionCalls === 2) return { status: 'enabled' }
      return { status: 'failed', code: 5 }
    }
    throw new Error(`Unexpected command ${command}`)
  })
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/timeline/day')) return Response.json({ segments: [], frames: [] })
    if (path.endsWith('/capture')) return Response.json({ state: 'stopped' })
    if (path.endsWith('/capture/displays')) return Response.json(captureDisplays())
    if (path.endsWith('/mcp')) return Response.json({ enabled: false })
    throw new Error(`Unexpected request ${path}`)
  }))
  render(<App />)
  const toggle = await screen.findByRole('switch', { name: exclusionTitle })
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
  act(() => tray.changed({ payload: { status: 'disabled' } }))
  expect(toggle.getAttribute('aria-checked')).toBe('false')
  act(() => tray.changed({ payload: { status: 'enabled' } }))
  expect(toggle.getAttribute('aria-checked')).toBe('true')
  fireEvent.click(toggle)
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))
  expect(invoke).toHaveBeenLastCalledWith('set_capture_exclusion', { enabled: false })
  fireEvent.click(toggle)
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
  expect(invoke).toHaveBeenLastCalledWith('set_capture_exclusion', { enabled: true })
  fireEvent.click(toggle)
  expect(await screen.findByText('保护未生效')).toBeTruthy()
  expect(screen.getByText('（错误代码 5）')).toBeTruthy()
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))
})

it('displays a disabled capture exclusion switch in the browser', async () => {
  setup('#settings')
  expect((await screen.findAllByText('仅桌面端支持')).length).toBeGreaterThanOrEqual(2)
  const toggle = await screen.findByRole('switch', { name: exclusionTitle }) as HTMLButtonElement
  expect(toggle.disabled).toBe(true)
  expect((screen.getByRole('switch', { name: '随电脑启动' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(toggle)
  expect(invoke).not.toHaveBeenCalled()
  expect(screen.getByRole('button', { name: '断开连接' })).toBeTruthy()
})

function setup(route: string, refreshAfterStop = false, intercept?: (path: string, init?: RequestInit) => Response | Promise<Response> | undefined, timelineDay = true) {
  window.location.hash = route
  window.__SHIGUANG_RUNTIME__ = { baseUrl: 'http://127.0.0.1:54000', token: 'synthetic-token' }
  let enabled = false
  let capture = 'stopped'
  let refreshed = false
  const fetcher = vi.fn<typeof fetch>(async (input, options) => {
    const path = new URL(String(input)).pathname
    const overridden = intercept?.(path, options)
    if (overridden) return overridden
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/capture/start')) capture = 'running'
    if (path.endsWith('/capture/stop')) {
      capture = 'stopped'
      refreshed = refreshAfterStop
    }
    if (path.endsWith('/capture/game-mode')) return Response.json({
      enabled: true, apps: [], paused: false, pause_reason: null, paused_app: null,
    })
    if (path.endsWith('/capture/pause') || path.endsWith('/capture/resume')) {
      return Response.json({ state: capture })
    }
    if (path.endsWith('/capture/coverage')) return Response.json(emptyCoverage)
    if (path.endsWith('/capture/displays')) return Response.json(captureDisplays())
    if (path.includes('/capture')) return Response.json({ state: capture })
    if (path.endsWith('/timeline/day')) {
      if (!timelineDay) return new Response('not found', { status: 404 })
      return Response.json({
        segments: refreshed
          ? [{ ...frame, id: '1', state: 'foreground' }, { ...second, id: '2', state: 'foreground' }]
          : [{ ...frame, id: '1', state: 'foreground' }, { ...second, id: '2', state: 'foreground', app_name: 'Synthetic browser' }],
        frames: refreshed ? [second, third] : [frame, second],
      })
    }
    if (path.endsWith('/timeline')) return Response.json(page(refreshed
      ? [{ ...frame, id: '1', state: 'foreground' }, { ...second, id: '2', state: 'foreground' }]
      : [{ ...frame, id: '1', state: 'foreground' }, { ...second, id: '2', state: 'foreground', app_name: 'Synthetic browser' }]))
    if (path.endsWith('/frames')) {
      if (!refreshed) return Response.json(page([frame, second]))
      return Response.json(new URL(String(input)).searchParams.has('cursor')
        ? page([third]) : { items: [second], next_cursor: 'synthetic-next' })
    }
    if (path.endsWith('/thumbnail') || path.endsWith('/image')) return new Response(path, { headers: { 'Content-Type': 'image/jpeg' } })
    if (path.includes('/frames/')) return Response.json({
      ...([frame, second, third].find(item => path.endsWith(`/${item.id}`)) ?? frame),
      ui_text: `UIA ${path.at(-1)}`, ocr_text: 'OCR 内容',
      trigger_kind: 'timer', ocr_decision: 'run', error: '',
    })
    if (path.endsWith('/search')) return Response.json(page([{
      frame: second, source: 'ocr', snippet: '<img src=x onerror=alert(1)>',
    }]))
    if (path.endsWith('/privacy/policy')) return Response.json(emptyPrivacyPolicy())
    if (path.endsWith('/storage/policy') || path.endsWith('/storage/stats')) {
      return Response.json(emptyStorageStats())
    }
    if (path.endsWith('/mcp')) {
      if (options?.method === 'PUT') {
        const requested = JSON.parse(String(options.body)).enabled
        if (!requested) return Response.json({ code: 'forbidden', message: 'Denied' }, { status: 403 })
        enabled = requested
      }
      return Response.json({ enabled })
    }
    throw new Error(`Unexpected fixture request ${path}`)
  })
  vi.stubGlobal('fetch', fetcher)
  let sequence = 0
  const urls = { createObjectURL: vi.fn(() => `blob:synthetic-${++sequence}`), revokeObjectURL: vi.fn() }
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  const RealURL = URL
  vi.stubGlobal('URL', class extends RealURL {
    static createObjectURL = urls.createObjectURL
    static revokeObjectURL = urls.revokeObjectURL
  })
  return { fetcher, urls, ...render(<App />) }
}

it.each([
  ['ocr_queue_full', 'OCR 队列繁忙', 'capture-error'],
  ['uia_failed', '已降级 OCR', 'capture-degraded'],
  ['frame_failed', '截屏失败', 'capture-error'],
  ['unknown_capture_error', '记录异常', 'capture-error'],
])('shows and clears the capture status for %s', async (code, label, style) => {
  let error: string | undefined = code
  setup('#timeline', false, (path, init) => {
    if (path === '/v1/capture' && init?.method === 'GET') return Response.json({ state: 'running', error })
  })
  const status = await screen.findByText(`记录中 · ${label}`)
  expect(status.getAttribute('role')).toBe('status')
  expect(status.classList.contains('capture-error')).toBe(style === 'capture-error')
  expect(status.classList.contains('capture-degraded')).toBe(style === 'capture-degraded')
  error = undefined
  await waitFor(() => {
    expect(status.textContent).toBe('记录中')
    expect(status.classList.contains('capture-error')).toBe(false)
    expect(status.classList.contains('capture-degraded')).toBe(false)
  }, { timeout: 4000 })
})

it.each([['stopped', '已停止'], ['draining', '正在收尾']])('ignores stale UIA warnings while %s', async (state, label) => {
  setup('#timeline', false, path => path === '/v1/capture' ? Response.json({ state, error: 'uia_failed' }) : undefined)
  const status = await screen.findByText(label)
  expect(status.classList.contains(state)).toBe(true)
})

it('shows game and manual pause states in the timeline capture status', async () => {
  setup('#timeline', false, path => {
    if (path === '/v1/capture') return Response.json({
      state: 'running', paused: true, pause_reason: 'game', paused_app: 'cs2.exe',
    })
  })
  const status = await screen.findByText('游戏暂停')
  expect(status.getAttribute('role')).toBe('status')
  expect(status.classList.contains('paused')).toBe(true)
  cleanup()

  window.__SHIGUANG_RUNTIME__ = { baseUrl: 'http://127.0.0.1:54000', token: 'synthetic-token' }
  window.location.hash = '#timeline'
  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
    const path = new URL(String(input)).pathname
    if (path.endsWith('/health')) return Response.json({ status: 'ready', version: '0.1.0' })
    if (path.endsWith('/timeline/day')) return Response.json({ segments: [], frames: [] })
    if (path.endsWith('/capture')) return Response.json({
      state: 'running', paused: true, pause_reason: 'manual', paused_app: null,
    })
    throw new Error(`Unexpected request ${path}`)
  }))
  render(<App />)
  const manual = await screen.findByText('已暂停')
  expect(manual.classList.contains('paused')).toBe(true)
})

it('moves between frames, keeps the image element mounted, switches text sources and releases cached images', async () => {
  const { urls, unmount } = setup('#timeline')
  const image = await screen.findByRole('img', { name: /截图/ })
  fireEvent.keyDown(document.body, { key: 'i' })
  await screen.findByText('OCR 内容')
  fireEvent.click(screen.getByRole('button', { name: 'UIA 文本' }))
  await screen.findByText('UIA 1')
  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  expect(screen.getByRole('img', { name: /截图/ })).toBe(image)
  await screen.findByText('UIA 2')
  fireEvent.keyDown(document.body, { key: 'ArrowLeft' })
  await screen.findByText('UIA 1')
  fireEvent.click(await screen.findByRole('button', { name: '开始记录' }))
  await screen.findByRole('button', { name: '停止记录' })
  unmount()
  expect(urls.revokeObjectURL).toHaveBeenCalledTimes(urls.createObjectURL.mock.calls.length)
})

it('refreshes the timeline and opens the newest segment after stopping capture', async () => {
  const { fetcher } = setup('#timeline', true)
  await screen.findByRole('img', { name: /截图/ })
  fireEvent.click(screen.getByRole('button', { name: '上下文' }))
  fireEvent.click(await screen.findByRole('button', { name: '开始记录' }))
  fireEvent.click(await screen.findByRole('button', { name: '停止记录' }))
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(third.start_ms)))
  await screen.findByText('OCR 内容')
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/3/image'))
  ).toBe(true))
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(third.start_ms)))
})

it('scrubs across segments and plays at the selected speed', async () => {
  vi.stubGlobal('PointerEvent', MouseEvent)
  setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  const slider = screen.getByRole('slider')
  slider.setPointerCapture = vi.fn()
  slider.hasPointerCapture = () => true
  slider.getBoundingClientRect = () => new DOMRect(0, 0, 100, 24)
  fireEvent.pointerDown(slider, { button: 0, clientX: 10 })
  fireEvent.pointerMove(slider, { clientX: 90 })
  expect(slider.getAttribute('aria-valuenow')).toBe(String(second.start_ms))
  fireEvent.keyDown(slider, { key: 'ArrowLeft', shiftKey: true })
  expect(slider.getAttribute('aria-valuenow')).toBe(String(frame.start_ms))
  fireEvent.click(screen.getByRole('button', { name: '回放倍速 1x' }))
  fireEvent.click(screen.getByRole('button', { name: '回放倍速 2x' }))
  expect(screen.getByRole('button', { name: '回放倍速 4x' })).toBeTruthy()
  fireEvent.keyDown(slider, { code: 'Space' })
  await waitFor(() => expect(slider.getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  await screen.findByRole('button', { name: '播放' })
})

it('shows thumbnails immediately and waits briefly before fetching high-resolution frames', async () => {
  const { fetcher } = setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/1/image'))
  ).toBe(true))

  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/thumbnail'))
  ).toBe(true))
  expect(fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/image'))).toBe(false)
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/image'))
  ).toBe(true), { timeout: 1000 })
})

it('aborts superseded frame image requests while quickly switching frames', async () => {
  let frameTwoSignal: AbortSignal | undefined
  let started!: () => void
  const thumbnailStarted = new Promise<void>(resolve => { started = resolve })
  const { fetcher } = setup('#timeline', false, (path, init) => {
    if (path.endsWith('/frames/2/thumbnail')) {
      frameTwoSignal = init?.signal ?? undefined
      started()
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'))
        }, { once: true })
      })
    }
    return undefined
  })

  await screen.findByRole('img', { name: /截图/ })
  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  await thumbnailStarted
  expect(frameTwoSignal?.aborted).toBe(false)
  fireEvent.keyDown(document.body, { key: 'ArrowLeft' })
  await waitFor(() => expect(frameTwoSignal?.aborted).toBe(true))
  expect(fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/image'))).toBe(false)
})

it('renders snippets as plain text and jumps to the exact frame', async () => {
  const { container, fetcher } = setup('#search')
  fireEvent.change(await screen.findByLabelText('关键词'), { target: { value: 'Synthetic' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  const snippet = await screen.findByText('<img src=x onerror=alert(1)>')
  expect(container.querySelector('main img')).toBeNull()
  fireEvent.click(snippet)
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/image'))
  ).toBe(true))
})

it('keeps only timeline, search and settings workspaces and toggles the sidebar', async () => {
  setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  const links = screen.getAllByRole('link').map(link => link.getAttribute('href'))
  expect(links).toEqual(['#timeline', '#search', '#settings'])
  expect(screen.queryByRole('link', { name: '问答与回顾' })).toBeNull()
  const shell = document.querySelector('.shell')!
  expect(shell.classList.contains('replay-shell')).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: '收起侧边栏' }))
  expect(shell.classList.contains('sidebar-collapsed')).toBe(true)
  window.location.hash = '#search'
  await waitFor(() => expect(screen.getByRole('heading', { name: '搜索' })).toBeTruthy())
  expect(shell.classList.contains('replay-shell')).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: '展开侧边栏' }))
  expect(shell.classList.contains('sidebar-collapsed')).toBe(false)
})

it('renders the shiguang logo in the brand instead of the old placeholder', async () => {
  setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  const logo = document.querySelector('img.brand-logo') as HTMLImageElement | null
  expect(logo).not.toBeNull()
  expect(logo?.getAttribute('src')).toContain('shiguang-logo')
  expect(logo?.getAttribute('alt')).toBe('')
  expect(logo?.getAttribute('aria-hidden')).toBe('true')
  expect(screen.queryByText('光')).toBeNull()
  expect(screen.getByText('拾光')).toBeTruthy()
})

it('updates the read-only MCP switch and preserves state on permission denial', async () => {
  setup('#settings')
  fireEvent.click(await screen.findByRole('tab', { name: 'AI 助手' }))
  const enable = await screen.findByRole('button', { name: '开启接入' })
  fireEvent.click(enable)
  const disable = await screen.findByRole('button', { name: '已开启接入（点击关闭）' })
  fireEvent.click(disable)
  expect((await screen.findByRole('alert')).textContent).toContain('权限被拒绝')
  expect(screen.getByText('接入已开启')).toBeTruthy()
})

it('keeps timeline mounted across workspaces without refetching or firing timeline shortcuts in search', async () => {
  const { fetcher } = setup('#timeline')
  const image = await screen.findByRole('img', { name: /截图/ })
  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  const dayCalls = () => fetcher.mock.calls.filter(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day')).length
  expect(dayCalls()).toBe(1)
  window.location.hash = '#search'
  await waitFor(() => expect(screen.getByRole('heading', { name: '搜索' })).toBeTruthy())
  expect(document.querySelector('.replay')?.hasAttribute('hidden')).toBe(true)
  fireEvent.keyDown(document.body, { key: 'ArrowLeft' })
  fireEvent.keyDown(document.body, { key: 'i' })
  fireEvent.keyDown(document.body, { code: 'Space' })
  window.location.hash = '#timeline'
  await waitFor(() => expect(document.querySelector('.replay')?.hasAttribute('hidden')).toBe(false))
  expect(screen.getByRole('img', { name: /截图/ })).toBe(image)
  expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms))
  expect(screen.queryByRole('complementary', { name: '上下文检查器' })).toBeNull()
  expect(dayCalls()).toBe(1)
  await waitFor(() => expect(
    fetcher.mock.calls.some(([url]) => String(url).endsWith('/frames/2/image'))
  ).toBe(true))
})

it('reuses cached dates when navigating away and back', async () => {
  const { fetcher } = setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  const dayCalls = () => fetcher.mock.calls.filter(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day')).length
  const firstDate = screen.getByLabelText('时间线日期').getAttribute('value')
  fireEvent.click(screen.getByRole('button', { name: '后一天' }))
  await waitFor(() => expect(dayCalls()).toBe(2))
  await waitFor(() => expect(screen.getByRole('img', { name: /截图/ })).toBeTruthy())
  fireEvent.click(screen.getByRole('button', { name: '前一天' }))
  await waitFor(() => expect(screen.getByLabelText('时间线日期').getAttribute('value')).toBe(firstDate))
  expect(dayCalls()).toBe(2)
  fireEvent.click(screen.getByRole('button', { name: '后一天' }))
  await waitFor(() => expect(dayCalls()).toBe(2))
})

it('jumps to a cached search target without fetching its day', async () => {
  const { fetcher } = setup('#search')
  fireEvent.change(await screen.findByLabelText('关键词'), { target: { value: 'Synthetic' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  await screen.findByText('<img src=x onerror=alert(1)>')
  fireEvent.click(screen.getByText('<img src=x onerror=alert(1)>'))
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  const dayCalls = () => fetcher.mock.calls.filter(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day')).length
  expect(dayCalls()).toBe(1)
  window.location.hash = '#search'
  await screen.findByRole('heading', { name: '搜索' })
  fireEvent.change(screen.getByLabelText('关键词'), { target: { value: 'Synthetic' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  await screen.findByText('<img src=x onerror=alert(1)>')
  fireEvent.click(screen.getByText('<img src=x onerror=alert(1)>'))
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  expect(dayCalls()).toBe(1)
})

it('prefers timelineDay and falls back when the single-day endpoint is unavailable', async () => {
  const single = setup('#timeline')
  await screen.findByRole('img', { name: /截图/ })
  expect(single.fetcher.mock.calls.some(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day'))).toBe(true)
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  const fallback = setup('#timeline', false, undefined, false)
  await screen.findByRole('img', { name: /截图/ })
  expect(fallback.fetcher.mock.calls.some(([url]) => new URL(String(url)).pathname.endsWith('/timeline'))).toBe(true)
  expect(fallback.fetcher.mock.calls.some(([url]) => new URL(String(url)).pathname.endsWith('/frames'))).toBe(true)
})

it('refreshes in place silently and opens the newest frame on manual refresh', async () => {
  const { fetcher } = setup('#timeline')
  const image = await screen.findByRole('img', { name: /截图/ })
  const before = fetcher.mock.calls.filter(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day')).length
  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => new URL(String(url)).pathname.endsWith('/timeline/day')).length).toBe(before + 1))
  expect(screen.getByRole('img', { name: /截图/ })).toBe(image)
  await waitFor(() => expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(second.start_ms)))
})

it('多屏日期显示屏幕筛选胶囊并切换回放范围', async () => {
  const primaryFrame = { ...frame, id: 11, display: '\\\\.\\DISPLAY2' }
  const secondaryFirst = {
    ...second, id: 12, display: '\\\\.\\DISPLAY1',
    start_ms: start + 1000, end_ms: start + 2000,
  }
  const secondarySecond = {
    ...third, id: 13, display: '\\\\.\\DISPLAY1',
    start_ms: start + 1500, end_ms: start + 1900,
  }
  setup('#timeline', false, path => {
    if (!path.endsWith('/timeline/day')) return undefined
    return Response.json({
      segments: [
        {
          id: '11', start_ms: primaryFrame.start_ms, end_ms: primaryFrame.end_ms,
          app_name: primaryFrame.app_name, window_title: primaryFrame.window_title, state: 'foreground',
        },
        {
          id: '12', start_ms: secondaryFirst.start_ms, end_ms: secondaryFirst.end_ms,
          app_name: secondaryFirst.app_name, window_title: secondaryFirst.window_title, state: 'foreground',
        },
      ],
      frames: [primaryFrame, secondaryFirst, secondarySecond],
    })
  })
  await waitFor(() => expect(screen.getAllByRole('img', { name: /截图/ })).toHaveLength(2))
  expect(screen.getAllByRole('button', { name: /^聚焦屏幕/ }).map(button => button.textContent))
    .toEqual(['屏幕 1 · 左侧', '屏幕 2 · 主屏'])
  const filter = screen.getByRole('group', { name: '屏幕筛选' })
  expect(within(filter).getAllByRole('button').map(button => button.textContent))
    .toEqual(['并排', '屏幕 1', '屏幕 2'])
  expect(within(filter).getByRole('button', { name: '并排' }).getAttribute('aria-pressed')).toBe('true')
  expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(primaryFrame.start_ms))

  fireEvent.click(within(filter).getByRole('button', { name: '屏幕 1' }))
  await waitFor(() =>
    expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(secondaryFirst.start_ms)))
  expect(within(filter).getByRole('button', { name: '屏幕 1' }).getAttribute('aria-pressed')).toBe('true')
  fireEvent.click(screen.getByRole('button', { name: '下一帧' }))
  await waitFor(() =>
    expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(secondarySecond.start_ms)))

  fireEvent.click(screen.getByRole('button', { name: '上下文' }))
  const inspector = await screen.findByRole('complementary', { name: '上下文检查器' })
  expect(within(inspector).getByText('屏幕')).toBeTruthy()
  expect(within(inspector).getByText('屏幕 1')).toBeTruthy()

  fireEvent.click(within(filter).getByRole('button', { name: '并排' }))
  expect(within(filter).getByRole('button', { name: '并排' }).getAttribute('aria-pressed')).toBe('true')
  fireEvent.keyDown(document.body, { key: 'ArrowLeft' })
  expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(primaryFrame.start_ms))
  expect(screen.getByRole('button', { name: '上一帧' }).hasAttribute('disabled')).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: '聚焦屏幕 2' }))
  expect(within(inspector).getByText('屏幕 2')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'UIA 文本' }))
  expect(await within(inspector).findByText('UIA 1')).toBeTruthy()
  const left = screen.getByRole('button', { name: '聚焦屏幕 1' })
  fireEvent.click(left)
  expect(await within(inspector).findByText('UIA 2')).toBeTruthy()
  fireEvent.doubleClick(left)
  expect(screen.getAllByRole('img')).toHaveLength(1)
  fireEvent.keyDown(screen.getByLabelText('时间线日期'), { key: 'Escape' })
  expect(screen.getAllByRole('img')).toHaveLength(1)
  fireEvent.keyDown(document.body, { key: 'Escape' })
  fireEvent.click(screen.getByRole('button', { name: '放大屏幕 1' }))
  fireEvent.doubleClick(screen.getByRole('img'))
  fireEvent.keyDown(document.body, { key: 'ArrowRight' })
  expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(secondarySecond.start_ms))
  expect(within(inspector).getByText('屏幕 1')).toBeTruthy()
})

it('时间线在刷新或窗口重新聚焦时会刷新屏幕目录并按最新物理位置排序', async () => {
  let displaysResponse = {
    mode: 'all',
    selected_displays: [],
    displays: [
      {
        id: '\\\\.\\DISPLAY2', label: '屏幕 1', name: 'F27G30Q Pro', width: 2560, height: 1440,
        left: 0, top: 0, primary: true, position: '主屏', selected: true, connected: true,
      },
    ],
  }
  const primaryFrame = { ...frame, id: 21, display: '\\\\.\\DISPLAY2' }
  const leftFrame = { ...second, id: 22, display: '\\\\.\\DISPLAY1', start_ms: start + 200, end_ms: start + 1200 }
  setup('#timeline', false, path => {
    if (path.endsWith('/capture/displays')) return Response.json(displaysResponse)
    if (path.endsWith('/timeline/day')) return Response.json({
      segments: [],
      frames: [primaryFrame, leftFrame],
    })
  })
  await waitFor(() => expect(screen.getAllByRole('img', { name: /截图/ })).toHaveLength(2))
  expect(screen.getAllByRole('button', { name: /^聚焦屏幕/ }).map(button => button.textContent))
    .toEqual(['屏幕 1 · 主屏', '屏幕 2'])

  displaysResponse = captureDisplays()
  fireEvent(window, new Event('focus'))
  await waitFor(() =>
    expect(screen.getAllByRole('button', { name: /^聚焦屏幕/ }).map(button => button.textContent))
      .toEqual(['屏幕 1 · 左侧', '屏幕 2 · 主屏']))
})

it('单屏日期隐藏屏幕筛选胶囊但保留检查器屏幕标签', async () => {
  const singleFirst = { ...frame, display: '\\\\.\\DISPLAY2' }
  const singleSecond = { ...second, display: '\\\\.\\DISPLAY2' }
  setup('#timeline', false, path => {
    if (!path.endsWith('/timeline/day')) return undefined
    return Response.json({
      segments: [{
        id: '1', start_ms: singleFirst.start_ms, end_ms: singleFirst.end_ms,
        app_name: singleFirst.app_name, window_title: singleFirst.window_title, state: 'foreground',
      }],
      frames: [singleFirst, singleSecond],
    })
  })
  await screen.findByRole('img', { name: /截图/ })
  expect(screen.queryByRole('group', { name: '屏幕筛选' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '上下文' }))
  const inspector = await screen.findByRole('complementary', { name: '上下文检查器' })
  expect(within(inspector).getByText('屏幕 2')).toBeTruthy()
})

it('从单屏搜索跳转到另一屏的同步帧，按当前时刻活跃屏幕动态增减画布并保持焦点', async () => {
  const [left, main] = captureDisplays().displays
  const target = { ...second, start_ms: start + 200, end_ms: start + 600, display: left.id, window_title: '目标窗口' }
  const later = { ...third, display: main.id, start_ms: start + 500, end_ms: start + 600 }
  const lateScreen = { ...frame, id: 4, display: 'extra', start_ms: start + 3600000, end_ms: start + 3601000 }
  setup('#timeline', false, path => {
    if (path.endsWith('/timeline/day')) return Response.json({
      segments: [], frames: [{ ...frame, display: main.id }, target, later, lateScreen],
    })
    if (path.endsWith('/search')) return Response.json(page([{ frame: target, source: 'ocr', snippet: '目标片段' }]))
  })
  fireEvent.click(await screen.findByRole('button', { name: '放大屏幕 2' }))
  window.location.hash = '#search'
  fireEvent.change(await screen.findByLabelText('关键词'), { target: { value: '目标' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  fireEvent.click(await screen.findByText('目标片段'))
  const focused = await screen.findByRole('button', { name: '聚焦屏幕 1' })
  expect(focused.getAttribute('aria-pressed')).toBe('true')
  // 此时刻仅有 2 块屏活跃，不显示 1 小时后才出现的第三屏
  expect(screen.getAllByRole('img', { name: /截图/ })).toHaveLength(2)
  expect(screen.queryByText('此时刻该屏幕无画面')).toBeNull()
  expect(screen.getByText('目标窗口')).toBeTruthy()
  const slider = screen.getByRole('slider')
  expect(slider.getAttribute('aria-valuenow')).toBe(String(target.start_ms))
  fireEvent.click(screen.getByRole('button', { name: '上下文' }))
  fireEvent.click(screen.getByRole('button', { name: 'UIA 文本' }))
  expect(await within(screen.getByRole('complementary', { name: '上下文检查器' })).findByText('UIA 2')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '播放' }))
  await waitFor(() => expect(slider.getAttribute('aria-valuenow')).toBe(String(later.start_ms)))
  fireEvent.click(screen.getByRole('button', { name: '暂停' }))
  expect(focused.getAttribute('aria-pressed')).toBe('true')
  expect(screen.getAllByRole('img', { name: /截图/ })).toHaveLength(2)
  // 步进到 1 小时后仅剩第三屏活跃的时刻，自动退回单屏全画幅展示
  fireEvent.click(screen.getByRole('button', { name: '下一帧' }))
  await waitFor(() => expect(slider.getAttribute('aria-valuenow')).toBe(String(lateScreen.start_ms)))
  await waitFor(() => expect(screen.getAllByRole('img', { name: /截图/ })).toHaveLength(1))
  expect(screen.queryByRole('button', { name: /^聚焦/ })).toBeNull()
})

it('时间线对只记在用的无图记录显示卡片占位且不请求图片', async () => {
  const usageFrame: Frame = {
    ...frame, id: 9, width: null, height: null,
    app_name: 'WeChat.exe', window_title: null,
    capture_level: 'usage', media_state: 'not_saved',
  }
  const { fetcher } = setup('#timeline', false, path => {
    if (!path.endsWith('/timeline/day')) return undefined
    return Response.json({
      segments: [{
        id: '9', start_ms: usageFrame.start_ms, end_ms: usageFrame.end_ms,
        app_name: usageFrame.app_name, window_title: null, state: 'foreground',
      }],
      frames: [usageFrame],
    })
  })
  await waitFor(() =>
    expect(document.querySelector('.replay-imageless strong')?.textContent).toBe('WeChat.exe'))
  expect(screen.getByText('仅记录应用使用时间')).toBeTruthy()
  expect(screen.queryByRole('img', { name: /截图/ })).toBeNull()
  expect(fetcher.mock.calls.some(([url]) => /\/frames\/9\/(image|thumbnail)/.test(String(url)))).toBe(false)
})

it('时间线对仅记录标题的无图记录显示脱敏标题占位', async () => {
  const titleFrame: Frame = {
    ...frame, id: 10, width: null, height: null,
    app_name: 'Notes.exe', window_title: '项目周报',
    capture_level: 'title', media_state: 'not_saved',
  }
  setup('#timeline', false, path => {
    if (!path.endsWith('/timeline/day')) return undefined
    return Response.json({
      segments: [{
        id: '10', start_ms: titleFrame.start_ms, end_ms: titleFrame.end_ms,
        app_name: titleFrame.app_name, window_title: titleFrame.window_title, state: 'foreground',
      }],
      frames: [titleFrame],
    })
  })
  await waitFor(() =>
    expect(document.querySelector('.replay-imageless strong')?.textContent).toBe('Notes.exe'))
  expect(screen.getByText('仅记录标题 · 项目周报')).toBeTruthy()
  expect(screen.queryByRole('img', { name: /截图/ })).toBeNull()
})

it.each([
  ['expired', '原图已自动清理，文字记录仍可查看'],
  ['not_saved', '这条记录只保存了文字'],
  ['unavailable', '当前无法读取原图，文字记录仍可查看'],
] as const)('时间线对 %s 原图状态显示柔和提示且不报错', async (mediaState, message) => {
  const stateFrame: Frame = {
    ...frame, id: 12, width: null, height: null,
    app_name: 'Synthetic editor', window_title: 'Synthetic title',
    capture_level: 'content', media_state: mediaState,
  }
  const { fetcher } = setup('#timeline', false, path => {
    if (!path.endsWith('/timeline/day')) return undefined
    return Response.json({
      segments: [{
        id: '12', start_ms: stateFrame.start_ms, end_ms: stateFrame.end_ms,
        app_name: stateFrame.app_name, window_title: stateFrame.window_title, state: 'foreground',
      }],
      frames: [stateFrame],
    })
  })
  expect(await screen.findByText(message)).toBeTruthy()
  expect(document.querySelector('.replay-imageless strong')?.textContent).toBe('Synthetic editor')
  expect(screen.queryByRole('alert')).toBeNull()
  expect(fetcher.mock.calls.some(([url]) => /\/frames\/12\/(image|thumbnail)/.test(String(url)))).toBe(false)
})

it('搜索对无图记录显示简洁说明并可跳转到时间线占位', async () => {
  const usageFrame: Frame = {
    ...frame, id: 11, width: null, height: null,
    app_name: 'WeChat.exe', window_title: null,
    capture_level: 'usage', media_state: 'not_saved',
  }
  const { fetcher } = setup('#search', false, path => {
    if (path.endsWith('/search')) {
      return Response.json(page([{ frame: usageFrame, source: 'app', snippet: 'WeChat.exe' }]))
    }
    if (path.endsWith('/timeline/day')) {
      return Response.json({ segments: [], frames: [usageFrame] })
    }
  })
  fireEvent.change(await screen.findByLabelText('关键词'), { target: { value: 'WeChat' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  expect(await screen.findByText('只记在用 · 未保存截图和正文')).toBeTruthy()
  fireEvent.click(screen.getByText('WeChat.exe · 无窗口标题'))
  await waitFor(() =>
    expect(screen.getByRole('slider').getAttribute('aria-valuenow')).toBe(String(usageFrame.start_ms)))
  expect(document.querySelector('.replay-imageless strong')?.textContent).toBe('WeChat.exe')
  expect(fetcher.mock.calls.some(([url]) => /\/frames\/11\/(image|thumbnail)/.test(String(url)))).toBe(false)
})

it('搜索对过期和只保存文字的记录使用柔和状态提示', async () => {
  const expiredFrame: Frame = {
    ...frame, id: 13, width: null, height: null,
    app_name: 'Synthetic editor', window_title: 'Old note',
    capture_level: 'content', media_state: 'expired',
  }
  const textOnlyFrame: Frame = {
    ...frame, id: 14, width: null, height: null,
    app_name: 'Synthetic editor', window_title: 'Text only',
    capture_level: 'content', media_state: 'not_saved',
  }
  setup('#search', false, path => {
    if (path.endsWith('/search')) {
      return Response.json(page([
        { frame: expiredFrame, source: 'ocr', snippet: 'old synthetic text' },
        { frame: textOnlyFrame, source: 'ocr', snippet: 'text only snippet' },
      ]))
    }
  })
  fireEvent.change(await screen.findByLabelText('关键词'), { target: { value: 'synthetic' } })
  fireEvent.click(screen.getByRole('button', { name: '搜索' }))
  expect(await screen.findByText('原图已自动清理，文字记录仍可查看')).toBeTruthy()
  expect(await screen.findByText('这条记录只保存了文字')).toBeTruthy()
  expect(screen.queryByRole('alert')).toBeNull()
})
