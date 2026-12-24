import { useEffect, useRef, useState } from 'react'
import type { CaptureState, LocalApi } from '../api/contracts'
import { describeError } from '../api/httpClient'

export const captureErrorLabels = new Map([
  ['ocr_queue_full', 'OCR 队列繁忙'],
  ['uia_failed', '已降级 OCR'],
  ['ocr_failed', 'OCR 识别失败'],
  ['ocr_worker_error', 'OCR 线程异常'],
  ['frame_failed', '截屏失败'],
  ['display_enumeration_failed', '显示器枚举失败'],
  ['capture_listener_failed', '事件监听异常'],
])

export interface CaptureController {
  state?: CaptureState['state']
  paused?: boolean
  pauseReason?: 'game' | 'manual' | null
  pausedApp?: string | null
  busy: boolean
  error: string
  statusError: string
  backendError: string
  toggle: () => Promise<void>
  resume: () => Promise<void>
  refresh?: () => Promise<void>
}

export function useCaptureController(api: LocalApi | undefined, active: boolean, onStopped?: () => void): CaptureController {
  const [state, setState] = useState<CaptureState['state']>()
  const [paused, setPaused] = useState(false)
  const [pauseReason, setPauseReason] = useState<'game' | 'manual' | null>(null)
  const [pausedApp, setPausedApp] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [statusError, setStatusError] = useState('')
  const [backendError, setBackendError] = useState('')
  const [waitingForStop, setWaitingForStop] = useState(false)
  const onStoppedRef = useRef(onStopped)
  onStoppedRef.current = onStopped

  useEffect(() => {
    if (!api) {
      setState(undefined)
      setPaused(false)
      setPauseReason(null)
      setPausedApp(null)
      setStatusError('')
      return
    }
    if (!active || busy) return
    let mounted = true
    let timer: ReturnType<typeof setTimeout> | undefined
    let inFlight = false
    async function refresh() {
      if (!mounted || inFlight || document.hidden) return
      inFlight = true
      try {
        const status = await api!.capture()
        if (mounted) {
          setState(status.state)
          setPaused(Boolean(status.paused))
          setPauseReason(status.pause_reason ?? null)
          setPausedApp(status.paused_app ?? null)
          setBackendError(status.error ?? '')
          setStatusError('')
        }
      } catch (failure) {
        if (mounted) {
          setState(undefined)
          setStatusError(describeError(failure))
        }
      } finally {
        inFlight = false
        if (mounted && !document.hidden) {
          timer = setTimeout(() => void refresh(), 2500)
        }
      }
    }
    function onVisibilityChange() {
      if (timer !== undefined) {
        clearTimeout(timer)
        timer = undefined
      }
      if (!document.hidden) void refresh()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    void refresh()
    return () => {
      mounted = false
      if (timer !== undefined) clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [api, busy, active])

  useEffect(() => {
    if (state === 'stopped' && waitingForStop) {
      setWaitingForStop(false)
      onStoppedRef.current?.()
    }
  })

  async function toggle() {
    if (!api || busy) return
    setBusy(true)
    setError('')
    const stopping = state === 'running'
    if (stopping) setState('draining')
    try {
      const status = await (stopping ? api.stopCapture() : api.startCapture())
      setState(status.state)
      setPaused(Boolean(status.paused))
      setPauseReason(status.pause_reason ?? null)
      setPausedApp(status.paused_app ?? null)
      setBackendError(status.error ?? '')
      if (stopping) setWaitingForStop(true)
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setBusy(false)
    }
  }

  async function resume() {
    if (!api || busy) return
    setBusy(true)
    setError('')
    try {
      const status = await api.resumeCapture()
      setState(status.state)
      setPaused(Boolean(status.paused))
      setPauseReason(status.pause_reason ?? null)
      setPausedApp(status.paused_app ?? null)
      setBackendError(status.error ?? '')
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setBusy(false)
    }
  }

  async function refresh() {
    if (!api || busy) return
    try {
      const status = await api.capture()
      setState(status.state)
      setPaused(Boolean(status.paused))
      setPauseReason(status.pause_reason ?? null)
      setPausedApp(status.paused_app ?? null)
      setBackendError(status.error ?? '')
      setStatusError('')
    } catch (failure) {
      setState(undefined)
      setStatusError(describeError(failure))
    }
  }

  return {
    state, paused, pauseReason, pausedApp, busy, error, statusError, backendError,
    toggle, resume, refresh,
  }
}
