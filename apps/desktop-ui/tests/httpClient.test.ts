import { describe, expect, it, vi } from 'vitest'
import { createLocalApi, describeError, LocalApiError } from '../src/api/httpClient'

const handshake = { baseUrl: 'http://127.0.0.1:51000', token: 'synthetic-token' }

describe('LocalApi HTTP', () => {
  it('sends the token via authorization only and disallows redirects', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ status: 'ready' }))
    await createLocalApi(handshake, fetcher).health()
    const [url, init] = fetcher.mock.calls[0]
    expect(url).toBe(`${handshake.baseUrl}/v1/health`)
    expect(new Headers(init?.headers).get('Authorization')).toBe('Bearer synthetic-token')
    expect(init?.redirect).toBe('error')
    expect(init?.cache).toBe('no-store')
    expect(() => createLocalApi({ ...handshake, baseUrl: 'http://127.0.0.1.example:51000' }, fetcher)).toThrow()
  })

  it.each([401, 403, 503])('exposes HTTP %s and its error payload', async status => {
    const api = createLocalApi(handshake, async () => Response.json({ code: 'test', message: 'synthetic' }, { status }))
    await expect(api.health()).rejects.toMatchObject({ status, code: 'test', message: 'synthetic' })
  })

  it('reads a JPEG as a Blob', async () => {
    const api = createLocalApi(handshake, async () => new Response(Uint8Array.of(255, 216), { headers: { 'Content-Type': 'image/jpeg' } }))
    const thumbnail = await api.thumbnail(1)
    expect(thumbnail).toBeInstanceOf(Blob)
    expect(thumbnail.type).toBe('image/jpeg')
    expect([...new Uint8Array(await thumbnail.arrayBuffer())]).toEqual([255, 216])
  })

  it('merges optional request signals with the connection signal', async () => {
    const connection = new AbortController()
    const detailRequest = new AbortController()
    const imageRequest = new AbortController()
    const fetcher = vi.fn<typeof fetch>(async () => Response.json({ id: 1 }))
    const api = createLocalApi(handshake, fetcher, connection.signal)

    await api.frameDetail(1, detailRequest.signal)
    await api.thumbnail(2, detailRequest.signal)
    await api.frameImage(3, imageRequest.signal)
    const [detailInit, thumbnailInit, imageInit] = fetcher.mock.calls.map(([, init]) => init)
    expect(detailInit?.signal?.aborted).toBe(false)
    expect(thumbnailInit?.signal?.aborted).toBe(false)
    expect(imageInit?.signal?.aborted).toBe(false)

    detailRequest.abort()
    expect(detailInit?.signal?.aborted).toBe(true)
    expect(thumbnailInit?.signal?.aborted).toBe(true)
    expect(imageInit?.signal?.aborted).toBe(false)
    connection.abort()
    expect(imageInit?.signal?.aborted).toBe(true)
  })

  it('propagates a request abort while fetching a frame image', async () => {
    const request = new AbortController()
    const fetcher = vi.fn<typeof fetch>((_url, init) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => {
        reject(new DOMException('Aborted', 'AbortError'))
      }, { once: true })
    }))
    const api = createLocalApi(handshake, fetcher)
    const pending = api.frameImage(7, request.signal)
    request.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
  })

  it.each([
    ['vault_unavailable', '无法访问系统凭据保管库，请确认 Windows 凭据管理器可用后重试。'],
    ['port_in_use', '当前连接端口已被占用，可改用其他端口。已连接的远程助手可能需要更新地址。'],
    ['port_forbidden', '该端口被系统保留或权限受限，请改用 1024–65535 范围内的其他端口。'],
    ['missing_token', '访问密钥尚未准备，请重新开启 AI 助手访问或重置访问密钥。'],
  ])('maps %s to an actionable Chinese message', (code, expected) => {
    expect(describeError(new LocalApiError(503, code, 'unavailable'))).toBe(expected)
  })

  it('uses session-protected agent endpoints with independent ids', async () => {
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => Response.json({}))
    const agents = createLocalApi(handshake, fetcher).agents!
    await agents.list()
    await agents.create({ display_name: 'Muse' })
    await agents.update('a', { window_hours: 168 })
    await agents.rotate('a')
    await agents.revoke('b')
    expect(fetcher.mock.calls.map(([url, init]) => {
      expect(new Headers(init?.headers).get('Authorization')).toBe('Bearer synthetic-token')
      expect(init?.cache).toBe('no-store')
      return [new URL(String(url)).pathname, init?.method]
    })).toEqual([
      ['/v1/mcp/agents', 'GET'], ['/v1/mcp/agents', 'POST'], ['/v1/mcp/agents/a', 'PUT'],
      ['/v1/mcp/agents/a/rotate', 'POST'], ['/v1/mcp/agents/b/revoke', 'POST'],
    ])
  })

  it('uses the MCP control endpoints', async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ enabled: false }))
      .mockResolvedValueOnce(Response.json({ enabled: true }))
      .mockResolvedValueOnce(Response.json({
        ok: true, url: null, steps: [], conclusion: '连接正常', error_code: null,
      }))
    const api = createLocalApi(handshake, fetcher)
    expect(await api.mcp()).toEqual({ enabled: false })
    expect(await api.setMcp({ enabled: true })).toEqual({ enabled: true })
    await api.diagnoseMcp()
    expect(fetcher.mock.calls.map(([url, init]) => [
      new URL(String(url)).pathname, init?.method, init?.body && JSON.parse(String(init.body)),
    ])).toEqual([
      ['/v1/mcp', 'GET', undefined],
      ['/v1/mcp', 'PUT', { enabled: true }],
      ['/v1/mcp/diagnose', 'POST', {}],
    ])
  })

  it('calls the single-day timeline endpoint with date and timezone', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ segments: [], frames: [] }))
    const api = createLocalApi(handshake, fetcher)
    await api.timelineDay!({ date: '2026-12-18', timezone: 'Asia/Shanghai' })
    const [url] = fetcher.mock.calls[0]
    expect(url).toBe(`${handshake.baseUrl}/v1/timeline/day?date=2026-12-18&timezone=Asia%2FShanghai`)
  })

  it('uses game mode and capture pause control endpoints', async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ enabled: true, apps: [] }))
      .mockResolvedValueOnce(Response.json({ enabled: true, apps: ['cs2.exe'] }))
      .mockResolvedValueOnce(Response.json({ state: 'running', paused: true }))
      .mockResolvedValueOnce(Response.json({ state: 'running' }))
    const api = createLocalApi(handshake, fetcher)
    expect(await api.gameMode()).toEqual({ enabled: true, apps: [] })
    expect(await api.setGameMode({ enabled: true, apps: ['cs2.exe'] })).toEqual({
      enabled: true, apps: ['cs2.exe'],
    })
    expect(await api.pauseCapture(60)).toEqual({ state: 'running', paused: true })
    expect(await api.resumeCapture()).toEqual({ state: 'running' })
    expect(fetcher.mock.calls.map(([url, init]) => [
      new URL(String(url)).pathname, init?.method, init?.body && JSON.parse(String(init.body)),
    ])).toEqual([
      ['/v1/capture/game-mode', 'GET', undefined],
      ['/v1/capture/game-mode', 'PUT', { enabled: true, apps: ['cs2.exe'] }],
      ['/v1/capture/pause', 'POST', { duration_minutes: 60 }],
      ['/v1/capture/resume', 'POST', {}],
    ])
  })

  it('requests today coverage without a trailing query when no filters are supplied', async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ elapsed_sec: 10 }))
      .mockResolvedValueOnce(Response.json({ elapsed_sec: 10 }))
    const api = createLocalApi(handshake, fetcher)
    await api.coverage({ date: '2026-12-22', timezone: 'Asia/Shanghai' })
    await api.coverage()
    expect(fetcher.mock.calls.map(([url]) => String(url))).toEqual([
      `${handshake.baseUrl}/v1/capture/coverage?date=2026-12-22&timezone=Asia%2FShanghai`,
      `${handshake.baseUrl}/v1/capture/coverage`,
    ])
  })

  it('uses privacy policy and personal keyword endpoints', async () => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ personal_terms: [] }))
      .mockResolvedValueOnce(Response.json({ personal_terms: [] }))
      .mockResolvedValueOnce(Response.json({ added: true }))
      .mockResolvedValueOnce(Response.json({ removed: true }))
    const api = createLocalApi(handshake, fetcher)
    await api.privacyPolicy()
    await api.setPrivacyPolicy({ app_rules: [{ match: 'wechat.exe', level: 'deny' }] })
    await api.addPrivacyTerm('my-secret')
    await api.removePrivacyTerm('0123456789abcdef')
    expect(fetcher.mock.calls.map(([url, init]) => [
      new URL(String(url)).pathname, init?.method, init?.body && JSON.parse(String(init.body)),
    ])).toEqual([
      ['/v1/privacy/policy', 'GET', undefined],
      ['/v1/privacy/policy', 'PUT', { app_rules: [{ match: 'wechat.exe', level: 'deny' }] }],
      ['/v1/privacy/keywords', 'POST', { term: 'my-secret' }],
      ['/v1/privacy/keywords/0123456789abcdef', 'DELETE', undefined],
    ])
  })
})
