import { useState } from 'react'
import type { LocalApi } from '../api/contracts'
import type { CaptureExclusion } from '../api/runtimeBridge'
import type { CaptureController } from './capture'
import { AssistantSettings } from './AssistantSettings'
import { GeneralSettings } from './GeneralSettings'
import { StorageSettings } from './StorageSettings'

type SettingsTab = 'general' | 'storage' | 'assistant'

export interface SettingsProps {
  api: LocalApi
  native: boolean
  autoStart: boolean
  autoStartBusy: boolean
  autoStartError: string
  onToggleAutoStart: () => void
  capture: CaptureController
  captureExclusion?: CaptureExclusion
  exclusionBusy: boolean
  exclusionDisabled: boolean
  exclusionError: string
  onToggleExclusion: () => void
  onDisconnect?: () => void
  dataDir: string
  dataDirFromEnv: boolean
  onChangeDataDir: (path: string, migrate: boolean) => Promise<string>
  onStoragePurged?: () => void
  onShowOnboarding?: () => void
}

const tabs: { id: SettingsTab; label: string }[] = [
  { id: 'general', label: '常规' },
  { id: 'storage', label: '隐私与存储' },
  { id: 'assistant', label: 'AI 助手' },
]

export function Settings(props: SettingsProps) {
  const [tab, setTab] = useState<SettingsTab>('general')
  const [mounted, setMounted] = useState<Set<SettingsTab>>(() => new Set(['general']))
  const [assistantRevision, setAssistantRevision] = useState(0)

  function openTab(next: SettingsTab) {
    setTab(next)
    setMounted(previous => previous.has(next) ? previous : new Set(previous).add(next))
  }

  return <div className="settings-page">
    <div className="settings-tabs" role="tablist" aria-label="设置分类">
      {tabs.map(item => (
        <button
          key={item.id}
          type="button"
          role="tab"
          id={`settings-tab-${item.id}`}
          aria-selected={tab === item.id}
          aria-controls={`settings-panel-${item.id}`}
          className={tab === item.id ? 'active' : ''}
          onClick={() => openTab(item.id)}
        >
          {item.label}
        </button>
      ))}
    </div>
    <div className="settings-panel">
      {mounted.has('general') && <div id="settings-panel-general" hidden={tab !== 'general'}>
        <GeneralSettings
          api={props.api}
          capture={props.capture}
          captureExclusion={props.captureExclusion}
          exclusionBusy={props.exclusionBusy}
          exclusionDisabled={props.exclusionDisabled}
          exclusionError={props.exclusionError}
          native={props.native}
          autoStart={props.autoStart}
          autoStartBusy={props.autoStartBusy}
          autoStartError={props.autoStartError}
          onToggleAutoStart={props.onToggleAutoStart}
          onToggleExclusion={props.onToggleExclusion}
          onDisconnect={props.onDisconnect}
          onShowOnboarding={props.onShowOnboarding}
        />
      </div>}
      {mounted.has('storage') && <div id="settings-panel-storage" hidden={tab !== 'storage'}>
        <StorageSettings
          api={props.api}
          native={props.native}
          dataDir={props.dataDir}
          dataDirFromEnv={props.dataDirFromEnv}
          onChangeDataDir={props.onChangeDataDir}
          onOpenAssistant={() => openTab('assistant')}
          onPurgeComplete={() => {
            setAssistantRevision(value => value + 1)
            props.onStoragePurged?.()
          }}
        />
      </div>}
      {mounted.has('assistant') && <div id="settings-panel-assistant" hidden={tab !== 'assistant'}>
        <AssistantSettings key={assistantRevision} api={props.api} />
      </div>}
    </div>
  </div>
}
