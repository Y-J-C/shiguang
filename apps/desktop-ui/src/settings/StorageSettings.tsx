import { useEffect, useState, type FormEvent } from 'react'
import type {
  CaptureLevel, ImageRetentionDays, LocalApi, PrivacyAppRule, PrivacyPolicy, PrivacyPolicyUpdate,
  PurgePreview, PurgeResult, PurgeScope, StoragePolicyUpdate, StorageStats,
} from '../api/contracts'
import { describeError } from '../api/httpClient'

const privacyLevels: { value: CaptureLevel; label: string }[] = [
  { value: 'deny', label: '不记录' },
  { value: 'usage', label: '只记在用' },
  { value: 'title', label: '记标题' },
  { value: 'content', label: '记内容' },
]

const retentionChoices: { value: ImageRetentionDays; label: string }[] = [
  { value: 0, label: '不保存原图' },
  { value: 3, label: '3 天' },
  { value: 7, label: '7 天（默认）' },
  { value: 30, label: '30 天' },
]

const capacityChoices = [
  { value: 2048, label: '2 GB' },
  { value: 5120, label: '5 GB' },
  { value: 10240, label: '10 GB（默认）' },
  { value: 20480, label: '20 GB' },
  { value: 51200, label: '50 GB' },
]

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0 MB'
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(1)} GB`
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MB`
  return `${Math.max(1, Math.round(value / 1024))} KB`
}

function messageOf(failure: unknown): string {
  if (typeof failure === 'string') return failure
  if (failure instanceof Error) return failure.message
  return '更改保存位置失败'
}

export function StorageSettings({
  api,
  native,
  dataDir,
  dataDirFromEnv,
  onChangeDataDir,
  onOpenAssistant,
  onPurgeComplete,
}: {
  api: LocalApi
  native: boolean
  dataDir: string
  dataDirFromEnv: boolean
  onChangeDataDir: (path: string, migrate: boolean) => Promise<string>
  onOpenAssistant: () => void
  onPurgeComplete?: () => void
}) {
  const [open, setOpen] = useState(false)
  const [path, setPath] = useState('')
  const [mode, setMode] = useState<'move' | 'start'>('move')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const current = dataDir || (native ? '状态不可用' : '仅桌面端支持')
  const locked = !native || dataDirFromEnv
  const [policy, setPolicy] = useState<PrivacyPolicy>()
  const [privacyLoading, setPrivacyLoading] = useState(true)
  const [privacyBusy, setPrivacyBusy] = useState(false)
  const [privacyError, setPrivacyError] = useState('')
  const [rulesOpen, setRulesOpen] = useState(false)
  const [keywordsOpen, setKeywordsOpen] = useState(false)
  const [appDraft, setAppDraft] = useState('')
  const [appLevel, setAppLevel] = useState<CaptureLevel>('usage')
  const [termDraft, setTermDraft] = useState('')
  const [storage, setStorage] = useState<StorageStats>()
  const [storageLoading, setStorageLoading] = useState(true)
  const [storageBusy, setStorageBusy] = useState(false)
  const [storageError, setStorageError] = useState('')
  const [purgePreview, setPurgePreview] = useState<{ scope: PurgeScope; data: PurgePreview }>()
  const [purgeResult, setPurgeResult] = useState<PurgeResult>()
  const [purgeBusy, setPurgeBusy] = useState(false)
  const [purgeError, setPurgeError] = useState('')

  useEffect(() => {
    let mounted = true
    if (typeof api.privacyPolicy !== 'function') {
      setPrivacyLoading(false)
      return
    }
    setPrivacyLoading(true)
    api.privacyPolicy().then(result => {
      if (mounted) {
        setPolicy(result)
        setPrivacyError('')
      }
    }).catch(failure => {
      if (mounted) setPrivacyError(describeError(failure))
    }).finally(() => {
      if (mounted) setPrivacyLoading(false)
    })
    return () => { mounted = false }
  }, [api])

  useEffect(() => {
    let mounted = true
    if (typeof api.storagePolicy !== 'function') {
      setStorageLoading(false)
      return
    }
    setStorageLoading(true)
    api.storagePolicy().then(result => {
      if (mounted) {
        setStorage(result)
        setStorageError('')
      }
    }).catch(failure => {
      if (mounted) setStorageError(describeError(failure))
    }).finally(() => {
      if (mounted) setStorageLoading(false)
    })
    return () => { mounted = false }
  }, [api])

  async function updatePrivacy(patch: PrivacyPolicyUpdate) {
    if (privacyBusy) return
    setPrivacyBusy(true)
    setPrivacyError('')
    try {
      setPolicy(await api.setPrivacyPolicy(patch))
    } catch (failure) {
      setPrivacyError(describeError(failure))
    } finally {
      setPrivacyBusy(false)
    }
  }

  function changeRules(rules: PrivacyAppRule[]) {
    return updatePrivacy({ app_rules: rules })
  }

  function addRule() {
    const candidate = appDraft.trim()
    if (!candidate || !policy) return
    const normalized = candidate.toLowerCase().endsWith('.exe') ? candidate : `${candidate}.exe`
    const remaining = policy.app_rules.filter(rule => rule.match.toLowerCase() !== normalized.toLowerCase())
    setAppDraft('')
    void changeRules([...remaining, { match: normalized, level: appLevel }])
  }

  function changeRuleLevel(rule: PrivacyAppRule, level: CaptureLevel) {
    if (!policy) return
    void changeRules(policy.app_rules.map(item => item.match === rule.match ? { ...item, level } : item))
  }

  function removeRule(rule: PrivacyAppRule) {
    if (!policy) return
    void changeRules(policy.app_rules.filter(item => item.match !== rule.match))
  }

  async function addTerm() {
    const candidate = termDraft.trim()
    if (!candidate || privacyBusy) return
    setPrivacyBusy(true)
    setPrivacyError('')
    try {
      setPolicy(await api.addPrivacyTerm(candidate))
      setTermDraft('')
    } catch (failure) {
      setPrivacyError(describeError(failure))
    } finally {
      setPrivacyBusy(false)
    }
  }

  async function removeTerm(id: string) {
    if (privacyBusy) return
    setPrivacyBusy(true)
    setPrivacyError('')
    try {
      setPolicy(await api.removePrivacyTerm(id))
    } catch (failure) {
      setPrivacyError(describeError(failure))
    } finally {
      setPrivacyBusy(false)
    }
  }

  async function changeStorage(patch: StoragePolicyUpdate) {
    if (storageBusy) return
    setStorageBusy(true)
    setStorageError('')
    try {
      setStorage(await api.setStoragePolicy(patch))
    } catch (failure) {
      setStorageError(describeError(failure))
    } finally {
      setStorageBusy(false)
    }
  }

  function localTimezone(): string | undefined {
    try {
      const zone = Intl.DateTimeFormat().resolvedOptions().timeZone
      return zone || undefined
    } catch {
      return undefined
    }
  }

  async function previewPurge(scope: PurgeScope) {
    if (purgeBusy || typeof api.purgePreview !== 'function') return
    setPurgeBusy(true)
    setPurgeError('')
    setPurgeResult(undefined)
    try {
      const timezone = localTimezone()
      const data = await api.purgePreview(timezone ? { scope, timezone } : { scope })
      setPurgePreview({ scope, data })
    } catch (failure) {
      setPurgeError(describeError(failure))
    } finally {
      setPurgeBusy(false)
    }
  }

  async function confirmPurge() {
    if (!purgePreview || purgeBusy || typeof api.purgeStorage !== 'function') return
    setPurgeBusy(true)
    setPurgeError('')
    try {
      const timezone = purgePreview.data.timezone === 'local' ? undefined : purgePreview.data.timezone
      const result = await api.purgeStorage({
        scope: purgePreview.scope,
        timezone,
        cutoff_ms: purgePreview.data.cutoff_ms,
      })
      setPurgePreview(undefined)
      setPurgeResult(result)
      try {
        if (typeof api.storagePolicy === 'function') {
          setStorage(await api.storagePolicy())
        }
        if (typeof api.privacyPolicy === 'function') {
          setPolicy(await api.privacyPolicy())
        }
      } catch (failure) {
        setPurgeError(describeError(failure))
      } finally {
        onPurgeComplete?.()
      }
    } catch (failure) {
      setPurgeError(describeError(failure))
    } finally {
      setPurgeBusy(false)
    }
  }

  function openEditor() {
    if (locked) return
    setOpen(true)
    setError('')
    setSuccess('')
    setPath('')
    setMode('move')
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const target = path.trim()
    if (!target) {
      setError('请输入新的保存位置')
      return
    }
    setBusy(true)
    setError('')
    setSuccess('')
    try {
      const summary = await onChangeDataDir(target, mode === 'move')
      setOpen(false)
      setSuccess(summary)
    } catch (failure) {
      setError(messageOf(failure))
    } finally {
      setBusy(false)
    }
  }

  return <div className="settings-tab" role="tabpanel" aria-label="隐私与存储">
    <section className="settings-group" aria-labelledby="local-storage-title">
      <h2 id="local-storage-title" className="settings-group-title">本机存储</h2>
      <div className="settings-card">
        <div className="setting-row storage-row">
          <div className="setting-copy">
            <div className="setting-row-title">保存位置</div>
            <div className="setting-row-description path-value">{current}</div>
          </div>
          <button type="button" disabled={locked} onClick={openEditor}>更改</button>
        </div>
      </div>
      {dataDirFromEnv && (
        <p className="settings-inline-note" role="status">
          当前目录由环境变量 SHIGUANG_DATA_DIR 指定，环境变量覆盖期间不可在界面修改目录。
        </p>
      )}
      {open && (
        <form className="storage-editor" role="dialog" aria-label="更改保存位置" onSubmit={submit}>
          <div className="storage-editor-heading">
            <h3>更改保存位置</h3>
            <button type="button" className="link-button" disabled={busy} onClick={() => setOpen(false)}>取消</button>
          </div>
          <div className="storage-current">
            <span>当前位置</span>
            <code>{current}</code>
          </div>
          <label className="field-label" htmlFor="shiguang-new-data-dir">新位置</label>
          <input
            id="shiguang-new-data-dir"
            aria-label="新位置"
            placeholder="例如 E:\ShiguangData"
            value={path}
            disabled={busy}
            onChange={event => setPath(event.target.value)}
          />
          <fieldset className="storage-choice">
            <legend>更改方式</legend>
            <label className={`choice-row ${mode === 'move' ? 'selected' : ''}`}>
              <input type="radio" name="storage-mode" aria-label="移动已有记录" checked={mode === 'move'} disabled={busy}
                onChange={() => setMode('move')} />
              <span>
                <strong>移动已有记录</strong>
                <span>完成后将清理原位置中的已迁移文件。</span>
              </span>
            </label>
            <label className={`choice-row ${mode === 'start' ? 'selected' : ''}`}>
              <input type="radio" name="storage-mode" aria-label="仅在新位置开始记录" checked={mode === 'start'} disabled={busy}
                onChange={() => setMode('start')} />
              <span>
                <strong>仅在新位置开始记录</strong>
                <span>已有记录保留在原位置。</span>
              </span>
            </label>
          </fieldset>
          <p className="settings-inline-note">更改位置期间，拾光会暂时停止记录。</p>
          {error && <p className="settings-inline-error" role="alert">{error}</p>}
          <div className="storage-actions">
            <button type="button" disabled={busy} onClick={() => setOpen(false)}>取消</button>
            <button type="submit" className="primary" disabled={busy || !path.trim()}>
              {busy ? '正在更改…' : mode === 'move' ? '确认移动' : '确认更改'}
            </button>
          </div>
        </form>
      )}
      {success && <p className="settings-success" role="status">{success}</p>}
      <p className="settings-inline-note">屏幕记录和识别出的文字保存在这台电脑上。</p>
    </section>

    <section className="settings-group" aria-labelledby="media-retention-title">
      <h2 id="media-retention-title" className="settings-group-title">原图留存与空间</h2>
      <div className="settings-card">
        <div className="setting-row storage-usage-row">
          <div className="setting-copy">
            <div className="setting-row-title">
              {storage
                ? `已用 ${formatBytes(storage.total_bytes)} / 上限 ${formatBytes(storage.max_bytes)}`
                : storageLoading ? '正在读取空间占用…' : '空间信息暂不可用'}
            </div>
            {storage && <div className="setting-row-description">
              原图 {formatBytes(storage.originals_bytes)} · 数据库 {formatBytes(storage.database_bytes)} · 可访问原图 {storage.available_originals} 张
            </div>}
          </div>
        </div>
        {storage && <div className="storage-usage-bar" role="progressbar" aria-label="空间占用"
          aria-valuemin={0} aria-valuemax={100}
          aria-valuenow={Math.min(100, Math.round((storage.total_bytes / Math.max(1, storage.max_bytes)) * 100))}>
          <span style={{ width: `${Math.min(100, (storage.total_bytes / Math.max(1, storage.max_bytes)) * 100)}%` }} />
        </div>}
        <div className="setting-row">
          <div className="setting-copy">
            <label className="setting-row-title" htmlFor="shiguang-image-retention">原图保留时长</label>
            <div className="setting-row-description">到期后自动清理原图，文字记录与搜索继续保留。</div>
          </div>
          <select id="shiguang-image-retention" aria-label="原图保留时长"
            value={storage?.image_retention_days ?? 7} disabled={!storage || storageBusy}
            onChange={event => void changeStorage({
              image_retention_days: Number(event.target.value) as ImageRetentionDays,
            })}>
            {retentionChoices.map(choice =>
              <option key={choice.value} value={choice.value}>{choice.label}</option>)}
          </select>
        </div>
        <div className="setting-row">
          <div className="setting-copy">
            <label className="setting-row-title" htmlFor="shiguang-media-capacity">空间上限</label>
            <div className="setting-row-description">原图与数据库共用本机空间，超过上限时从最旧原图开始清理。</div>
          </div>
          <select id="shiguang-media-capacity" aria-label="空间上限"
            value={storage?.max_media_mb ?? 10240} disabled={!storage || storageBusy}
            onChange={event => void changeStorage({
              max_media_mb: Number(event.target.value),
            })}>
            {capacityChoices.map(choice =>
              <option key={choice.value} value={choice.value}>{choice.label}</option>)}
          </select>
        </div>
      </div>
      {storage?.image_retention_days === 0 &&
        <p className="settings-inline-note" role="status">将自动清理已有原图，文字记录与搜索不受影响。</p>}
      {storage && !storage.encryption_available &&
        <p className="settings-inline-note settings-inline-warning" role="status">
          当前无法使用原图加密，新截图不会保存，文字记录与搜索不受影响。
        </p>}
      {storageError && <p className="settings-inline-error" role="alert">{storageError}</p>}
    </section>

    <section className="settings-group" aria-labelledby="cleanup-records-title">
      <h2 id="cleanup-records-title" className="settings-group-title">清理记录</h2>
      <div className="settings-card">
        <div className="setting-row">
          <div className="setting-copy">
            <div className="setting-row-title">清理最近 1 小时</div>
            <div className="setting-row-description">删除最近 60 分钟内的记录、文字和关联媒体，保留助手授权与更早记录。</div>
          </div>
          <button type="button" disabled={purgeBusy}
            onClick={() => void previewPurge('last_hour')}>清理最近 1 小时</button>
        </div>
        <div className="setting-row">
          <div className="setting-copy">
            <div className="setting-row-title">清理今天</div>
            <div className="setting-row-description">删除今天本地零点以来的记录与媒体，保留助手授权与昨天及更早记录。</div>
          </div>
          <button type="button" disabled={purgeBusy}
            onClick={() => void previewPurge('today')}>清理今天</button>
        </div>
        <div className="setting-row">
          <div className="setting-copy">
            <div className="setting-row-title">一键清空全部数据</div>
            <div className="setting-row-description">清空全部活动、媒体、索引、审计，并吊销所有 AI 助手授权。</div>
          </div>
          <button type="button" disabled={purgeBusy}
            onClick={() => void previewPurge('all')}>一键清空全部数据</button>
        </div>
      </div>
      {purgePreview && <div className="storage-editor storage-purge-confirm"
        role="dialog" aria-label="确认清理记录">
        <div className="storage-editor-heading">
          <h3>
            {purgePreview.scope === 'all' ? '确认清空全部数据？'
              : purgePreview.scope === 'today' ? '确认清理今天？' : '确认清理最近 1 小时？'}
          </h3>
          <button type="button" className="link-button" disabled={purgeBusy}
            onClick={() => setPurgePreview(undefined)}>取消</button>
        </div>
        <p>
          预计删除 {purgePreview.data.observations} 条记录、{purgePreview.data.media_files} 个媒体文件
          {' '}与 {purgePreview.data.thumbnail_files} 个缩略图，预计释放 {formatBytes(purgePreview.data.estimated_bytes)}。
        </p>
        {purgePreview.data.boundary_records > 0 && <p className="settings-inline-note">
          其中 {purgePreview.data.boundary_records} 条跨边界记录会保守地一并清理。
        </p>}
        {purgePreview.scope === 'all'
          ? <p className="settings-inline-warning" role="status">
            同时吊销所有 AI 助手授权并停止记录，已发给助手的外部内容无法追回
          </p>
          : <p className="settings-inline-note">{purgePreview.data.authorization_impact}</p>}
        <div className="storage-actions">
          <button type="button" disabled={purgeBusy}
            onClick={() => setPurgePreview(undefined)}>取消</button>
          <button type="button" className="primary" disabled={purgeBusy}
            onClick={() => void confirmPurge()}>
            {purgeBusy ? '正在清理…'
              : purgePreview.scope === 'all' ? '确认清空全部数据' : '确认清理'}
          </button>
        </div>
      </div>}
      {purgeResult && (() => {
        const verification = purgeResult.verification
        const observationCount = verification?.observations ?? purgeResult.observations ?? 0
        const mediaCount = verification?.media_files ?? purgeResult.media_files ?? 0
        const agentCount = verification?.active_agents ?? purgeResult.active_agents ?? 0
        if (purgeResult.scope === 'all') {
          const verifiedEmpty = verification?.verified_empty ?? purgeResult.verified_empty
          return verifiedEmpty
            ? <p className="settings-success" role="status">
              已清空：0 条记录 · 0 个媒体文件 · 0 个有效授权
            </p>
            : <p className="settings-inline-warning" role="alert">
              部分内容待清理：{observationCount} 条记录 · {mediaCount} 个媒体文件 · {agentCount} 个有效授权
            </p>
        }
        if (purgeResult.partial) {
          return <p className="settings-inline-warning" role="alert">
            部分内容待清理：{purgeResult.observations_deleted ?? 0} 条记录已删除，仍有文件待清理。
          </p>
        }
        return <p className="settings-success" role="status">
          已清理 {purgeResult.observations_deleted ?? 0} 条记录 · {purgeResult.media_files_deleted ?? 0} 个媒体文件
        </p>
      })()}
      {purgeError && <p className="settings-inline-error" role="alert">{purgeError}</p>}
    </section>

    <section className="settings-group" aria-labelledby="privacy-rules-title">
      <h2 id="privacy-rules-title" className="settings-group-title">隐私保护</h2>
      {(() => {
        const defaultLevel: CaptureLevel = policy?.default_level ?? 'content'
        const passwordLevel: CaptureLevel = policy?.use_default_rules === false
          ? defaultLevel : (policy?.password_manager_level ?? 'deny')
        const chatLevel: CaptureLevel = policy?.use_default_rules === false
          ? defaultLevel : (policy?.chat_app_level ?? 'usage')
        const protectPrivate = policy?.protect_private_windows ?? true
        const levelText = (level: CaptureLevel) =>
          privacyLevels.find(item => item.value === level)?.label ?? level
        const isDefaultPolicy = defaultLevel === 'content'
          && passwordLevel === 'deny' && chatLevel === 'usage' && protectPrivate
        const rulesSummary = policy && policy.app_rules.length > 0
          ? `${policy.app_rules.length} 个自定义`
          : isDefaultPolicy ? '已启用默认保护' : `普通:${levelText(defaultLevel)} · 聊天:${levelText(chatLevel)}`
        return <div className="settings-card">
          <button type="button" className="setting-row settings-nav-row" aria-expanded={rulesOpen}
            onClick={() => setRulesOpen(open => !open)}>
            <span className="setting-row-title">应用记录规则</span>
            <span className="setting-row-action">
              {rulesSummary}
              <span aria-hidden="true">{rulesOpen ? ' ﹀' : ' ›'}</span>
            </span>
          </button>
          {rulesOpen && <div className="settings-subpanel privacy-panel">
            <div className="privacy-level-legend">
              <span><strong>不记录</strong> 完全跳过</span>
              <span><strong>只记在用</strong> 仅记应用与时长</span>
              <span><strong>记标题</strong> 加记窗口标题</span>
              <span><strong>记内容</strong> 截屏 + OCR，供时间线和 AI 助手读取</span>
            </div>
            <div className="privacy-default-list">
              <div className="privacy-default-row">
                <div className="privacy-category-copy">
                  <span className="privacy-category-title">普通应用（默认）</span>
                  <span className="privacy-category-desc">未单独指定的其他应用</span>
                </div>
                <select aria-label="普通应用默认记录方式" value={defaultLevel} disabled={!policy || privacyBusy}
                  onChange={event => void updatePrivacy({ default_level: event.target.value as CaptureLevel })}>
                  {privacyLevels.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </div>
              <div className="privacy-default-row">
                <div className="privacy-category-copy">
                  <span className="privacy-category-title">聊天应用</span>
                  <span className="privacy-category-desc">微信、QQ、飞书、钉钉、Telegram、Discord、Slack 等</span>
                </div>
                <select aria-label="聊天应用记录方式" value={chatLevel} disabled={!policy || privacyBusy}
                  onChange={event => void updatePrivacy({
                    use_default_rules: true,
                    chat_app_level: event.target.value as CaptureLevel,
                  })}>
                  {privacyLevels.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </div>
              <div className="privacy-default-row">
                <div className="privacy-category-copy">
                  <span className="privacy-category-title">密码管理器</span>
                  <span className="privacy-category-desc">1Password、Bitwarden、KeePass 等</span>
                </div>
                <select aria-label="密码管理器记录方式" value={passwordLevel} disabled={!policy || privacyBusy}
                  onChange={event => void updatePrivacy({
                    use_default_rules: true,
                    password_manager_level: event.target.value as CaptureLevel,
                  })}>
                  {privacyLevels.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </div>
              <div className="privacy-default-row">
                <div className="privacy-category-copy">
                  <span className="privacy-category-title">隐私浏览、银行与支付窗口</span>
                  <span className="privacy-category-desc">标题含无痕、密码、验证码、银行、支付的窗口</span>
                </div>
                <select aria-label="隐私与支付窗口记录方式" value={protectPrivate ? 'deny' : 'normal'}
                  disabled={!policy || privacyBusy}
                  onChange={event => void updatePrivacy({
                    protect_private_windows: event.target.value === 'deny',
                  })}>
                  <option value="deny">不记录（自动跳过）</option>
                  <option value="normal">按应用规则记录</option>
                </select>
              </div>
            </div>
            <div className="privacy-custom-header">单独指定应用（优先于上方分类规则）</div>
            {policy && policy.app_rules.length > 0 && <ul className="privacy-rule-list">
              {policy.app_rules.map(rule => <li key={rule.match} className="privacy-rule-row">
                <span className="privacy-rule-name">{rule.match}</span>
                <select aria-label={`${rule.match} 的记录方式`} value={rule.level} disabled={privacyBusy}
                  onChange={event => changeRuleLevel(rule, event.target.value as CaptureLevel)}>
                  {privacyLevels.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
                <button type="button" aria-label={`移除 ${rule.match}`} disabled={privacyBusy}
                  onClick={() => removeRule(rule)}>×</button>
              </li>)}
            </ul>}
            <form className="excluded-add" onSubmit={event => { event.preventDefault(); addRule() }}>
              <input aria-label="自定义应用名称" placeholder="例如 WeChat.exe" value={appDraft}
                disabled={privacyBusy} onChange={event => setAppDraft(event.target.value)} />
              <select aria-label="自定义应用的记录方式" value={appLevel} disabled={privacyBusy}
                onChange={event => setAppLevel(event.target.value as CaptureLevel)}>
                {privacyLevels.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
              </select>
              <button type="submit" disabled={privacyBusy || !appDraft.trim()}>＋ 添加应用</button>
            </form>
          </div>}
        </div>
      })()}
      <div className="settings-card">
        <button type="button" className="setting-row settings-nav-row" aria-expanded={keywordsOpen}
          onClick={() => setKeywordsOpen(open => !open)}>
          <span className="setting-row-title">个人敏感词保护</span>
          <span className="setting-row-action">
            {policy ? `${policy.personal_terms_count} 个` : privacyLoading ? '正在读取…' : '0 个'}
            <span aria-hidden="true">{keywordsOpen ? ' ﹀' : ' ›'}</span>
          </span>
        </button>
        {keywordsOpen && <div className="settings-subpanel privacy-panel">
          <p className="settings-inline-note">仅加密保存在本机，入库前自动替换为 [自定义]，不可还原。</p>
          {policy && policy.personal_terms.length > 0 && <ul className="privacy-term-list">
            {policy.personal_terms.map(term => <li key={term.id} className="privacy-term-row">
              <span>{term.summary}</span>
              <button type="button" aria-label={`移除敏感词 ${term.summary}`} disabled={privacyBusy}
                onClick={() => void removeTerm(term.id)}>移除</button>
            </li>)}
          </ul>}
          <form className="excluded-add" onSubmit={event => { event.preventDefault(); void addTerm() }}>
            <input aria-label="个人敏感词" placeholder="例如自己的学号或常用代号" value={termDraft}
              disabled={privacyBusy} onChange={event => setTermDraft(event.target.value)} />
            <button type="submit" disabled={privacyBusy || !termDraft.trim()}>添加</button>
          </form>
        </div>}
      </div>
      {privacyError && <p className="settings-inline-error" role="alert">{privacyError}</p>}
    </section>

    <section className="settings-group" aria-label="相关设置">
      <div className="settings-card">
        <button type="button" className="setting-row settings-nav-row" onClick={onOpenAssistant}>
          <span className="setting-row-title">AI 助手的读取权限</span>
          <span className="setting-row-action">前往管理 ›</span>
        </button>
      </div>
    </section>
  </div>
}
