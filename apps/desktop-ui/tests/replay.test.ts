import { afterEach, expect, it, vi } from 'vitest'
import { activeWindow, ImageCache, nearestFrame, physicalOrder, replayRounds, segmentAt, zoomWindow } from '../src/replay'
import type { CaptureDisplay, Frame } from '../src/api/contracts'

afterEach(() => vi.unstubAllGlobals())

it('focuses on the active range and anchors continuous zoom within the day', () => {
  const minute = 60_000
  const day: [number, number] = [0, 1440 * minute]
  const frames = [{ start_ms: 720 * minute, end_ms: 725 * minute }] as Frame[]
  const active = activeWindow(day, [], frames)
  expect(active).toEqual([719.5 * minute, 725.5 * minute])
  expect(zoomWindow(day, active, 721 * minute, .5)).toEqual([720.25 * minute, 723.25 * minute])
  expect(zoomWindow(day, active, 721 * minute, 1000)).toEqual(day)
  expect(nearestFrame([...frames, { ...frames[0], start_ms: 800 * minute }], 790 * minute)?.start_ms).toBe(800 * minute)
})

it('finds the hovered segment with a binary search', () => {
  const segments = [
    { id: 'one', start_ms: 0, end_ms: 100, app_name: 'One', window_title: null, state: 'foreground' },
    { id: 'two', start_ms: 200, end_ms: 300, app_name: 'Two', window_title: null, state: 'foreground' },
    { id: 'three', start_ms: 400, end_ms: 500, app_name: 'Three', window_title: null, state: 'foreground' },
  ] as const
  expect(segmentAt([...segments], 50)?.id).toBe('one')
  expect(segmentAt([...segments], 200)?.id).toBe('two')
  expect(segmentAt([...segments], 350)).toBeUndefined()
  expect(segmentAt([...segments], 500)?.id).toBe('three')
})

it('deduplicates image loads, evicts the least recently used image and preserves the displayed URL', async () => {
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  const revoke = vi.spyOn(URL, 'revokeObjectURL')
  const cache = new ImageCache(3)
  const blob = vi.fn(async () => new Blob(['synthetic']))
  try {
    const [first, duplicate] = await Promise.all([cache.load('first', blob), cache.load('first', blob)])
    expect(first).toBe(duplicate)
    expect(blob).toHaveBeenCalledTimes(1)
    cache.show(first!)
    const second = await cache.load('second', blob)
    const third = await cache.load('third', blob)
    expect(await cache.load('second', blob)).toBe(second)
    const fourth = await cache.load('fourth', blob)
    expect(revoke.mock.calls).toEqual([[third]])
    cache.dispose()
    expect(revoke.mock.calls).toEqual([[third], [first], [second], [fourth]])
  } finally {
    cache.dispose()
    revoke.mockRestore()
  }
})

it('orders screens by left then top with catalog and stable ID fallbacks', () => {
  const displays = [
    { id: 'main', left: 0, top: 0, connected: true },
    { id: 'bottom', left: -900, top: 200, connected: true },
    { id: 'top', left: -900, top: -200, connected: true },
    { id: 'offline', connected: false },
  ] as CaptureDisplay[]
  expect(physicalOrder(['z', 'bottom', 'main', 'a', 'offline', 'top'], displays))
    .toEqual(['top', 'bottom', 'main', 'offline', 'a', 'z'])
})

it('groups skewed captures once, holds idle screens and reports only active screens per moment', () => {
  const frames = [
    { display: 'remote', start_ms: 0, end_ms: 60_000 },
    { display: 'a', start_ms: 600_000, end_ms: 600_000 },
    { display: 'b', start_ms: 600_420, end_ms: 660_000 },
    { display: 'a', start_ms: 660_000, end_ms: 660_000 },
    { display: 'c', start_ms: 3_600_000, end_ms: 3_601_000 },
  ] as Frame[]
  const rounds = replayRounds(frames)
  const screens = ['remote', 'a', 'b', 'c']
  expect(rounds.steps.map(item => item.start_ms)).toEqual([0, 600_000, 660_000, 3_600_000])
  const aligned = (id: string, step: number) => {
    const track = rounds.tracks.get(id)!
    return track[rounds.alignedIndex(track, step)]
  }
  expect(aligned('a', 1)).toBe(frames[1])
  expect(aligned('b', 1)).toBe(frames[2])
  expect(aligned('b', 2)).toBe(frames[2])
  expect(rounds.atTime(3_500_000)).toBe(frames[3])
  expect(aligned('c', 2)).toBeUndefined()
  expect(aligned('c', 3)).toBe(frames[4])
  // Only remote screen active at step 0; both a and static-extended b active at steps 1 & 2; only c active at step 3
  expect(rounds.activeScreens(screens, 0, 0)).toEqual(['remote'])
  expect(rounds.activeScreens(screens, 1, 600_000)).toEqual(['a', 'b'])
  expect(rounds.activeScreens(screens, 2, 660_000)).toEqual(['a', 'b'])
  expect(rounds.activeScreens(screens, 3, 3_600_000)).toEqual(['c'])
})

it('protects both visible URLs until their canvases release them', async () => {
  vi.stubGlobal('Image', class { decode = () => Promise.resolve() })
  const revoke = vi.spyOn(URL, 'revokeObjectURL')
  const cache = new ImageCache(3)
  const load = (key: string) => cache.load(key, async () => new Blob([key]))
  try {
    const left = await load('left')
    const right = await load('right')
    cache.show(left!, right!)
    const idle = await load('idle')
    await load('next')
    expect(revoke.mock.calls).toEqual([[idle]])
    cache.show(right!)
    await load('more')
    expect(revoke.mock.calls).toEqual([[idle], [left]])
  } finally {
    cache.dispose()
    revoke.mockRestore()
  }
})
