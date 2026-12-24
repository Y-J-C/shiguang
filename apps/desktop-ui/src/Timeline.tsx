import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type { CaptureDisplay, Frame, FrameDetail, LocalApi, Page, Segment, TimelineDay } from './api/contracts'
import { describeError } from './api/httpClient'
import { clock, localDate, midnight, shiftDate, timezone } from './dates'
import { activeWindow, ImageCache, nearestFrame, physicalOrder, replayRounds, segmentAt, zoomWindow, type TimeWindow } from './replay'

const colors = ['#75ad97', '#77abc2', '#b59ac9', '#d2927d', '#c1ab6c', '#8e9ed2']
const tickSteps = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600]
const CACHE_DAYS = 14

type CachedDay = TimelineDay & { loadedAt: number; revision: number; index: number }

function color(app: string | null) {
  const hash = [...(app ?? '')].reduce((value, letter) => (value * 31 + letter.codePointAt(0)!) >>> 0, 0)
  return colors[hash % colors.length]
}

async function collect<Item>(fetchPage: (cursor?: string) => Promise<Page<Item>>, active: () => boolean) {
  const items: Item[] = []
  let cursor: string | undefined
  do {
    const page = await fetchPage(cursor)
    if (!active()) break
    items.push(...page.items)
    cursor = page.next_cursor ?? undefined
  } while (cursor)
  return items
}

export function Timeline({ api, date, onDate, target, onRefresh, latest, revision, capture, active }: {
  api: LocalApi
  date: string
  onDate: (date: string) => void
  target?: Frame
  onRefresh: () => void
  latest: boolean
  revision: number
  capture: ReactNode
  active: boolean
}) {
  const [segments, setSegments] = useState<Segment[]>([])
  const [frames, setFrames] = useState<Frame[]>([])
  const [index, setIndex] = useState(0)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [inspector, setInspector] = useState(false)
  const [fullDay, setFullDay] = useState(false)
  const [zoom, setZoom] = useState<TimeWindow>()
  const [scrubbing, setScrubbing] = useState(false)
  const [hover, setHover] = useState<{ time: number; fraction: number }>()
  const [displayFilter, setDisplayFilter] = useState<string | null>(null)
  const [displayCatalog, setDisplayCatalog] = useState<CaptureDisplay[]>([])
  const [focus, setFocus] = useState<string>()
  const track = useRef<HTMLDivElement>(null)
  const cache = useRef(new Map<string, CachedDay>())
  const cacheApi = useRef(api)
  const framesRef = useRef<Frame[]>([])
  const indexRef = useRef(0)
  const dateRef = useRef(date)
  const latestRevisionRef = useRef<number | undefined>(undefined)
  const keydownRef = useRef<(event: KeyboardEvent) => void>(() => undefined)
  const rounds = useMemo(() => replayRounds(frames), [frames])
  const displayChoices = useMemo(
    () => physicalOrder([...rounds.tracks.keys()], displayCatalog),
    [displayCatalog, rounds],
  )
  const screens = displayChoices
  const multi = screens.length > 1
  const activeDisplay = multi && displayFilter !== null && rounds.tracks.has(displayFilter) ? displayFilter : null
  const parallel = multi && activeDisplay === null
  const anchor = busy ? undefined : frames[index]
  const round = anchor ? rounds.position.get(anchor)! : -1
  const activeScreens = useMemo(() => {
    if (!anchor) return screens
    const live = rounds.activeScreens(screens, round, anchor.start_ms)
    if (live.length) return live
    const fallback = anchor.display || screens[0]
    return fallback ? [fallback] : []
  }, [anchor, round, rounds, screens])
  const parallelScreens = parallel ? activeScreens : []
  const focused = activeDisplay ?? (
    focus !== undefined && (parallel ? parallelScreens.includes(focus) : rounds.tracks.has(focus))
      ? focus
      : (anchor && (!parallel || parallelScreens.includes(anchor.display || ''))
        ? (anchor.display || '')
        : parallelScreens[0] ?? anchor?.display ?? '')
  )
  const focusedTrack = rounds.tracks.get(focused) ?? []
  const focusedIndex = rounds.alignedIndex(focusedTrack, round)
  const frame = focusedTrack[focusedIndex]
  const visibleFrames = parallel ? rounds.steps : focusedTrack
  const visiblePosition = parallel ? round : focusedIndex
  const time = parallel ? anchor?.start_ms : frame?.start_ms ?? anchor?.start_ms
  const displayLabel = (identifier: string) => displayCatalog.find(item => item.id === identifier)?.label
    ?? `屏幕 ${Math.max(1, displayChoices.indexOf(identifier) + 1)}`
  framesRef.current = frames
  indexRef.current = index
  const start = midnight(date)
  const end = midnight(shiftDate(date, 1))
  const day = useMemo<TimeWindow>(() => [start, end], [start, end])
  const window = useMemo(() => zoom ?? (fullDay ? day : activeWindow(day, segments, frames)),
    [zoom, fullDay, day, segments, frames])
  const fraction = (time: number) => (time - window[0]) / (window[1] - window[0])
  const tickStep = useMemo(
    () => (tickSteps.find(step => step * 1000 >= (window[1] - window[0]) / 7) ?? 21600) * 1000,
    [window],
  )
  const ticks = useMemo(() => {
    const values: number[] = []
    for (let tick = start + Math.ceil((window[0] - start) / tickStep) * tickStep;
      tick <= window[1]; tick += tickStep) values.push(tick)
    return values
  }, [start, tickStep, window])
  const frameIndexes = useMemo(
    () => new Map(frames.map((item, position) => [item, position] as const)),
    [frames],
  )
  const apps = useMemo(() => [...new Map([...segments].reverse()
    .filter(segment => segment.app_name)
    .map(segment => [segment.app_name, segment])).entries()].reverse().slice(0, 8), [segments])

  function rememberDay(key: string, value: CachedDay) {
    const days = cache.current
    days.delete(key)
    days.set(key, value)
    while (days.size > CACHE_DAYS) days.delete(days.keys().next().value!)
  }

  if (cacheApi.current !== api) {
    cacheApi.current = api
    cache.current.clear()
  }

  useEffect(() => {
    setPlaying(false)
    setHover(undefined)
    setZoom(undefined)
    setScrubbing(false)
  }, [date])

  useEffect(() => {
    if (!active) {
      setPlaying(false)
      setHover(undefined)
      setScrubbing(false)
    }
  }, [active])

  useEffect(() => {
    if (!active || typeof api.captureDisplays !== 'function') return
    let mounted = true
    const refreshDisplays = () => {
      void api.captureDisplays().then(result => {
        if (!mounted) return
        setDisplayCatalog(result.displays)
      }).catch(() => undefined)
    }
    refreshDisplays()
    const onFocus = () => refreshDisplays()
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refreshDisplays()
    }
    globalThis.addEventListener('focus', onFocus)
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      mounted = false
      globalThis.removeEventListener('focus', onFocus)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [api, active, revision])

  useLayoutEffect(() => {
    setDisplayFilter(null)
    setFocus(target?.display ?? undefined)
    if (target) setZoom(undefined)
  }, [date, target])

  useEffect(() => {
    const entry = cache.current.get(date)
    if (entry && entry.frames === frames) entry.index = index
  }, [date, frames, index])

  useLayoutEffect(() => {
    if (!active) return
    let mounted = true
    setPlaying(false)
    setError('')
    const sameDate = dateRef.current === date
    const previousFrameId = sameDate ? framesRef.current[indexRef.current]?.id : undefined
    const previousIndex = sameDate ? indexRef.current : 0
    const targetFrame = target
    const openLatest = latest && latestRevisionRef.current !== revision
    if (openLatest) latestRevisionRef.current = revision
    dateRef.current = date
    const cached = cache.current.get(date)
    const cacheMiss = !cached
    const stale = targetFrame
      ? cacheMiss || !cached.frames.some(item => item.id === targetFrame.id)
      : cacheMiss || cached.revision !== revision ||
        (date === localDate() && Date.now() - cached.loadedAt > 5000)
    const applyData = (items: Segment[], captures: Frame[], position: number) => {
      setSegments(items)
      setFrames(captures)
      const selected = captures[position]
      if (selected) {
        const display = selected.display || ''
        setFocus(previous => targetFrame || openLatest ? display : previous ?? display)
      }
      setIndex(Math.max(0, Math.min(captures.length - 1, position)))
    }
    let preserveFrameId = targetFrame ? undefined : previousFrameId
    if (cached) {
      cache.current.delete(date)
      cache.current.set(date, cached)
      const position = targetFrame ? cached.frames.findIndex(item => item.id === targetFrame.id)
        : openLatest ? Math.max(0, cached.frames.length - 1)
          : cached.index
      if (!targetFrame && !openLatest) preserveFrameId = cached.frames[position]?.id ?? preserveFrameId
      applyData(cached.segments, cached.frames, position)
      setBusy(false)
      if (!stale) return
    } else {
      setBusy(true)
      setHover(undefined)
      setZoom(undefined)
    }
    const load = async (): Promise<TimelineDay> => {
      const legacy = async (): Promise<TimelineDay> => {
        const [items, captures] = await Promise.all([
          collect(cursor => api.timeline({ date, timezone, cursor, limit: 100 }), () => mounted),
          collect(cursor => api.frames({ start_ms: start, end_ms: end, cursor, limit: 100 }), () => mounted),
        ])
        return { segments: items, frames: captures }
      }
      if (!api.timelineDay) return legacy()
      try {
        return await api.timelineDay({ date, timezone })
      } catch (failure) {
        try {
          return await legacy()
        } catch {
          throw failure
        }
      }
    }
    void load().then(({ segments: items, frames: captures }) => {
      if (!mounted) return
      const cachedFrameId = cache.current.get(date)?.frames[cache.current.get(date)?.index ?? 0]?.id
      if (targetFrame && !captures.some(item => item.id === targetFrame.id)) {
        captures = [...captures, targetFrame]
        captures.sort((left, right) => left.start_ms - right.start_ms || left.id - right.id)
      }
      const position = targetFrame ? captures.findIndex(item => item.id === targetFrame.id)
        : openLatest ? Math.max(0, captures.length - 1)
          : (cachedFrameId ?? preserveFrameId) !== undefined && captures.some(item => item.id === (cachedFrameId ?? preserveFrameId))
            ? captures.findIndex(item => item.id === (cachedFrameId ?? preserveFrameId))
            : sameDate ? Math.max(0, Math.min(captures.length - 1, previousIndex)) : 0
      rememberDay(date, { segments: items, frames: captures, loadedAt: Date.now(), revision, index: position })
      applyData(items, captures, position)
    }).catch(failure => {
      if (!mounted) return
      if (cacheMiss) {
        setSegments([])
        setFrames([])
      }
      setError(describeError(failure))
    }).finally(() => { if (mounted) setBusy(false) })
    return () => { mounted = false }
  }, [api, active, date, start, end, target, latest, revision])

  function seek(time: number) {
    const next = parallel ? rounds.atTime(time) : nearestFrame(visibleFrames, time)
    const position = next ? frameIndexes.get(next) : undefined
    if (position !== undefined && !busy) setIndex(position)
  }

  function step(direction: number, bySegment = false) {
    if (time === undefined) return
    if (bySegment) {
      const next = direction > 0
        ? segments.find(segment => segment.start_ms > time)
        : [...segments].reverse().find(segment => segment.start_ms < time &&
          (segment.app_name !== frame?.app_name || segment.window_title !== frame?.window_title || segment.end_ms <= time))
      if (next) seek(next.start_ms)
      return
    }
    const next = visibleFrames[visiblePosition + direction]
    const position = next ? frameIndexes.get(next) : undefined
    if (position !== undefined) setIndex(position)
  }

  const next = visibleFrames[visiblePosition + 1]
  useEffect(() => {
    if (!playing) return
    if (time === undefined || !next) { setPlaying(false); return }
    const delay = Math.min(2000, Math.max(100, next.start_ms - time))
    const position = frameIndexes.get(next)
    if (position === undefined) { setPlaying(false); return }
    const timer = setTimeout(() => setIndex(position), delay / speed)
    return () => clearTimeout(timer)
  }, [playing, time, frameIndexes, next, speed])

  keydownRef.current = (event: KeyboardEvent) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return
    const element = event.target instanceof HTMLElement ? event.target : null
    if (element?.closest('input, textarea, select, [contenteditable]')) return
    if (event.key === 'Escape' && activeDisplay !== null) {
      event.preventDefault()
      chooseDisplay(null)
      return
    }
    if (['ArrowLeft', 'ArrowRight'].includes(event.key)) {
      event.preventDefault()
      setPlaying(false)
      step(event.key === 'ArrowLeft' ? -1 : 1, event.shiftKey)
    }
    if (element?.closest('button, a')) return
    if (event.code === 'Space' && anchor) { event.preventDefault(); setPlaying(value => !value) }
    if (event.key.toLowerCase() === 'i') setInspector(value => !value)
  }

  useEffect(() => {
    if (!active) return
    const keydown = (event: KeyboardEvent) => keydownRef.current(event)
    globalThis.addEventListener('keydown', keydown)
    return () => globalThis.removeEventListener('keydown', keydown)
  }, [active])

  useEffect(() => {
    const element = track.current
    if (!element || !active) return
    function wheel(event: WheelEvent) {
      event.preventDefault()
      const position = positionAt(event.clientX)
      setZoom(zoomWindow(day, window, position.time, Math.exp(Math.max(-200, Math.min(200, event.deltaY)) * .003)))
      setHover(undefined)
    }
    element.addEventListener('wheel', wheel, { passive: false })
    return () => element.removeEventListener('wheel', wheel)
  }, [active, zoom, fullDay, segments, frames, date])

  function positionAt(clientX: number) {
    const bounds = track.current!.getBoundingClientRect()
    const position = Math.max(0, Math.min(1, (clientX - bounds.left) / (bounds.width || 1)))
    return { fraction: position, time: window[0] + position * (window[1] - window[0]) }
  }

  function zoomBy(factor: number) {
    const center = time !== undefined && fraction(time) >= 0 && fraction(time) <= 1
      ? time : (window[0] + window[1]) / 2
    setZoom(zoomWindow(day, window, center, factor))
    setHover(undefined)
  }

  function chooseDisplay(identifier: string | null) {
    setPlaying(false)
    setDisplayFilter(identifier)
    if (identifier !== null) setFocus(identifier)
  }

  const hovered = hover ? segmentAt(segments, hover.time) : undefined
  const playhead = time === undefined ? undefined : fraction(time)
  const shown = parallel ? (parallelScreens.length ? parallelScreens : [focused]) : [focused]
  const multiShown = parallel && shown.length > 1
  return <section className="replay" hidden={!active} aria-hidden={!active}>
    <div className="replay-top toolbar">
      <div className="replay-group">
        <button onClick={() => onDate(shiftDate(date, -1))} aria-label="前一天">‹</button>
        <input aria-label="时间线日期" type="date" value={date} onChange={event => event.target.value && onDate(event.target.value)} />
        <button onClick={() => onDate(shiftDate(date, 1))} aria-label="后一天">›</button>
        <button onClick={() => onDate(localDate())}>今天</button>
      </div>
      <time>{time !== undefined ? clock(time) : '––:––:––'}</time>
      <div className="replay-group">
        <button aria-label="上一帧" disabled={visiblePosition <= 0} onClick={() => step(-1)}>‹</button>
        <button disabled={!anchor || !next} onClick={() => setPlaying(value => !value)}>{playing ? '暂停' : '播放'}</button>
        <button aria-label="下一帧" disabled={!anchor || !next} onClick={() => step(1)}>›</button>
        <button title="切换回放倍速" aria-label={`回放倍速 ${speed}x`} onClick={() => setSpeed(value => value === 4 ? 1 : value * 2)}>{speed}x</button>
      </div>
      <div className="replay-actions toolbar">
        {capture}
        <button onClick={onRefresh}>刷新</button>
        <button aria-expanded={inspector} aria-controls="context-inspector" onClick={() => setInspector(value => !value)}>上下文</button>
      </div>
    </div>
    <div className={`replay-stage ${inspector ? 'inspecting' : ''}`}>
      <div className="replay-viewport">
        <div className={multiShown ? 'replay-grid parallel' : 'replay-grid'}>
          {shown.map(id => {
            const sequence = rounds.tracks.get(id) ?? []
            const cursor = rounds.alignedIndex(sequence, round)
            const label = displayLabel(id)
            const position = displayCatalog.find(item => item.id === id)?.position
            return <div key={id} className="replay-tile"
              onClick={() => multiShown && setFocus(id)}
              onDoubleClick={() => (multiShown || activeDisplay !== null) && chooseDisplay(parallel ? id : null)}>
              <FrameCanvas api={api} frame={sequence[cursor]} busy={busy} multi={multiShown}
                prefetch={!scrubbing && !playing && !busy}
                neighbors={[sequence[cursor - 1], sequence[cursor + 1], sequence[cursor - 2], sequence[cursor + 2]]} />
              {multiShown && <>
                <button className="replay-focus" aria-label={`聚焦${label}`} aria-pressed={id === focused}>
                  <span>{label}{position && ` · ${position}`}</span>
                </button>
                <button className="replay-expand" aria-label={`放大${label}`}
                  onClick={() => chooseDisplay(id)}>放大</button>
              </>}
            </div>
          })}
        </div>
      </div>
      {inspector && <Inspector api={api} frame={frame} displayLabel={displayLabel} />}
    </div>
    <div className="replay-dock">
      <div className="dock-label toolbar">
        <strong>{frame?.app_name ?? '时间线'}</strong>
        <span>{frame?.window_title}</span>
        <div className="replay-group dock-controls">
          <button onClick={() => { setFullDay(value => !value); setZoom(undefined) }}>{fullDay ? '24h 全天' : '活跃区'}</button>
          <button aria-label="缩小时间轴" onClick={() => zoomBy(1.5)}>−</button>
          <button aria-label="放大时间轴" onClick={() => zoomBy(2 / 3)}>+</button>
        </div>
      </div>
      {displayChoices.length >= 2 && <div className="replay-display-filter" role="group" aria-label="屏幕筛选">
        <button type="button" aria-pressed={activeDisplay === null} onClick={() => chooseDisplay(null)}>并排</button>
        {displayChoices.map(identifier => <button
          key={identifier}
          type="button"
          aria-pressed={activeDisplay === identifier}
          onClick={() => chooseDisplay(identifier)}
        >
          {displayLabel(identifier)}
        </button>)}
      </div>}
      {error && <p role="alert">{error}</p>}
      <div className="replay-ticks" aria-hidden="true">{ticks.map(tick =>
        <span key={tick} style={{ left: `${fraction(tick) * 100}%` }}>{clock(tick).slice(0, tickStep < 60_000 ? 8 : 5)}</span>)}</div>
      <div className="replay-track" ref={track} tabIndex={0} role="slider" aria-label="回放时间"
        aria-valuemin={start} aria-valuemax={end} aria-valuenow={time ?? start}
        aria-valuetext={clock(time ?? start)}
        onPointerDown={event => {
          if (event.button !== 0) return
          event.currentTarget.setPointerCapture(event.pointerId)
          setPlaying(false)
          setScrubbing(true)
          seek(positionAt(event.clientX).time)
        }}
        onPointerMove={event => {
          const position = positionAt(event.clientX)
          setHover(position)
          if (event.currentTarget.hasPointerCapture(event.pointerId)) seek(position.time)
        }}
        onPointerUp={() => setScrubbing(false)}
        onPointerCancel={() => setScrubbing(false)}
        onLostPointerCapture={() => setScrubbing(false)}
        onPointerLeave={() => setHover(undefined)}>
        <ReplaySegments segments={segments} window={window} />
        {playhead !== undefined && playhead >= 0 && playhead <= 1 && <span className="playhead" style={{ left: `${playhead * 100}%` }} />}
        {hover && <div className="replay-hover" style={{ left: `clamp(108px, ${hover.fraction * 100}%, calc(100% - 108px))` }}>
          <time>{clock(hover.time)}</time><strong><i style={{ background: color(hovered?.app_name ?? null) }} />{hovered?.app_name ?? '无应用记录'}</strong>
          {hovered?.window_title && <span>{hovered.window_title}</span>}
        </div>}
      </div>
      <div className="replay-apps">{apps.map(([name, segment]) => <button key={name} onClick={() => {
        setPlaying(false)
        if (fraction(segment.start_ms) < 0 || fraction(segment.start_ms) > 1) setZoom(undefined)
        seek(segment.start_ms)
      }}><i style={{ background: color(name) }} />{name}</button>)}</div>
    </div>
  </section>
}

const ReplaySegments = memo(function ReplaySegments({ segments, window }: {
  segments: Segment[]
  window: TimeWindow
}) {
  const [start, end] = window
  const duration = end - start
  return <>
    {segments.map(segment => {
      const left = Math.max(0, (segment.start_ms - start) / duration)
      const right = Math.min(1, (Math.max(segment.end_ms, segment.start_ms + 1) - start) / duration)
      return right > left && <span key={segment.id} className="replay-segment"
        style={{ left: `${left * 100}%`, width: `${(right - left) * 100}%`, background: color(segment.app_name) }} />
    })}
  </>
})

function FrameCanvas({ api, frame, neighbors, busy, multi, prefetch }: {
  api: LocalApi
  frame?: Frame
  neighbors: (Frame | undefined)[]
  busy: boolean
  multi: boolean
  prefetch: boolean
}) {
  const cache = useRef<ImageCache>(undefined)
  const [image, setImage] = useState<{ url: string; time: number }>()
  const [error, setError] = useState('')
  const previousId = neighbors[0]?.id
  const nextId = neighbors[1]?.id
  const previous2Id = neighbors[2]?.id
  const next2Id = neighbors[3]?.id

  useEffect(() => {
    const images = new ImageCache()
    cache.current = images
    return () => images.dispose()
  }, [api])

  useEffect(() => {
    if (!frame) {
      if (!busy) {
        setImage(undefined)
        setError('')
        cache.current?.show()
      }
      return
    }
    if (isImageless(frame)) {
      setImage(undefined)
      setError('')
      cache.current?.show()
      return
    }
    const images = cache.current!
    let active = true
    let highResolution = false
    const thumbnail = new AbortController()
    const high = new AbortController()
    setError('')
    const cachedHigh = images.peek(`image:${frame.id}`)
    const cachedThumb = images.peek(`thumb:${frame.id}`)
    if (cachedHigh) {
      highResolution = true
      images.show(cachedHigh)
      setImage({ url: cachedHigh, time: frame.start_ms })
    } else if (cachedThumb) {
      images.show(cachedThumb)
      setImage({ url: cachedThumb, time: frame.start_ms })
    }
    function display(url: string, time: number) {
      images.show(url)
      setImage({ url, time })
    }
    const thumbnailPromise = cachedHigh || cachedThumb
      ? Promise.resolve(cachedThumb)
      : images.load(`thumb:${frame.id}`, () => api.thumbnail(frame.id, thumbnail.signal)).then(url => {
        if (active && url && !highResolution) display(url, frame.start_ms)
        return url
      }).catch(() => undefined)
    let timer: ReturnType<typeof setTimeout> | undefined
    if (!highResolution) {
      timer = setTimeout(() => {
        if (!active || highResolution) return
        void images.load(`image:${frame.id}`, () => api.frameImage(frame.id, high.signal)).then(url => {
          if (active && url) {
            highResolution = true
            display(url, frame.start_ms)
          }
        }).catch(async failure => {
          if (!await thumbnailPromise && active) setError(describeError(failure))
        })
      }, 80)
    }
    return () => {
      active = false
      if (timer !== undefined) clearTimeout(timer)
      thumbnail.abort()
      high.abort()
    }
  }, [api, busy, frame, previousId, nextId, previous2Id, next2Id])

  useEffect(() => {
    if (!prefetch || busy || !frame || isImageless(frame)) return
    const images = cache.current
    if (!images) return
    const timer = setTimeout(() => {
      for (const neighbor of neighbors) {
        if (neighbor && !isImageless(neighbor)) {
          void images.load(`thumb:${neighbor.id}`, () => api.thumbnail(neighbor.id)).catch(() => undefined)
        }
      }
    }, 120)
    return () => clearTimeout(timer)
  }, [api, busy, prefetch, frame, previousId, nextId, previous2Id, next2Id])

  return <div className="replay-canvas">
    {frame && isImageless(frame) ? <div className="replay-imageless" role="status">
      <strong>{frame.app_name ?? '未知应用'}</strong>
      <span>{imagelessMessage(frame)}</span>
    </div> :
    image && (frame || busy) ? <img src={image.url} alt={`截图 ${clock(image.time)}`} /> :
      <span role="status">{error || (busy ? '正在读取当天时间线…' : frame ? '正在读取截图…' : multi ? '此时刻该屏幕无画面' : '当天暂无截图')}</span>}
    {image && error && frame && !isImageless(frame) && <p className="replay-image-error" role="alert">{error}</p>}
  </div>
}

function isImageless(frame?: Frame) {
  if (!frame) return false
  return frame.media_state === 'not_saved'
    || frame.media_state === 'expired'
    || frame.media_state === 'purged'
    || frame.media_state === 'unavailable'
    || frame.capture_level === 'usage'
    || frame.capture_level === 'title'
    || (frame.width == null && frame.height == null)
}

function imagelessMessage(frame: Frame) {
  if (frame.media_state === 'expired') return '原图已自动清理，文字记录仍可查看'
  if (frame.media_state === 'unavailable') return '当前无法读取原图，文字记录仍可查看'
  if (frame.capture_level === 'title') return `仅记录标题 · ${frame.window_title || '无标题'}`
  if (frame.capture_level === 'usage') return '仅记录应用使用时间'
  if (frame.media_state === 'purged') return '原图已清理，文字记录仍可查看'
  return '这条记录只保存了文字'
}

function Inspector({ api, frame, displayLabel }: {
  api: LocalApi
  frame?: Frame
  displayLabel: (identifier: string) => string
}) {
  const [result, setResult] = useState<{ id: number; detail?: FrameDetail; error?: string }>()
  const [source, setSource] = useState<'ocr' | 'uia'>('ocr')
  const [feedback, setFeedback] = useState<{ id: number; source: string; message: string }>()
  useEffect(() => {
    if (!frame) return
    let active = true
    const controller = new AbortController()
    void api.frameDetail(frame.id, controller.signal).then(detail => {
      if (active) setResult({ id: frame.id, detail })
    }).catch(error => {
      if (active) setResult({ id: frame.id, error: describeError(error) })
    })
    return () => { active = false; controller.abort() }
  }, [api, frame])

  const current = result?.id === frame?.id ? result : undefined
  const detail = current?.detail
  const text = (source === 'ocr' ? detail?.ocr_text : detail?.ui_text) ?? ''
  return <aside id="context-inspector" className="replay-inspector" aria-label="上下文检查器">
    <h2>帧上下文</h2>
    {frame ? <>
      <dl>
        <dt>应用</dt><dd>{frame.app_name ?? '未知'}</dd>
        <dt>窗口</dt><dd>{frame.window_title ?? '无标题'}</dd>
        {frame.display && <><dt>屏幕</dt><dd>{displayLabel(frame.display)}</dd></>}
        <dt>时间</dt><dd>{clock(frame.start_ms)}</dd>
        <dt>分辨率</dt><dd>{frame.width != null && frame.height != null ? `${frame.width} × ${frame.height}` : '无图记录'}</dd>
        <dt>记录方式</dt><dd>{frame.capture_level === 'usage'
          ? '只记在用'
          : frame.capture_level === 'title'
            ? '仅记录标题'
            : frame.capture_level === 'deny'
              ? '不记录'
              : '记录内容'}</dd>
        <dt>触发</dt><dd>{detail?.trigger_kind ?? '—'}</dd>
        <dt>OCR 门控</dt><dd>{detail?.ocr_decision ?? '—'}</dd>
        <dt>OCR 状态</dt><dd>{frame.ocr_status}</dd>
      </dl>
      <div className="toolbar" aria-label="文本来源">
        <button aria-pressed={source === 'ocr'} onClick={() => setSource('ocr')}>OCR 文本</button>
        <button aria-pressed={source === 'uia'} onClick={() => setSource('uia')}>UIA 文本</button>
      </div>
      {(current?.error || detail?.error) && <p role="alert">{current?.error || detail?.error}</p>}
      <div className="panel-heading">
        <span>{[...text].length} 字符</span>
        <button disabled={!text} onClick={async () => {
          let message = '已复制'
          try { await navigator.clipboard.writeText(text) }
          catch { message = '复制失败，请手动复制文本' }
          setFeedback({ id: frame.id, source, message })
        }}>复制</button>
      </div>
      <pre>{text || (!current ? '正在读取帧详情…' : '该帧无此来源文字')}</pre>
      <p role="status">{feedback?.id === frame.id && feedback.source === source ? feedback.message : ''}</p>
    </> : <p>暂无可查看的帧</p>}
  </aside>
}
