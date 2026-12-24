// @vitest-environment jsdom

import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { LocalApi } from '../src/api/contracts'
import { useCaptureController } from '../src/settings/capture'

function Probe({ api }: { api: LocalApi }) {
  const controller = useCaptureController(api, true)
  return <output>{controller.state ?? 'none'}</output>
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  delete (document as unknown as { hidden?: boolean }).hidden
})

it('pauses polling while hidden and refreshes immediately when visible again', async () => {
  vi.useFakeTimers()
  let hidden = false
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    get: () => hidden,
  })
  const capture = vi.fn(async () => ({ state: 'running' as const }))
  const api = { capture } as unknown as LocalApi

  render(<Probe api={api} />)
  await act(async () => { await Promise.resolve() })
  expect(capture).toHaveBeenCalledTimes(1)
  expect(screen.getByText('running')).toBeTruthy()

  await act(async () => { await vi.advanceTimersByTimeAsync(2500) })
  expect(capture).toHaveBeenCalledTimes(2)

  hidden = true
  act(() => { document.dispatchEvent(new Event('visibilitychange')) })
  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
  expect(capture).toHaveBeenCalledTimes(2)

  hidden = false
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
    await Promise.resolve()
  })
  expect(capture).toHaveBeenCalledTimes(3)

  await act(async () => { await vi.advanceTimersByTimeAsync(2500) })
  expect(capture).toHaveBeenCalledTimes(4)
})
