import { useEffect, useState } from 'react'
import type { Agent, AgentApi, AgentPreset, AgentSettings } from '../api/contracts'
import { describeError } from '../api/httpClient'
import { AGENT_PRESETS, AGENT_SWITCHES, callTime, timeLabel } from './permissions'

type Props = { api: AgentApi; onToken: (token: string, name: string) => void }
type Result = Agent & { token?: string; cleanup_pending?: boolean }

export function AgentCards({ api, onToken }: Props) {
  const [agents, setAgents] = useState<Agent[]>([])
  const [name, setName] = useState('')
  const [adding, setAdding] = useState(false)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [custom, setCustom] = useState<string>()
  const [issued, setIssued] = useState<string>()

  useEffect(() => {
    let active = true
    api.list().then(({ agents }) => {
      if (active) setAgents(agents)
    }).catch(reason => {
      if (active) setError(describeError(reason))
    }).finally(() => {
      if (active) setBusy(false)
    })
    return () => { active = false }
  }, [api])

  async function save(run: () => Promise<Result>) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const { token, cleanup_pending, ...agent } = await run()
      setAgents(rows => rows.some(row => row.agent_id === agent.agent_id)
        ? rows.map(row => row.agent_id === agent.agent_id ? agent : row)
        : [...rows, agent])
      if (token) {
        onToken(token, agent.display_name)
        setIssued(agent.agent_id)
        setAdding(false)
        setName('')
      } else if (agent.status === 'revoked' && issued === agent.agent_id) {
        onToken('', '')
        setIssued(undefined)
      }
      if (cleanup_pending) setError('访问已吊销，系统保管库中的旧密钥未能删除。')
    } catch (reason) {
      setError(describeError(reason))
    } finally {
      setBusy(false)
    }
  }

  return <section className="settings-group" aria-label="已授权的助手">
    <h2 className="settings-group-title">已授权的助手</h2>
    {error && <p role="alert" className="settings-inline-error">{error}</p>}
    <div className="settings-card">
      {agents.filter(agent => agent.status === 'active').map(agent => {
        const id = agent.agent_id
        const legacy = id === 'legacy-default'
        const update = (patch: Partial<AgentSettings>) => save(() => api.update(id, patch))
        const last = agent.last_used_ms ? '最后访问 ' + callTime(new Date(agent.last_used_ms).toISOString()) : '尚未访问'
        const preset = custom === id ? 'custom' : agent.preset
        const hours = [1, 6, 24, 168, 720, 8760]
        if (!hours.includes(agent.window_hours)) hours.push(agent.window_hours)
        return <details key={id}>
          <summary className="setting-row settings-nav-row">
            <span className="setting-copy">
              <strong className="setting-row-title">{agent.display_name}{legacy && '（兼容）'}</strong>
              <span className="setting-row-description">{timeLabel(agent.window_hours)} · {AGENT_PRESETS[agent.preset]} · {last}</span>
            </span>
            <span aria-hidden="true">›</span>
          </summary>
          <div className="settings-subpanel">
            {legacy && <p className="settings-inline-note">原有连接可能由多个助手共用，建议逐个新建独立连接后吊销。</p>}
            <label className="setting-row">可读取的内容
              <select disabled={busy} value={preset} onChange={event => {
                const choice = event.target.value as AgentPreset
                setCustom(choice === 'custom' ? id : undefined)
                if (choice !== 'custom') void update({ preset: choice })
              }}>
                {Object.entries(AGENT_PRESETS).map(([value, label]) =>
                  <option key={value} value={value}>{label}{value === 'titles' && '（默认）'}</option>)}
              </select>
            </label>
            {preset === 'custom' && <>
              {(Object.keys(AGENT_SWITCHES) as (keyof typeof AGENT_SWITCHES)[]).map(key =>
                <label key={key} className="setting-row compact-row">{AGENT_SWITCHES[key]}
                  <input type="checkbox" checked={agent[key]} disabled={busy}
                    onChange={() => void update({ [key]: !agent[key] })} />
                </label>)}
              <label className="setting-row compact-row">不限制摘录行数与字数（完整正文）
                <input type="checkbox" checked={Boolean(agent.unrestricted)} disabled={busy}
                  onChange={() => void update({ unrestricted: !agent.unrestricted })} />
              </label>
              <label className="setting-row compact-row">隐藏敏感信息
                <input type="checkbox" checked={agent.redact_sensitive ?? true} disabled={busy}
                  onChange={() => void update({ redact_sensitive: !(agent.redact_sensitive ?? true) })} />
              </label>
              <label className="setting-row compact-row">启用默认隐私排除
                <input type="checkbox" checked={agent.use_default_exclusions ?? true} disabled={busy}
                  onChange={() => void update({ use_default_exclusions: !(agent.use_default_exclusions ?? true) })} />
              </label>
            </>}
            <label className="setting-row">可查看的时间
              <select disabled={busy} value={agent.window_hours}
                onChange={event => void update({ window_hours: Number(event.target.value) })}>
                {hours.map(hour => <option key={hour} value={hour}>
                  {timeLabel(hour)}{hour === 168 ? '（个人助理）' : hour === 24 ? '（默认）' : ''}
                </option>)}
              </select>
            </label>
            <details className="settings-more">
              <summary>应用范围与摘录上限</summary>
              <form key={agent.revision} onSubmit={event => {
                event.preventDefault()
                const form = new FormData(event.currentTarget)
                const apps = (key: string) => String(form.get(key)).split(/[,，]/).map(s => s.trim()).filter(Boolean)
                void update({
                  allowed_apps: apps('allowed'), excluded_apps: apps('excluded'),
                  max_excerpt_lines: Number(form.get('lines')), max_excerpt_chars: Number(form.get('chars')),
                })
              }}>
                <p className="settings-inline-note">用逗号分隔应用名。允许列表留空时允许所有未排除的应用。</p>
                <label className="setting-row">仅允许这些应用
                  <input name="allowed" defaultValue={agent.allowed_apps.join(', ')} />
                </label>
                <label className="setting-row">不分享的应用
                  <input name="excluded" defaultValue={agent.excluded_apps.join(', ')} />
                </label>
                <label className="setting-row">每次最多摘录行数
                  <input name="lines" type="number" min={1} max={agent.unrestricted ? 2000 : 3} required defaultValue={agent.max_excerpt_lines} />
                </label>
                <label className="setting-row">每次最多摘录字符数
                  <input name="chars" type="number" min={1} max={agent.unrestricted ? 100000 : 600} required defaultValue={agent.max_excerpt_chars} />
                </label>
                <button type="submit" disabled={busy}>保存范围与上限</button>
              </form>
            </details>
            <div className="token-actions">
              <button type="button" disabled={busy} onClick={() => void save(() => api.rotate(id))}>重置此助手密钥</button>
              <button type="button" disabled={busy} onClick={() => void save(() => api.revoke(id))}>吊销访问</button>
            </div>
          </div>
        </details>
      })}
      {adding ? <form className="settings-subpanel" onSubmit={event => {
        event.preventDefault()
        void save(() => api.create({ display_name: name.trim(), preset: 'titles', window_hours: 24 }))
      }}>
        <div className="excluded-add">
          <input aria-label="助手名称" autoFocus maxLength={128} value={name} placeholder="例如 Muse"
            onChange={event => setName(event.target.value)} />
          <button type="submit" disabled={busy || !name.trim()}>创建助手</button>
          <button type="button" disabled={busy} onClick={() => setAdding(false)}>取消</button>
        </div>
        <p className="settings-inline-note">默认仅分享最近 24 小时的概览与标题。</p>
      </form> : <button type="button" className="setting-row settings-nav-row" disabled={busy}
        onClick={() => setAdding(true)}>＋ 添加助手</button>}
    </div>
  </section>
}
