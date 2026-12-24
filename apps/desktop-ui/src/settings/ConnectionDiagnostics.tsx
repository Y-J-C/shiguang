import { useState } from 'react'
import type { LocalApi, McpDiagnoseResult } from '../api/contracts'
import { describeError } from '../api/httpClient'

export function ConnectionDiagnostics({
  api,
  url,
  agentId,
  beforeRun,
  disabled = false,
}: {
  api?: LocalApi
  url?: string
  agentId?: string
  beforeRun?: () => void | Promise<void>
  disabled?: boolean
}) {
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<McpDiagnoseResult>()
  const [error, setError] = useState('')
  const available = typeof api?.diagnoseMcp === 'function'

  async function run() {
    if (!available || busy || disabled) return
    setBusy(true)
    setError('')
    setResult(undefined)
    try {
      await beforeRun?.()
      const input: { url?: string; agent_id?: string } = {}
      if (url) input.url = url
      if (agentId) input.agent_id = agentId
      setResult(await api!.diagnoseMcp(input))
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setBusy(false)
    }
  }

  return <div className="connection-diagnostics">
    <button type="button" disabled={!available || busy || disabled} onClick={() => void run()}>
      {busy ? '正在检测…' : '检测连接'}
    </button>
    {error && <p className="settings-inline-error" role="alert">{error}</p>}
    {result && <div className="diagnostics-result" role="status">
      <p className={result.ok ? 'settings-success' : 'settings-inline-error'}>{result.conclusion}</p>
      <ul className="diagnostics-steps">
        {result.steps.map(step => <li key={step.id} className={`diagnostic-step step-${step.status}`}>
          <span className="diagnostic-status" aria-hidden="true">
            {step.status === 'ok' ? '✓' : step.status === 'failed' ? '✕' : '—'}
          </span>
          <span><strong>{step.label}</strong> · {step.detail}</span>
        </li>)}
      </ul>
    </div>}
  </div>
}
