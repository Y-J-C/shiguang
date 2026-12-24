import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync } from 'node:fs'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { expect, it } from 'vitest'
import { createLocalApi } from '../src/api/httpClient'

it('connects the real engine to the desktop client through a synthetic loopback dataset', async () => {
  const root = fileURLToPath(new URL('../../../', import.meta.url))
  const executable = process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python'
  const localPython = ['../../../.venv/', '../../../engine/.venv/']
    .map(directory => fileURLToPath(new URL(directory + executable, import.meta.url)))
    .find(candidate => existsSync(candidate))
  const python = process.env.SHIGUANG_TEST_PYTHON ?? localPython ?? 'python'
  const child = spawn(python, ['-B', 'engine/tests/desktop_fixture.py'], { cwd: root, stdio: ['pipe', 'pipe', 'pipe'] })
  const stopped = once(child, 'close')
  const lines = createInterface({ input: child.stdout })
  let stderr = ''
  child.stderr.on('data', chunk => { stderr += String(chunk) })
  try {
    const line = await Promise.race([
      once(lines, 'line', { signal: AbortSignal.timeout(8000) }).then(([value]) => String(value)),
      stopped.then(() => { throw new Error(`Fixture exited before handshake. ${stderr}`) }),
    ])
    const api = createLocalApi(JSON.parse(line))
    expect((await api.health()).status).toBe('ready')
    const day = { date: '1970-01-01', timezone: 'UTC' }
    const timeline = await api.timeline(day)
    expect(timeline.items).toHaveLength(1)
    const { start_ms, end_ms } = timeline.items[0]
    const frames = await api.frames({ start_ms, end_ms })
    expect(frames.items).toHaveLength(1)
    const { id } = frames.items[0]
    expect(await api.frameDetail(id)).toMatchObject({ ui_text: 'Synthetic UIA', ocr_text: 'Synthetic OCR', ocr_decision: 'run' })
    const image = await api.thumbnail(id)
    expect(image.type).toBe('image/jpeg')
    expect([...new Uint8Array(await image.slice(0, 2).arrayBuffer())]).toEqual([255, 216])
    const original = await api.frameImage(id)
    expect(original.type).toBe('image/jpeg')
    expect([...new Uint8Array(await original.slice(0, 3).arrayBuffer())]).toEqual([255, 216, 255])
    expect((await api.search({ query: 'Synthetic OCR' })).items[0]).toMatchObject({ source: 'ocr', frame: { id } })
    expect(await api.mcp()).toEqual({ enabled: false, url: null })
    expect(await api.setMcp({ enabled: true })).toMatchObject({ enabled: true })
    expect((await api.mcp()).url).toMatch(/^http:\/\/127\.0\.0\.1:\d+\/mcp$/)
    expect(await api.setMcp({ enabled: false })).toEqual({ enabled: false, url: null })
  } finally {
    lines.close()
    child.stdin.end()
    const timeout = setTimeout(() => child.kill(), 3000)
    await stopped.catch(() => undefined)
    clearTimeout(timeout)
  }
}, 15000)
