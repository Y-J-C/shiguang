import { useEffect, useState } from 'react'
import type { LocalApi } from './api/contracts'
import {
  detectLocalAssistants,
  installLocalAssistant,
  type LocalAssistantDetection,
} from './api/runtimeBridge'
import type { CaptureController } from './settings/capture'

const steps = [
  { id: 1, label: '了解拾光' },
  { id: 2, label: '连接助手' },
  { id: 3, label: '试着问一句' },
] as const

export function Onboarding({
  api,
  capture,
  native,
  onSkip,
  onComplete,
  onOpenAssistant,
}: {
  api: LocalApi
  capture: CaptureController
  native: boolean
  onSkip: () => void
  onComplete: () => void
  onOpenAssistant: () => void
}) {
  const [step, setStep] = useState<1 | 2 | 3>(1)
  const [assistants, setAssistants] = useState<LocalAssistantDetection[]>([])
  const [detectError, setDetectError] = useState('')
  const [busyClient, setBusyClient] = useState<string>()
  const [connectState, setConnectState] = useState<{ ok: boolean; message: string }>()

  useEffect(() => {
    if (step !== 2 || !native) return
    let active = true
    void detectLocalAssistants().then(list => {
      if (active) setAssistants(list)
    }).catch(failure => {
      if (active) {
        setDetectError(typeof failure === 'string' ? failure : failure instanceof Error ? failure.message : '无法检测本机助手')
      }
    })
    return () => {
      active = false
    }
  }, [step, native])

  async function startCapture() {
    if (capture.busy) return
    if (capture.state !== 'running') await capture.toggle()
    setStep(2)
  }

  async function connectLocal(detection: LocalAssistantDetection) {
    if (busyClient || !api.agents) return
    setBusyClient(detection.clientType)
    setConnectState(undefined)
    let createdId: string | undefined
    try {
      const created = await api.agents.create({
        display_name: detection.displayName,
        client_type: detection.clientType,
        preset: 'titles',
        window_hours: 24,
      })
      createdId = created.agent_id
      await installLocalAssistant(detection.clientType, created.agent_id)
      setAssistants(rows => rows.map(row => row.clientType === detection.clientType
        ? { ...row, status: 'configured', agentId: created.agent_id } : row))
      setConnectState({ ok: true, message: '已接入，打开助手直接问「我刚才在干嘛」即可' })
    } catch (failure) {
      if (createdId) {
        try {
          await api.agents.revoke(createdId)
        } catch {
          // 接入失败时尽力回收刚创建的授权
        }
      }
      setConnectState({
        ok: false,
        message: typeof failure === 'string' ? failure : failure instanceof Error ? failure.message : '接入失败',
      })
    } finally {
      setBusyClient(undefined)
    }
  }

  const running = capture.state === 'running'

  return <div className="onboarding-overlay">
    <div className="onboarding-card" role="dialog" aria-modal="true" aria-label="首次使用引导">
      <div className="onboarding-head">
        <h2>欢迎使用拾光</h2>
        <button type="button" className="link-button" onClick={onSkip}>跳过</button>
      </div>
      <ol className="onboarding-steps">
        {steps.map(item => <li key={item.id} className={item.id === step ? 'active' : ''}>
          {item.id}. {item.label}
        </li>)}
      </ol>

      {step === 1 && <div className="onboarding-body">
        <p className="onboarding-note">拾光帮你记住刚才在电脑上做了什么，数据始终掌握在你自己手里。</p>
        <ul>
          <li>截屏、识别文字与索引默认保存在这台电脑上。</li>
          <li>密码管理器等敏感应用默认不记录。</li>
          <li>原图 7 天后自动清理，文字记录仍可查看。</li>
        </ul>
        {capture.error && <p className="settings-inline-error" role="alert">{capture.error}</p>}
        <div className="onboarding-actions">
          {running
            ? <button type="button" className="primary" onClick={() => setStep(2)}>下一步</button>
            : <button type="button" className="primary"
              disabled={capture.busy || capture.state === undefined || capture.state === 'draining'}
              onClick={() => void startCapture()}>{capture.busy ? '正在开启…' : '开始记录'}</button>}
        </div>
      </div>}

      {step === 2 && <div className="onboarding-body">
        <p className="onboarding-note">默认授予「最近 24 小时」的概览与窗口标题权限，之后可随时在设置中调整或收回。</p>
        {native && <>
          {detectError && <p className="settings-inline-error" role="alert">{detectError}</p>}
          {assistants.filter(item => item.status === 'detected' || item.status === 'configured').map(detection =>
            <div className="local-assistant-card" key={detection.clientType}>
              <div className="setting-copy">
                <strong className="setting-row-title">{detection.displayName}</strong>
                <span className="setting-row-description">
                  {detection.status === 'configured' ? '已接入' : '已发现，可一键接入'}
                </span>
              </div>
              {detection.status === 'detected' && <button type="button" className="primary"
                disabled={Boolean(busyClient) || !api.agents}
                onClick={() => void connectLocal(detection)}>
                {busyClient === detection.clientType ? '接入中…' : '一键接入'}
              </button>}
            </div>)}
          {!detectError && assistants.length === 0 &&
            <p className="onboarding-note">未检测到本机助手，可以稍后在设置里手工配置。</p>}
        </>}
        {!native && <p className="onboarding-note">桌面端可自动检测本机助手；当前浏览器预览模式请前往 AI 助手设置手工配置。</p>}
        {connectState && <p className={connectState.ok ? 'settings-success' : 'settings-inline-error'}
          role={connectState.ok ? 'status' : 'alert'}>{connectState.message}</p>}
        <div className="onboarding-actions">
          <button type="button" onClick={onOpenAssistant}>前往远程接入</button>
          <button type="button" className="primary" onClick={() => setStep(3)}>下一步</button>
        </div>
      </div>}

      {step === 3 && <div className="onboarding-body">
        <p className="onboarding-note">打开刚接入的助手，直接问它：</p>
        <p className="onboarding-question">「我刚才在干嘛」</p>
        <p className="onboarding-note">然后回到「设置 → AI 助手 → 访问记录」，看到绿色的「成功」记录，就说明链路已经打通了。</p>
        <div className="onboarding-actions">
          <button type="button" className="primary" onClick={onComplete}>完成引导</button>
        </div>
      </div>}
    </div>
  </div>
}
