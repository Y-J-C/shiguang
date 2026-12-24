import { listen } from '@tauri-apps/api/event'
import { useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from 'react'
import type { EngineState, EngineStateEvent, Frame, Health, LocalApi } from './api/contracts'
import { createLocalApi, describeError } from './api/httpClient'
import {
  getAutostart,
  injectedHandshake,
  nativeHandshake,
  nativeRuntime,
  retryEngine,
  setAutostart,
  setCaptureExclusion,
  setDataDir,
  type CaptureExclusion,
  type NativeHandshake,
  type RuntimeHandshake,
} from './api/runtimeBridge'
import shiguangLogo from './assets/shiguang-logo.png'
import { localDate } from './dates'
import { Onboarding } from './Onboarding'
import { captureErrorLabels, useCaptureController, type CaptureController } from './settings/capture'
import { Settings } from './settings/Settings'
import { Timeline } from './Timeline'
import { Search } from './views'

const workspaces = {
  timeline: { title: '时间线', icon: 'M12 6v6l4 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z' },
  search: { title: '搜索', icon: 'M15.5 15.5 21 21M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z' },
  settings: { title: '设置', icon: 'M4 7h4m4 0h8M4 17h8m4 0h4M8 5v4m8 6v4' },
} as const
const captureNames = { stopped: '已停止', running: '记录中', draining: '正在收尾' }
type Workspace = keyof typeof workspaces

function subscribe(callback: () => void) {
  window.addEventListener('hashchange', callback)
  return () => window.removeEventListener('hashchange', callback)
}

function currentWorkspace(): Workspace {
  const route = location.hash.slice(1)
  return Object.hasOwn(workspaces, route) ? route as Workspace : 'timeline'
}

export function App() {
  const workspace = useSyncExternalStore(subscribe, currentWorkspace)
  const [connection, setConnection] = useState<{ api: LocalApi; health: Health }>()
  const [connectionError, setConnectionError] = useState('')
  const [connecting, setConnecting] = useState(false)
  const [engineState, setEngineState] = useState<EngineState>()
  const [engineError, setEngineError] = useState('')
  const [retryingEngine, setRetryingEngine] = useState(false)
  const [autoStart, setAutoStartState] = useState(false)
  const [autoStartBusy, setAutoStartBusy] = useState(false)
  const [autoStartError, setAutoStartError] = useState('')
  const [captureExclusion, updateCaptureExclusion] = useState<CaptureExclusion>()
  const [exclusionBusy, setExclusionBusy] = useState(false)
  const [exclusionError, setExclusionError] = useState('')
  const [dataDir, setDataDirState] = useState('')
  const [dataDirFromEnv, setDataDirFromEnv] = useState(false)
  const [date, setDate] = useState(localDate)
  const [target, setTarget] = useState<Frame>()
  const [timelineRevision, setTimelineRevision] = useState(0)
  const [openLatest, setOpenLatest] = useState(false)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [onboardingDone, setOnboardingDone] = useState(() => {
    try {
      return localStorage.getItem('shiguang.onboardingCompleted') === 'true'
    } catch {
      return false
    }
  })
  const [onboardingForce, setOnboardingForce] = useState(false)
  const connectedGeneration = useRef(0)
  const reconnectInFlight = useRef(false)
  const apiAbort = useRef<AbortController | undefined>(undefined)
  const refreshTimeline = () => {
    setTarget(undefined)
    setOpenLatest(true)
    setTimelineRevision(revision => revision + 1)
  }
  const captureController = useCaptureController(
    connection?.api,
    Boolean(connection) && (workspace === 'timeline' || workspace === 'settings'),
    refreshTimeline,
  )

  async function connect(handshake: RuntimeHandshake) {
    setConnecting(true)
    setConnectionError('')
    const controller = new AbortController()
    try {
      const api = createLocalApi(handshake, fetch, controller.signal)
      const health = await api.health()
      apiAbort.current?.abort()
      apiAbort.current = controller
      setConnection({ api, health })
      if (typeof handshake.generation === 'number') {
        connectedGeneration.current = handshake.generation
      }
      if (handshake.engineState) setEngineState(handshake.engineState)
      else setEngineState('ready')
      if (typeof handshake.autoStart === 'boolean') setAutoStartState(handshake.autoStart)
      setEngineError('')
      return true
    } catch (failure) {
      controller.abort()
      setConnectionError(describeError(failure))
      return false
    } finally {
      setConnecting(false)
    }
  }

  function applyNativeMetadata(result: NativeHandshake) {
    if (result.engineState) setEngineState(result.engineState)
    if (result.startupError !== undefined) setEngineError(result.startupError ?? '')
    if (typeof result.autoStart === 'boolean') setAutoStartState(result.autoStart)
  }

  async function reconnectToEngine() {
    if (reconnectInFlight.current || !nativeRuntime()) return
    reconnectInFlight.current = true
    apiAbort.current?.abort()
    try {
      const result = await nativeHandshake()
      applyNativeMetadata(result)
      if (result.baseUrl && result.token) {
        const connected = await connect({
          baseUrl: result.baseUrl,
          token: result.token,
          dataDir: result.dataDir,
          dataDirFromEnv: result.dataDirFromEnv,
          generation: result.generation,
          engineState: result.engineState,
          autoStart: result.autoStart,
        })
        if (!connected) {
          setEngineState('degraded')
          setConnectionError(result.startupError ?? '本地引擎未就绪')
        }
      } else {
        setConnectionError(result.startupError ?? '本地引擎未就绪')
      }
    } catch {
      setEngineState('degraded')
      setConnectionError('无法重新连接本地引擎')
    } finally {
      reconnectInFlight.current = false
    }
  }

  useEffect(() => {
    if (nativeRuntime()) {
      setConnecting(true)
      void nativeHandshake().then(result => {
        const { baseUrl, token, captureExclusion, startupError, dataDir, dataDirFromEnv } = result
        updateCaptureExclusion(captureExclusion)
        setDataDirState(dataDir ?? '')
        setDataDirFromEnv(Boolean(dataDirFromEnv))
        applyNativeMetadata(result)
        if (result.generation === undefined) {
          setEngineState(startupError ? 'degraded' : 'ready')
        }
        if (baseUrl && token) {
          return connect({
            baseUrl,
            token,
            dataDir,
            dataDirFromEnv,
            generation: result.generation,
            engineState: result.engineState,
            autoStart: result.autoStart,
          })
        }
        setConnectionError(startupError ?? '本地引擎未就绪')
      }).catch(() => {
        setConnectionError('无法读取桌面运行状态')
      }).finally(() => setConnecting(false))
    } else {
      const handshake = injectedHandshake()
      if (handshake) void connect(handshake)
    }
  }, [])

  useEffect(() => {
    if (!nativeRuntime()) return
    let mounted = true
    const captureSubscription = listen<CaptureExclusion>('capture-exclusion-changed', ({ payload }) => {
      if (mounted) updateCaptureExclusion(payload)
    })
    const engineSubscription = listen<EngineStateEvent>('engine-state-changed', ({ payload }) => {
      if (!mounted) return
      setEngineState(payload.state)
      setEngineError(payload.error ?? '')
      if (
        payload.state === 'ready'
        && payload.generation !== connectedGeneration.current
        && !reconnectInFlight.current
      ) {
        void reconnectToEngine()
      }
    })
    return () => {
      mounted = false
      void captureSubscription.then(unlisten => unlisten())
      void engineSubscription.then(unlisten => unlisten())
      apiAbort.current?.abort()
    }
  }, [])

  async function toggleAutoStart() {
    if (!nativeRuntime() || autoStartBusy) return
    setAutoStartBusy(true)
    setAutoStartError('')
    try {
      setAutoStartState(await setAutostart(!autoStart))
    } catch (failure) {
      setAutoStartError(typeof failure === 'string' ? failure : describeError(failure))
      try {
        setAutoStartState(await getAutostart())
      } catch {
        // Keep the last confirmed state when the follow-up read also fails.
      }
    } finally {
      setAutoStartBusy(false)
    }
  }

  async function retryLocalEngine() {
    if (retryingEngine) return
    setRetryingEngine(true)
    setEngineState('starting')
    setEngineError('')
    try {
      const result = await retryEngine()
      applyNativeMetadata(result)
      if (result.captureExclusion) updateCaptureExclusion(result.captureExclusion)
      if (result.dataDir) setDataDirState(result.dataDir)
      if (result.dataDirFromEnv !== undefined) setDataDirFromEnv(Boolean(result.dataDirFromEnv))
      if (result.baseUrl && result.token) {
        const connected = await connect({
          baseUrl: result.baseUrl,
          token: result.token,
          dataDir: result.dataDir,
          dataDirFromEnv: result.dataDirFromEnv,
          generation: result.generation,
          engineState: result.engineState,
          autoStart: result.autoStart,
        })
        if (!connected) throw new Error(result.startupError ?? '本地服务暂时不可用')
      } else {
        throw new Error(result.startupError ?? '本地服务暂时不可用')
      }
    } catch (failure) {
      setEngineState('degraded')
      setEngineError(typeof failure === 'string' ? failure : describeError(failure))
    } finally {
      setRetryingEngine(false)
    }
  }

  async function toggleCaptureExclusion() {
    setExclusionBusy(true)
    setExclusionError('')
    try {
      updateCaptureExclusion(await setCaptureExclusion(captureExclusion?.status !== 'enabled'))
    } catch (failure) {
      setExclusionError(typeof failure === 'string' ? failure : describeError(failure))
      try {
        updateCaptureExclusion((await nativeHandshake()).captureExclusion)
      } catch {
        updateCaptureExclusion(undefined)
      }
    } finally {
      setExclusionBusy(false)
    }
  }

  async function changeDataDir(path: string, migrate: boolean) {
    const result = await setDataDir({ path, migrate, removeOld: migrate })
    setDataDirState(result.dataDir ?? '')
    setDataDirFromEnv(Boolean(result.dataDirFromEnv))
    updateCaptureExclusion(result.captureExclusion)
    if (result.baseUrl && result.token) {
      const connected = await connect({
        baseUrl: result.baseUrl,
        token: result.token,
        dataDir: result.dataDir,
        dataDirFromEnv: result.dataDirFromEnv,
        generation: result.generation,
        engineState: result.engineState,
        autoStart: result.autoStart,
      })
      if (!connected) throw new Error('保存位置已更改，但重新连接本地引擎失败，请重启拾光')
    }
    refreshTimeline()
    const destination = result.dataDir ?? path
    const summary = migrate
      ? `已移动 ${result.migratedFiles ?? 0} 个文件并切换至 ${destination}`
      : `已更改保存位置至 ${destination}，新记录将保存在新位置`
    return result.cleanupWarning ? `${summary}。${result.cleanupWarning}` : summary
  }

  function manualConnect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const inputs = new FormData(form)
    void connect({ baseUrl: String(inputs.get('baseUrl')), token: String(inputs.get('token')) })
    form.reset()
  }

  function changeDate(next: string) { setTarget(undefined); setOpenLatest(false); setDate(next) }
  function jump(frame: Frame) {
    setOpenLatest(false)
    setDate(localDate(new Date(frame.start_ms)))
    setTarget(frame)
    location.hash = 'timeline'
  }

  function finishOnboarding() {
    setOnboardingDone(true)
    setOnboardingForce(false)
    try {
      localStorage.setItem('shiguang.onboardingCompleted', 'true')
    } catch {
      // 本地偏好不可写时仅在本会话内跳过引导
    }
  }

  const replay = Boolean(connection && workspace === 'timeline')
  const toggleLabel = sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'
  const showOnboarding = Boolean(connection) && !onboardingDone
    && (connection?.health.onboarding_required === true || onboardingForce)
  return <div className={`shell ${replay ? 'replay-shell' : ''} ${sidebarCollapsed ? 'sidebar-collapsed' : ''}`}>
    <aside className="sidebar">
      <div className="brand">
        <img className="brand-logo" src={shiguangLogo} alt="" aria-hidden="true" />
        <span className="brand-name">拾光</span>
        <button type="button" className="sidebar-toggle" aria-label={toggleLabel} title={toggleLabel}
          aria-expanded={!sidebarCollapsed} onClick={() => setSidebarCollapsed(value => !value)}>
          <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
            <path d="M4 5h16v14H4Z" />
            <path d="M9 5v14" />
            <path d={sidebarCollapsed ? 'M12 9.5 15 12l-3 2.5' : 'M16.5 9.5 13.5 12l3 2.5'} />
          </svg>
        </button>
      </div>
      <nav aria-label="工作区">
        {(Object.keys(workspaces) as Workspace[]).map(key => (
          <a key={key} href={`#${key}`} aria-current={workspace === key ? 'page' : undefined} title={workspaces[key].title} aria-label={workspaces[key].title}>
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><path d={workspaces[key].icon} /></svg>
            <span>{workspaces[key].title}</span>
          </a>
        ))}
      </nav>
    </aside>
    <main className="min-w-0">
      {!replay && <header className="toolbar main-heading">
        <h1>{workspaces[workspace].title}</h1>
        {workspace !== 'settings' && <span className="local-state">{connection ? '本地引擎已连接' : '本地引擎未连接'}</span>}
        {workspace === 'settings' && !connection && !connecting && (
          <span className="local-state capture-error" role="status">
            {connectionError || '本地引擎未连接'}
          </span>
        )}
      </header>}
      {(engineState === 'starting' || engineState === 'backoff') &&
        <div className="engine-recovery-banner" role="status">本地服务正在自动恢复…</div>}
      {engineState === 'degraded' &&
        <div className="engine-recovery-banner degraded" role="alert">
          <span>{engineError || '本地服务暂时不可用'}</span>
          <button type="button" className="primary" disabled={retryingEngine}
            onClick={() => void retryLocalEngine()}>
            {retryingEngine ? '正在重试…' : '重试'}
          </button>
        </div>}
      {captureExclusion?.status === 'failed' && workspace !== 'settings' &&
        <p className="panel" role="alert">拾光窗口防录屏未启用（错误代码 {captureExclusion.code}）。</p>}
      {connection ? <>
        <Timeline api={connection.api} date={date} target={target} onDate={changeDate}
          onRefresh={refreshTimeline} latest={openLatest} revision={timelineRevision}
          active={workspace === 'timeline'}
          capture={<CaptureControls controller={captureController} />} />
        {workspace === 'search' && <Search api={connection.api} jump={jump} />}
        {workspace === 'settings' && <Settings
          api={connection.api}
          native={nativeRuntime()}
          autoStart={autoStart}
          autoStartBusy={autoStartBusy}
          autoStartError={autoStartError}
          onToggleAutoStart={() => void toggleAutoStart()}
          capture={captureController}
          captureExclusion={captureExclusion}
          exclusionBusy={exclusionBusy}
          exclusionDisabled={!nativeRuntime() || exclusionBusy || (connecting && !captureExclusion)}
          exclusionError={exclusionError}
          onToggleExclusion={() => void toggleCaptureExclusion()}
          onDisconnect={!nativeRuntime() ? () => { setConnection(undefined); setTarget(undefined) } : undefined}
          dataDir={dataDir}
          dataDirFromEnv={dataDirFromEnv}
          onChangeDataDir={changeDataDir}
          onStoragePurged={() => {
            void captureController.refresh?.()
            refreshTimeline()
          }}
          onShowOnboarding={() => {
            setOnboardingForce(true)
            setOnboardingDone(false)
          }}
        />}
      </> : <section className="panel view-stack connection-panel">
        <h2>连接本地引擎</h2>
        {nativeRuntime() ? <p>{connecting ? '正在连接…' : '桌面端自动连接本地引擎。'}</p> : <>
        <p>启动本地引擎后，填入当前会话握手中的地址和令牌。会话令牌只在当前页面内存中使用。</p>
        <form className="view-stack" onSubmit={manualConnect} autoComplete="off">
          <label>引擎地址<input name="baseUrl" placeholder="http://127.0.0.1:54321" required /></label>
          <label>会话令牌<input name="token" type={'pass' + 'word'} autoComplete="off" required /></label>
          <button className="primary" disabled={connecting}>{connecting ? '正在连接…' : '连接'}</button>
        </form>
        </>}
        {connectionError && <p role="alert">{connectionError}</p>}
      </section>}
    </main>
    {showOnboarding && connection && <Onboarding
      api={connection.api}
      capture={captureController}
      native={nativeRuntime()}
      onSkip={finishOnboarding}
      onComplete={finishOnboarding}
      onOpenAssistant={() => {
        finishOnboarding()
        location.hash = 'settings'
      }}
    />}
  </div>
}

function CaptureControls({ controller }: { controller: CaptureController }) {
  const { state, paused, pauseReason, busy, error, statusError, backendError } = controller
  const code = backendError === 'uia_failed' && state !== 'running' ? '' : backendError
  const backendErrorLabel = code ? ` · ${captureErrorLabels.get(code) ?? '记录异常'}` : ''
  const statusClass = error || statusError || (code && code !== 'uia_failed')
    ? 'capture-error' : code === 'uia_failed' ? 'capture-degraded' : paused ? 'paused' : state ?? ''
  const statusLabel = error || statusError
    ? '记录异常'
    : paused
      ? pauseReason === 'game' ? '游戏暂停' : '已暂停'
      : state ? `${captureNames[state]}${backendErrorLabel}` : '记录状态未知'
  return <div className="capture-controls">
    <div className="toolbar">
      <span className={`local-state ${statusClass}`} role="status">
        {statusLabel}
      </span>
      <button className="primary" disabled={busy || state === undefined || state === 'draining'}
        onClick={() => void controller.toggle()}>{state === 'running' ? '停止记录' : '开始记录'}</button>
    </div>
    {(error || statusError) && <p role="alert">{error || statusError}</p>}
  </div>
}
