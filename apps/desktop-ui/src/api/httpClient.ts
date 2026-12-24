import type { ApiError, LocalApi } from './contracts'
import { validateHandshake, type RuntimeHandshake } from './runtimeBridge'

export class LocalApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message)
  }
}

export function describeError(error: unknown): string {
  if (error instanceof LocalApiError) {
    if (error.code === 'vault_unavailable') {
      return '无法访问系统凭据保管库，请确认 Windows 凭据管理器可用后重试。'
    }
    if (error.code === 'port_in_use') {
      return '当前连接端口已被占用，可改用其他端口。已连接的远程助手可能需要更新地址。'
    }
    if (error.code === 'port_forbidden') {
      return '该端口被系统保留或权限受限，请改用 1024–65535 范围内的其他端口。'
    }
    if (error.code === 'missing_token') {
      return '访问密钥尚未准备，请重新开启 AI 助手访问或重置访问密钥。'
    }
    if (error.status === 400) return '设置内容无效，请检查后重试。'
    if (error.status === 401) return '会话令牌无效，请重新连接本地引擎。'
    if (error.status === 403) return '权限被拒绝，请检查桌面来源或功能授权。'
    if (error.status === 503) return '服务暂不可用，请检查本地引擎状态。'
  }
  return error instanceof Error ? error.message : '操作失败'
}

function mergeSignals(first?: AbortSignal, second?: AbortSignal): AbortSignal | undefined {
  if (!first) return second
  if (!second || first === second) return first
  const combine = (AbortSignal as unknown as {
    any?: (signals: AbortSignal[]) => AbortSignal
  }).any
  if (typeof combine === 'function') return combine.call(AbortSignal, [first, second])
  const controller = new AbortController()
  const abort = (source: AbortSignal) => {
    if (!controller.signal.aborted) controller.abort(source.reason)
  }
  if (first.aborted) {
    abort(first)
    return controller.signal
  }
  if (second.aborted) {
    abort(second)
    return controller.signal
  }
  first.addEventListener('abort', () => abort(first), { once: true })
  second.addEventListener('abort', () => abort(second), { once: true })
  return controller.signal
}

export function createLocalApi(handshake: RuntimeHandshake, request = fetch, connectionSignal?: AbortSignal): LocalApi {
  const { baseUrl, token } = validateHandshake(handshake)

  async function send(path: string, method = 'GET', body?: object, requestSignal?: AbortSignal) {
    const headers = new Headers({ Authorization: `Bearer ${token}` })
    if (body !== undefined) headers.set('Content-Type', 'application/json')
    const signal = mergeSignals(connectionSignal, requestSignal)
    let response: Response
    try {
      response = await request(`${baseUrl}/v1${path}`, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body),
        cache: 'no-store', redirect: 'error', credentials: 'omit',
        signal,
      })
    } catch (error) {
      if (signal?.aborted) throw error
      throw new Error('无法连接本地引擎', { cause: error })
    }
    if (!response.ok) {
      const error: Partial<ApiError> = await response.json().catch(() => ({})) ?? {}
      throw new LocalApiError(response.status, error.code ?? 'http_error', error.message ?? `HTTP ${response.status}`)
    }
    return response
  }

  async function json<Result>(path: string, method?: string, body?: object,
                              requestSignal?: AbortSignal): Promise<Result> {
    return (await send(path, method, body, requestSignal)).json()
  }

  function query(path: string, filters: object) {
    const params = new URLSearchParams()
    for (const [name, value] of Object.entries(filters)) {
      if (value !== undefined) params.set(name, String(value))
    }
    const encoded = params.toString()
    return encoded ? `${path}?${encoded}` : path
  }

  return {
    health: () => json('/health'),
    capture: () => json('/capture'),
    startCapture: () => json('/capture/start', 'POST'),
    stopCapture: () => json('/capture/stop', 'POST'),
    captureDisplays: () => json('/capture/displays'),
    setCaptureDisplays: input => json('/capture/displays', 'PUT', input),
    coverage: filters => json(query('/capture/coverage', filters ?? {})),
    gameMode: () => json('/capture/game-mode'),
    setGameMode: input => json('/capture/game-mode', 'PUT', input),
    pauseCapture: durationMinutes => json('/capture/pause', 'POST',
      durationMinutes === undefined || durationMinutes === null ? {} : { duration_minutes: durationMinutes }),
    resumeCapture: () => json('/capture/resume', 'POST', {}),
    timeline: filters => json(query('/timeline', filters)),
    timelineDay: filters => json(query('/timeline/day', filters)),
    frames: filters => json(query('/frames', filters)),
    frameDetail: (id, requestSignal) => json(`/frames/${id}`, undefined, undefined, requestSignal),
    thumbnail: async (id, requestSignal) => (await send(`/frames/${id}/thumbnail`, 'GET', undefined, requestSignal)).blob(),
    frameImage: async (id, requestSignal) => (await send(`/frames/${id}/image`, 'GET', undefined, requestSignal)).blob(),
    search: filters => json(query('/search', filters)),
    agents: {
      list: () => json('/mcp/agents'),
      create: input => json('/mcp/agents', 'POST', input),
      update: (id, input) => json(`/mcp/agents/${encodeURIComponent(id)}`, 'PUT', input),
      rotate: id => json(`/mcp/agents/${encodeURIComponent(id)}/rotate`, 'POST', {}),
      revoke: id => json(`/mcp/agents/${encodeURIComponent(id)}/revoke`, 'POST', {}),
    },
    mcp: () => json('/mcp'),
    setMcp: input => json('/mcp', 'PUT', input),
    diagnoseMcp: input => json('/mcp/diagnose', 'POST', input ?? {}),
    rotateMcpToken: () => json('/mcp/token/rotate', 'POST', {}),
    privacyPolicy: () => json('/privacy/policy'),
    setPrivacyPolicy: input => json('/privacy/policy', 'PUT', input),
    addPrivacyTerm: term => json('/privacy/keywords', 'POST', { term }),
    removePrivacyTerm: id => json(`/privacy/keywords/${id}`, 'DELETE'),
    storageStats: () => json('/storage/stats'),
    storagePolicy: () => json('/storage/policy'),
    setStoragePolicy: input => json('/storage/policy', 'PUT', input),
    audit: filters => json(query('/audit', filters ?? {})),
    exportAudit: async (filters, format) => (await send(query('/audit/export', { ...filters, format }))).blob(),
    purgePreview: input => json('/storage/purge/preview', 'POST', input),
    purgeStorage: input => json('/storage/purge', 'POST', input),
  }
}
