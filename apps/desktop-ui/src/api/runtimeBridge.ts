import { invoke, isTauri } from '@tauri-apps/api/core'
import type { EngineState } from './contracts'

export interface RuntimeHandshake {
  baseUrl: string
  token: string
  dataDir?: string
  dataDirFromEnv?: boolean
  generation?: number
  engineState?: EngineState
  autoStart?: boolean
}

export type CaptureExclusion = { status: 'enabled' } | { status: 'disabled' } | { status: 'failed'; code: number }

export interface SetDataDirResult extends RuntimeHandshake {
  captureExclusion: CaptureExclusion
  startupError?: string | null
  migratedFiles?: number
  cleanupWarning?: string
}

export function setCaptureExclusion(enabled: boolean): Promise<CaptureExclusion> {
  return invoke('set_capture_exclusion', { enabled })
}

export function getAutostart(): Promise<boolean> {
  return invoke('get_autostart')
}

export function setAutostart(enabled: boolean): Promise<boolean> {
  return invoke('set_autostart', { enabled })
}

export function setDataDir(input: { path: string; migrate: boolean; removeOld: boolean }): Promise<SetDataDirResult> {
  return invoke('set_data_dir', { newDir: input.path, migrate: input.migrate, removeOld: input.removeOld })
}

export type LocalAssistantClient = 'codex' | 'claude_code' | 'cursor' | 'openclaw'
export type LocalAssistantStatus = 'detected' | 'not_installed' | 'configured' | 'conflict'

export interface LocalAssistantDetection {
  clientType: LocalAssistantClient
  displayName: string
  status: LocalAssistantStatus
  agentId?: string | null
  pathHint: string
  detail?: string | null
}

export interface AssistantChangeReceipt {
  clientType: LocalAssistantClient
  agentId: string
  targetPathHint: string
  originalExisted: boolean
  originalSha256?: string | null
  writtenSha256: string
}

export interface InstallLocalAssistantResult {
  clientType: LocalAssistantClient
  agentId: string
  targetPathHint: string
  requiresRestart: boolean
  receipt: AssistantChangeReceipt
  bridgeVerified?: boolean | null
  bridgeMessage?: string | null
}

export interface RestoreLocalAssistantResult {
  clientType: LocalAssistantClient
  agentId?: string | null
  restoredExact: boolean
  removedNode: boolean
  message: string
}

export function detectLocalAssistants(): Promise<LocalAssistantDetection[]> {
  return invoke('detect_local_assistants')
}

export function installLocalAssistant(
  clientType: LocalAssistantClient,
  agentId: string,
): Promise<InstallLocalAssistantResult> {
  return invoke('install_local_assistant', { clientType, agentId })
}

export function restoreLocalAssistant(clientType: LocalAssistantClient): Promise<RestoreLocalAssistantResult> {
  return invoke('restore_local_assistant', { clientType })
}

export const nativeRuntime = isTauri

export type NativeHandshake = Partial<RuntimeHandshake> & {
    captureExclusion: CaptureExclusion
    startupError: string | null
    dataDir?: string
    dataDirFromEnv?: boolean
    autoStart?: boolean
    generation?: number
    engineState?: EngineState
}

export function nativeHandshake(): Promise<NativeHandshake> {
  return invoke<NativeHandshake>('runtime_handshake')
}

export function retryEngine(): Promise<NativeHandshake> {
  return invoke<NativeHandshake>('retry_engine')
}

declare global {
  interface Window {
    __SHIGUANG_RUNTIME__?: Readonly<RuntimeHandshake>
  }
}

export function injectedHandshake(): Readonly<RuntimeHandshake> | undefined {
  return window.__SHIGUANG_RUNTIME__
}

export function validateHandshake({ baseUrl, token }: RuntimeHandshake): RuntimeHandshake {
  const address = baseUrl.trim()
  if (!/^http:\/\/(?:127\.0\.0\.1|localhost):[1-9]\d{0,4}\/?$/.test(address)) {
    throw new Error('请输入带端口的本机 HTTP 地址，例如 http://127.0.0.1:54321')
  }
  let origin: string
  try {
    origin = new URL(address).origin
  } catch {
    throw new Error('本机引擎端口无效')
  }
  if (!/^[A-Za-z0-9_-]+$/.test(token.trim())) throw new Error('会话令牌格式无效')
  return { baseUrl: origin, token: token.trim() }
}
