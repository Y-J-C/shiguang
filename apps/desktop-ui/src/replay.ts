import type { CaptureDisplay, Frame, Segment } from './api/contracts'

export type TimeWindow = [number, number]

export function activeWindow(day: TimeWindow, segments: Segment[], frames: Frame[]): TimeWindow {
  const first = Math.min(segments[0]?.start_ms ?? Infinity, frames[0]?.start_ms ?? Infinity)
  const last = Math.max(segments.at(-1)?.end_ms ?? -Infinity, frames.at(-1)?.end_ms ?? -Infinity)
  if (!Number.isFinite(first)) return day
  const padding = Math.max(30_000, (last - first) * .05)
  return [Math.max(day[0], first - padding), Math.min(day[1], last + padding)]
}

export function zoomWindow(day: TimeWindow, window: TimeWindow, anchor: number, factor: number): TimeWindow {
  const duration = window[1] - window[0]
  const span = Math.min(day[1] - day[0], Math.max(15_000, duration * factor))
  const start = Math.max(day[0], Math.min(day[1] - span, anchor - (anchor - window[0]) * span / duration))
  return [start, start + span]
}

export function nearestFrame(frames: Frame[], time: number) {
  let left = 0
  let right = frames.length
  while (left < right) {
    const middle = Math.floor((left + right) / 2)
    if (frames[middle].start_ms < time) left = middle + 1
    else right = middle
  }
  const before = frames[left - 1]
  const after = frames[left]
  return before && after && time - before.start_ms <= after.start_ms - time ? before : after ?? before
}

export function segmentAt(segments: Segment[], time: number) {
  let low = 0
  let high = segments.length
  while (low < high) {
    const middle = Math.floor((low + high) / 2)
    if (segments[middle].start_ms <= time) low = middle + 1
    else high = middle
  }
  const candidate = segments[low - 1]
  return candidate && candidate.end_ms >= time ? candidate : undefined
}

export function physicalOrder(ids: string[], catalog: CaptureDisplay[]) {
  const located = catalog.filter(item => ids.includes(item.id) && item.connected &&
    Number.isFinite(item.left) && Number.isFinite(item.top))
  located.sort((a, b) => a.left - b.left || a.top - b.top)
  const order = new Set(located.map(item => item.id))
  for (const item of catalog) if (ids.includes(item.id)) order.add(item.id)
  for (const id of [...ids].sort()) order.add(id)
  return [...order]
}

// Each round has at most one capture per screen. Bound skew from the first
// capture so a burst of alternating updates cannot chain across rounds.
export function replayRounds(frames: Frame[]) {
  const steps: Frame[] = []
  const position = new Map<Frame, number>()
  const tracks = new Map<string, Frame[]>()
  const seen = new Set<string>()
  for (const frame of frames) {
    const id = frame.display || ''
    const first = steps.at(-1)
    if (!first || seen.has(id) || frame.start_ms - first.start_ms > 1000) {
      steps.push(frame)
      seen.clear()
    }
    seen.add(id)
    position.set(frame, steps.length - 1)
    const track = tracks.get(id) ?? []
    track.push(frame)
    tracks.set(id, track)
  }

  function alignedIndex(track: Frame[], round: number) {
    let low = 0
    let high = track.length
    while (low < high) {
      const mid = Math.floor((low + high) / 2)
      if (position.get(track[mid])! <= round) low = mid + 1
      else high = mid
    }
    return low - 1
  }
  function activeScreens(screens: string[], round: number, anchorTime: number, graceMs = 10_000) {
    if (round < 0) return screens
    return screens.filter(id => {
      const track = tracks.get(id)
      if (!track?.length) return false
      const idx = alignedIndex(track, round)
      if (idx < 0) return false
      const candidate = track[idx]
      if (position.get(candidate) === round) return true
      const heldUntil = Math.max(candidate.start_ms, candidate.end_ms ?? candidate.start_ms)
      return heldUntil >= anchorTime - graceMs
    })
  }
  function atTime(time: number) {
    const nearest = nearestFrame(steps, time)
    if (!nearest || nearest.start_ms <= time) return nearest
    return steps[Math.max(0, position.get(nearest)! - 1)]
  }

  return { steps, position, tracks, alignedIndex, activeScreens, atTime }
}

export class ImageCache {
  private urls = new Map<string, string>()
  private pending = new Map<string, Promise<string | undefined>>()
  private disposed = false
  private visible = new Set<string>()

  constructor(private readonly limit = 64) {}

  show(...urls: string[]) { this.visible = new Set(urls) }

  peek(key: string) {
    const existing = this.urls.get(key)
    if (!existing) return undefined
    this.urls.delete(key)
    this.urls.set(key, existing)
    return existing
  }

  load(key: string, fetchBlob: () => Promise<Blob>): Promise<string | undefined> {
    const existing = this.urls.get(key)
    if (existing) {
      this.urls.delete(key)
      this.urls.set(key, existing)
      return Promise.resolve(existing)
    }
    const request = this.pending.get(key)
    if (request) return request
    if (this.disposed) return Promise.resolve(undefined)
    const loading = fetchBlob().then(async blob => {
      if (this.disposed) return
      const url = URL.createObjectURL(blob)
      try {
        const image = new Image()
        image.src = url
        await image.decode()
        if (this.disposed) return
        this.urls.set(key, url)
        if (this.urls.size > this.limit) {
          for (const [oldKey, oldUrl] of this.urls) {
            if (this.visible.has(oldUrl) || oldKey === key) continue
            this.urls.delete(oldKey)
            URL.revokeObjectURL(oldUrl)
            break
          }
        }
        return url
      } finally {
        if (!this.urls.has(key)) URL.revokeObjectURL(url)
      }
    }).finally(() => this.pending.delete(key))
    this.pending.set(key, loading)
    return loading
  }

  dispose() {
    this.disposed = true
    for (const url of this.urls.values()) URL.revokeObjectURL(url)
    this.visible.clear()
    this.urls.clear()
  }
}
