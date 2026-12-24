import { useState, type FormEvent } from 'react'
import type { Frame, LocalApi, Page, SearchHit, SearchQuery } from './api/contracts'
import { describeError } from './api/httpClient'
import { clock, localDate, midnight, shiftDate } from './dates'

const sources = { app: '应用', title: '窗口标题', uia: 'UIA', ocr: 'OCR' }

export function Search({ api, jump }: { api: LocalApi; jump: (frame: Frame) => void }) {
  const [request, setRequest] = useState<SearchQuery>()
  const [page, setPage] = useState<Page<SearchHit>>({ items: [], next_cursor: null })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function run(filters: SearchQuery, append = false) {
    setBusy(true)
    setError('')
    if (!append) {
      setRequest(filters)
      setPage({ items: [], next_cursor: null })
    }
    try {
      const result = await api.search(filters)
      setPage(previous => ({ items: append ? [...previous.items, ...result.items] : result.items, next_cursor: result.next_cursor }))
    } catch (failure) {
      setError(describeError(failure))
    } finally {
      setBusy(false)
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const query = String(fields.get('query')).trim()
    const start = String(fields.get('start'))
    const end = String(fields.get('end'))
    if (!query) { setError('请输入搜索关键词'); return }
    if (start && end && start > end) { setError('起始日期不能晚于结束日期'); return }
    void run({
      query, app_name: String(fields.get('app')).trim() || undefined,
      start_ms: start ? midnight(start) : undefined,
      end_ms: end ? midnight(shiftDate(end, 1)) : undefined,
    })
  }

  return <section className="panel view-stack">
    <form className="view-stack" onSubmit={submit}>
      <label>关键词<input name="query" placeholder="应用、窗口标题或屏幕文字" required /></label>
      <div className="toolbar">
        <label>应用名<input name="app" placeholder="不限应用" /></label>
        <label>起始日期<input name="start" type="date" /></label>
        <label>结束日期<input name="end" type="date" /></label>
        <button className="primary" disabled={busy}>搜索</button>
      </div>
    </form>
    {error && <p role="alert">{error}</p>}
    {busy && <p role="status">正在搜索本地索引…</p>}
    {request && !busy && !error && page.items.length === 0 && <p>没有命中的记录。</p>}
    {page.items.map(hit => {
      const mediaNotice = hit.frame.media_state === 'expired'
        ? '原图已自动清理，文字记录仍可查看'
        : hit.frame.media_state === 'unavailable'
          ? '当前无法读取原图，文字记录仍可查看'
          : hit.frame.capture_level === 'usage'
            ? '只记在用 · 未保存截图和正文'
            : hit.frame.capture_level === 'title'
              ? '仅记录标题 · 未保存截图和正文'
              : hit.frame.media_state === 'not_saved'
                ? '这条记录只保存了文字'
                : hit.frame.media_state === 'purged'
                  ? '原图已清理，文字记录仍可查看'
                  : ''
      return <button className="search-hit" key={hit.frame.id} onClick={() => jump(hit.frame)}>
      <span className="panel-heading"><strong>{hit.frame.app_name ?? '未知前台'} · {hit.frame.window_title ?? '无窗口标题'}</strong>
        <span className="badge">{sources[hit.source]}</span></span>
      {mediaNotice && <span className="muted">{mediaNotice}</span>}
      <span className="snippet">{hit.snippet}</span>
      <span className="muted">{localDate(new Date(hit.frame.start_ms))} {clock(hit.frame.start_ms)} · 在时间线中查看</span>
    </button>
    })}
    {!!page.next_cursor && request && <button disabled={busy} onClick={() => void run({ ...request, cursor: page.next_cursor! }, true)}>加载更多</button>}
  </section>
}
