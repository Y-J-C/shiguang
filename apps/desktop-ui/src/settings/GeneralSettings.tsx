import { useEffect, useState } from 'react'
import type { CaptureDisplay, CaptureDisplays, CoverageToday, GameModeState, LocalApi } from '../api/contracts'
import { describeError } from '../api/httpClient'
import type { CaptureExclusion } from '../api/runtimeBridge'
import { localDate, timezone } from '../dates'
import { captureErrorLabels, type CaptureController } from './capture'

const recordingNames = {
  stopped: '已停止',
  running: '正在记录',
  draining: '正在收尾',
} as const

function gameModeFallback(): GameModeState {
  return { enabled: true, apps: [], paused: false, pause_reason: null, paused_app: null }
}

function formatDuration(totalSeconds: number) {
  const total = Math.max(0, Math.round(totalSeconds))
  if (total === 0) return '0 分钟'
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  if (hours > 0 && minutes > 0) return `${hours} 小时 ${minutes} 分钟`
  if (hours > 0) return `${hours} 小时`
  if (minutes > 0) return `${minutes} 分钟`
  return `${total} 秒`
}

function coverageSummary(coverage: CoverageToday) {
  if (
    coverage.elapsed_sec <= 0
    || (coverage.foreground_sec <= 0 && coverage.unknown_sec <= 0 && coverage.paused_sec <= 0)
  ) {
    return '今天暂无记录'
  }
  const percent = Math.round((coverage.coverage_ratio ?? 0) * 100)
  const parts = [`今天已记录 ${percent}%（${formatDuration(coverage.foreground_sec)}）`]
  if (coverage.paused_game_sec > 0) parts.push(`游戏暂停 ${formatDuration(coverage.paused_game_sec)}`)
  if (coverage.paused_manual_sec > 0) parts.push(`手动暂停 ${formatDuration(coverage.paused_manual_sec)}`)
  if ((coverage.paused_privacy_sec ?? 0) > 0) parts.push(`隐私保护暂停 ${formatDuration(coverage.paused_privacy_sec ?? 0)}`)
  if (coverage.gap_sec > 0) parts.push(`另有 ${formatDuration(coverage.gap_sec)}未记录`)
  else if (coverage.unknown_sec > 0) parts.push(`另有 ${formatDuration(coverage.unknown_sec)}未能识别应用`)
  return parts.join(' · ')
}

export function GeneralSettings({
  api,
  capture,
  captureExclusion,
  exclusionBusy,
  exclusionDisabled,
  exclusionError,
  native,
  autoStart,
  autoStartBusy,
  autoStartError,
  onToggleAutoStart,
  onToggleExclusion,
  onDisconnect,
  onShowOnboarding,
}: {
  api: LocalApi
  capture: CaptureController
  captureExclusion?: CaptureExclusion
  exclusionBusy: boolean
  exclusionDisabled: boolean
  exclusionError: string
  native: boolean
  autoStart: boolean
  autoStartBusy: boolean
  autoStartError: string
  onToggleAutoStart: () => void
  onToggleExclusion: () => void
  onDisconnect?: () => void
  onShowOnboarding?: () => void
}) {
  const captureError = capture.error || capture.statusError
  const backendCode = capture.backendError === 'uia_failed' && capture.state !== 'running'
    ? '' : capture.backendError
  const backendNotice = backendCode ? (captureErrorLabels.get(backendCode) ?? '记录异常') : ''
  const paused = Boolean(capture.paused)
  const pauseReason = capture.pauseReason ?? null
  const captureState = captureError
    ? '记录异常'
    : paused
      ? pauseReason === 'game'
        ? `游戏暂停中${capture.pausedApp ? ` · ${capture.pausedApp}` : ''}`
        : '已暂停记录'
      : capture.state
        ? recordingNames[capture.state]
        : '状态不可用'
  const captureClass = captureError
    ? 'capture-error'
    : backendCode && backendCode !== 'uia_failed'
      ? 'capture-error'
      : backendCode === 'uia_failed'
        ? 'capture-degraded'
        : paused ? 'paused' : capture.state ?? ''
  const protectionEnabled = captureExclusion?.status === 'enabled'
  const protectionFailed = captureExclusion?.status === 'failed'
  const [displays, setDisplays] = useState<CaptureDisplays>()
  const [displayReload, setDisplayReload] = useState(0)
  const [displayLoading, setDisplayLoading] = useState(true)
  const [displayBusy, setDisplayBusy] = useState(false)
  const [displayError, setDisplayError] = useState('')
  const [displayNotice, setDisplayNotice] = useState('')
  const [gameMode, setGameMode] = useState<GameModeState>(gameModeFallback)
  const [gameModeLoading, setGameModeLoading] = useState(true)
  const [gameModeBusy, setGameModeBusy] = useState(false)
  const [gameModeError, setGameModeError] = useState('')
  const [gameModeOpen, setGameModeOpen] = useState(false)
  const [gameAppDraft, setGameAppDraft] = useState('')
  const [coverage, setCoverage] = useState<CoverageToday>()
  const [coverageLoading, setCoverageLoading] = useState(true)

  useEffect(() => {
    let mounted = true
    setDisplayLoading(true)
    setDisplayError('')
    setDisplayNotice('')
    api.captureDisplays().then(result => {
      if (mounted) setDisplays(result)
    }).catch(failure => {
      if (mounted) {
        setDisplayError(describeError(failure))
      }
    }).finally(() => {
      if (mounted) setDisplayLoading(false)
    })
    return () => { mounted = false }
  }, [api, displayReload])

  useEffect(() => {
    let mounted = true
    setGameModeLoading(true)
    api.gameMode().then(result => {
      if (mounted) setGameMode(result)
    }).catch(failure => {
      if (mounted) setGameModeError(describeError(failure))
    }).finally(() => {
      if (mounted) setGameModeLoading(false)
    })
    return () => { mounted = false }
  }, [api])

  useEffect(() => {
    let mounted = true
    setCoverageLoading(true)
    async function loadCoverage() {
      if (typeof api.coverage !== 'function') {
        if (mounted) {
          setCoverage(undefined)
          setCoverageLoading(false)
        }
        return
      }
      try {
        const result = await api.coverage({ date: localDate(), timezone })
        if (mounted) setCoverage(result)
      } catch {
        if (mounted) setCoverage(undefined)
      } finally {
        if (mounted) setCoverageLoading(false)
      }
    }
    void loadCoverage()
    const timer = setInterval(() => void loadCoverage(), 30_000)
    return () => {
      mounted = false
      clearInterval(timer)
    }
  }, [api, capture.state, capture.paused])

  async function applyGameMode(input: { enabled?: boolean; apps?: string[] }) {
    if (gameModeBusy || gameModeLoading) return
    const previous = gameMode
    setGameModeBusy(true)
    setGameModeError('')
    setGameMode(current => ({
      ...current,
      enabled: input.enabled ?? current.enabled,
      apps: input.apps ?? current.apps,
    }))
    try {
      setGameMode(await api.setGameMode(input))
    } catch (failure) {
      setGameMode(previous)
      setGameModeError(describeError(failure))
    } finally {
      setGameModeBusy(false)
    }
  }

  function addGameApp() {
    const candidate = gameAppDraft.trim()
    if (!candidate) return
    if (gameMode.apps.some(app => app.toLowerCase() === candidate.toLowerCase())) {
      setGameAppDraft('')
      return
    }
    setGameAppDraft('')
    void applyGameMode({ apps: [...gameMode.apps, candidate] })
  }

  function removeGameApp(app: string) {
    void applyGameMode({ apps: gameMode.apps.filter(item => item !== app) })
  }

  async function applyDisplays(mode: 'all' | 'selected', selected: string[]) {
    if (!displays || displayBusy) return
    setDisplayBusy(true)
    setDisplayError('')
    setDisplayNotice('')
    try {
      const next = await api.setCaptureDisplays({ mode, selected_displays: selected })
      setDisplays(next)
    } catch (failure) {
      setDisplayError(describeError(failure))
    } finally {
      setDisplayBusy(false)
    }
  }

  function changeMode(mode: 'all' | 'selected') {
    if (!displays || displays.mode === mode) return
    if (mode === 'all') {
      void applyDisplays('all', displays.selected_displays)
      return
    }
    const selected = displays.displays.filter(display => display.selected).map(display => display.id)
    if (!selected.length) {
      setDisplayNotice('请至少保留一个要记录的屏幕')
      return
    }
    void applyDisplays('selected', selected)
  }

  function toggleDisplay(display: CaptureDisplay) {
    if (!displays) return
    if (display.selected) {
      const remaining = displays.displays.filter(item => item.selected && item.id !== display.id)
      if (!remaining.some(item => item.connected)) {
        setDisplayError('')
        setDisplayNotice('请至少保留一个要记录的屏幕')
        return
      }
      void applyDisplays('selected', remaining.map(item => item.id))
      return
    }
    void applyDisplays('selected', [
      ...displays.displays.filter(item => item.selected).map(item => item.id),
      display.id,
    ])
  }

  const singleDisplay = (displays?.displays.length ?? 0) <= 1
  function displayDescription(display: CaptureDisplay) {
    if (!display.connected) return '未连接'
    const resolution = `${display.width} × ${display.height}`
    if (singleDisplay || display.primary || !display.position) return resolution
    return `${resolution} · ${display.position}`
  }

  return <div className="settings-tab" role="tabpanel" aria-label="常规">
    <section className="settings-group" aria-labelledby="recording-title">
      <h2 id="recording-title" className="settings-group-title">屏幕记录</h2>
      <div className="settings-card">
        <div className="setting-row recording-row">
          <div className="setting-copy">
            <span className={`recording-state ${captureClass}`} role="status">
              <span className="record-dot" aria-hidden="true">●</span>
              <span>{captureState}</span>
            </span>
            {backendNotice && !captureError && (
              <span className={backendCode === 'uia_failed' ? 'settings-inline-warning' : 'settings-inline-error'}>
                {backendNotice}
              </span>
            )}
            {paused && pauseReason === 'game' && <span className="setting-row-description">游戏退出后自动恢复</span>}
            {!paused && capture.state === 'stopped' && !captureError && (
              <span className="setting-row-description">可在时间线右上角或系统托盘随时开启记录</span>
            )}
          </div>
          {paused && (
            <div className="setting-control">
              <button type="button" className="primary" disabled={capture.busy} onClick={() => void capture.resume()}>
                立即恢复
              </button>
            </div>
          )}
        </div>
        {!coverageLoading &&
          <p className="coverage-summary" role="status">
            {coverage ? coverageSummary(coverage) : '今天暂无记录'}
          </p>}
      </div>
      {captureError && <p className="settings-inline-error" role="alert">{captureError}</p>}
      <div className="settings-card capture-displays-card" role="group" aria-labelledby="capture-displays-title">
        <div className="capture-displays-head">
          <h3 id="capture-displays-title" className="capture-displays-title">记录屏幕</h3>
          <div className="capture-displays-actions">
            <div className="segmented-control" role="group" aria-label="记录范围">
              <button
                type="button"
                aria-pressed={displays?.mode === 'all'}
                disabled={!displays || displayBusy || displayLoading}
                onClick={() => changeMode('all')}
              >
                全部屏幕
              </button>
              <button
                type="button"
                aria-pressed={displays?.mode === 'selected'}
                disabled={!displays || displayBusy || displayLoading}
                onClick={() => changeMode('selected')}
              >
                指定屏幕
              </button>
            </div>
            <button
              type="button"
              className="refresh-button"
              aria-label="刷新屏幕列表"
              disabled={displayLoading || displayBusy}
              onClick={() => setDisplayReload(value => value + 1)}
            >
              刷新
            </button>
          </div>
        </div>
        {displayLoading && !displays && <p className="capture-displays-message settings-inline-note" role="status">正在读取屏幕列表…</p>}
        {displays && displays.displays.length === 0 && !displayLoading &&
          <p className="capture-displays-message settings-inline-note">未检测到已连接的屏幕。</p>}
        {displays && displays.displays.length > 0 && <div className="capture-display-list" role="list">
          {displays.displays.map(display => <div className="capture-display-row" role="listitem" key={display.id}>
            <div className="capture-display-copy">
              <div className="capture-display-title">
                <span>{display.label}</span>
                {display.connected && display.primary && <span className="display-badge">主屏</span>}
                {display.name && <span className="capture-display-name">{display.name}</span>}
                {!display.connected && <span className="display-badge disconnected">未连接</span>}
              </div>
              <div className="capture-display-meta">{displayDescription(display)}</div>
            </div>
            <button
              type="button"
              role="switch"
              className="switch"
              aria-label={`记录 ${display.label}`}
              aria-checked={display.selected}
              disabled={displayBusy || displayLoading}
              onClick={() => toggleDisplay(display)}
            >
              <span className="switch-thumb" aria-hidden="true" />
            </button>
          </div>)}
        </div>}
        {(displayNotice || displayError) && <div className="capture-displays-feedback">
          {displayNotice && <p className="settings-inline-note capture-displays-notice" role="status">{displayNotice}</p>}
          {displayError && <p className="settings-inline-error" role="alert">{displayError}</p>}
        </div>}
      </div>
      <div className="settings-card game-mode-card" role="group" aria-labelledby="game-mode-title">
        <div className="setting-row">
          <div className="setting-copy">
            <h3 id="game-mode-title" className="capture-displays-title">游戏模式</h3>
            <div className="setting-row-title">打游戏时自动暂停</div>
            <div className="setting-row-description">检测到游戏时彻底休眠并释放显卡资源，游戏退出后自动恢复。</div>
          </div>
          <button
            type="button"
            role="switch"
            className="switch"
            aria-label="打游戏时自动暂停"
            aria-checked={gameMode.enabled}
            disabled={gameModeBusy || gameModeLoading}
            onClick={() => void applyGameMode({ enabled: !gameMode.enabled })}
          >
            <span className="switch-thumb" aria-hidden="true" />
          </button>
        </div>
        {gameMode.enabled && <button
          type="button"
          className="setting-row settings-nav-row"
          aria-expanded={gameModeOpen}
          onClick={() => setGameModeOpen(open => !open)}
        >
          <span className="setting-row-title">自定义暂停应用</span>
          <span className="setting-row-action">
            <span>{gameMode.apps.length > 0 ? `${gameMode.apps.length} 个` : '按默认游戏识别'}</span>
            <span aria-hidden="true"> ›</span>
          </span>
        </button>}
        {gameMode.enabled && gameModeOpen && <div className="settings-subpanel game-mode-editor">
          {gameMode.apps.length > 0 && <div className="game-app-pills">
            {gameMode.apps.map(app => <span className="game-app-pill" key={app}>
              <span>{app}</span>
              <button type="button" aria-label={`移除 ${app}`} disabled={gameModeBusy}
                onClick={() => removeGameApp(app)}>×</button>
            </span>)}
          </div>}
          <form className="excluded-add" onSubmit={event => { event.preventDefault(); addGameApp() }}>
            <input
              aria-label="自定义暂停应用名称"
              placeholder="例如 cs2.exe"
              value={gameAppDraft}
              disabled={gameModeBusy}
              onChange={event => setGameAppDraft(event.target.value)}
              onKeyDown={event => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  addGameApp()
                }
              }}
            />
            <button type="submit" disabled={gameModeBusy || !gameAppDraft.trim()}>＋ 添加应用</button>
          </form>
        </div>}
        {gameModeError && <p className="settings-inline-error game-mode-error" role="alert">{gameModeError}</p>}
      </div>
      <div className="settings-card autostart-card">
        <div className="setting-row">
          <div className="setting-copy">
            <div className="setting-row-title">随电脑启动</div>
            <div className="setting-row-description">开机后在后台静默运行，不打扰桌面</div>
          </div>
          <div className="setting-control">
            {!native && <span className="settings-inline-note">仅桌面端支持</span>}
            <button
              type="button"
              role="switch"
              className="switch"
              aria-label="随电脑启动"
              aria-checked={autoStart}
              disabled={!native || autoStartBusy}
              onClick={onToggleAutoStart}
            >
              <span className="switch-thumb" aria-hidden="true" />
            </button>
          </div>
        </div>
        {autoStartError && <p className="settings-inline-error autostart-error" role="alert">{autoStartError}</p>}
      </div>
    </section>

    <section className="settings-group" aria-labelledby="window-protection-title">
      <h2 id="window-protection-title" className="settings-group-title">窗口保护</h2>
      <div className="settings-card">
        <div className="setting-row">
          <div className="setting-copy">
            <div className="setting-row-title">截屏时隐藏拾光</div>
            <div className="setting-row-description">开启后录屏及 UU 远程、向日葵等远程桌面也看不到拾光窗口（可从系统托盘右键随时关闭）。</div>
          </div>
          <div className="setting-control">
            {!native && <span className="settings-inline-note">仅桌面端支持</span>}
            {protectionFailed && (
              <span className="settings-inline-warning" role="status">
                <span>保护未生效</span><span>（错误代码 {captureExclusion.code}）</span>
              </span>
            )}
            <button
              type="button"
              role="switch"
              className="switch"
              aria-label="截屏时隐藏拾光"
              aria-checked={protectionEnabled}
              disabled={exclusionDisabled}
              onClick={onToggleExclusion}
            >
              <span className="switch-thumb" aria-hidden="true" />
            </button>
          </div>
        </div>
      </div>
      {exclusionError && <p className="settings-inline-error" role="alert">{exclusionError}</p>}
    </section>

    <div className="settings-footer">
      <span>关于拾光 · v0.1.0</span>
      <span className="settings-footer-links">
        {onShowOnboarding && <button type="button" className="link-button" onClick={onShowOnboarding}>重新查看上手引导</button>}
        {!native && onDisconnect && <button type="button" className="link-button" onClick={onDisconnect}>断开连接</button>}
      </span>
    </div>
  </div>
}
