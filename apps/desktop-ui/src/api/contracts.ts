export interface Health {
  status: 'ready' | 'scaffold'
  version: string
  has_observations?: boolean
  capture_enabled?: boolean
  mcp_enabled?: boolean
  onboarding_required?: boolean
}

export type EngineState = 'stopped' | 'starting' | 'ready' | 'backoff' | 'degraded' | 'draining'

export interface EngineStateEvent {
  generation: number
  state: EngineState
  error?: string | null
}

export interface CaptureState {
  state: 'stopped' | 'running' | 'draining'
  error?: string
  paused?: boolean
  pause_reason?: 'game' | 'manual' | null
  paused_app?: string | null
}

export interface Segment {
  id: string
  start_ms: number
  end_ms: number
  app_name: string | null
  window_title: string | null
  state: 'foreground' | 'unknown'
}

export interface Frame {
  id: number
  start_ms: number
  end_ms: number
  width: number | null
  height: number | null
  ocr_status: string
  app_name: string | null
  window_title: string | null
  display?: string | null
  capture_level?: 'deny' | 'usage' | 'title' | 'content'
  media_state?: 'available' | 'not_saved' | 'expired' | 'purged' | 'unavailable'
}

export interface FrameDetail extends Frame {
  ui_text: string | null
  ocr_text: string
  trigger_kind: string | null
  ocr_decision: string | null
  error: string
  redaction_version?: number
  policy_revision?: number
}

export interface Page<Item> {
  items: Item[]
  next_cursor: string | null
}

export interface PageQuery {
  cursor?: string
  limit?: number
}

export interface Day {
  date: string
  timezone: string
}

export interface TimelineDay {
  segments: Segment[]
  frames: Frame[]
}

export interface FrameQuery extends PageQuery {
  start_ms: number
  end_ms: number
}

export interface SearchQuery extends PageQuery {
  query: string
  start_ms?: number
  end_ms?: number
  app_name?: string
}

export interface SearchHit {
  frame: Frame
  source: 'app' | 'title' | 'uia' | 'ocr'
  snippet: string
}

export interface McpConfig {
  host: string
  port: number
  path: string
  allow_lan?: boolean
  window_hours: number
  allow_titles: boolean
  allow_uia: boolean
  allow_ocr: boolean
  allow_ocr_lines: boolean
  allow_visual: boolean
  excluded_apps: string[]
  excluded_title_keywords?: string[]
  redacted_keywords?: string[]
  allowed_hosts: string[]
  redact_sensitive: boolean
  use_default_exclusions?: boolean
  max_excerpt_chars?: number
  max_excerpt_lines?: number
  unrestricted?: boolean
  dataset?: string
  text?: boolean
  auth_header?: string | null
  vault_token?: boolean
}

export interface McpAuditCall {
  at: string
  at_ms?: number
  tool: string
  status: string
  error_code?: string | null
  request_id?: string
  agent_id?: string | null
  agent_name?: string | null
  requested_start_ms?: number | null
  requested_end_ms?: number | null
  effective_start_ms?: number | null
  effective_end_ms?: number | null
  returned_items?: number
  returned_lines?: number
  returned_chars?: number
  response_bytes?: number
  duration_ms?: number | null
}

export type AuditStatus = 'in_progress' | 'ok' | 'denied' | 'error' | 'cancelled' | 'interrupted'

export interface AuditRecord extends McpAuditCall {
  at: string
  at_ms: number
  request_id: string
  agent_id: string | null
  agent_name: string | null
  tool: string
  status: AuditStatus
  requested_start_ms: number | null
  requested_end_ms: number | null
  effective_start_ms: number | null
  effective_end_ms: number | null
  returned_items: number
  returned_lines: number
  returned_chars: number
  response_bytes: number
  error_code: string | null
  duration_ms: number | null
}

export interface AuditFilters {
  agent_id?: string
  status?: AuditStatus
  tool?: string
  date?: string
  timezone?: string
  start_ms?: number
  end_ms?: number
  limit?: number
  offset?: number
}

export interface AuditPage {
  items: AuditRecord[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export type PurgeScope = 'last_hour' | 'today' | 'all'

export interface PurgePreview {
  scope: PurgeScope
  timezone: string
  cutoff_ms: number
  start_ms: number | null
  end_ms: number | null
  observations: number
  records?: number
  events: number
  searchable_records: number
  media_files: number
  thumbnail_files: number
  estimated_bytes: number
  active_agents: number
  revoked_agents: number
  retained_agents: number
  boundary_records: number
  capture_enabled: boolean
  mcp_enabled: boolean
  authorization_impact: string
}

export interface PurgeVerification {
  observations: number
  media_files: number
  thumbnail_files: number
  searchable_records: number
  active_agents: number
  audit_records: number
  capture_enabled: boolean
  mcp_enabled: boolean
  verified_empty: boolean
  credential_failures?: number
  pending_files?: number
  privacy_terms_remaining?: boolean
  fts_verified?: boolean
}

export interface PurgeResult {
  job_id: string
  scope: PurgeScope
  status: 'completed' | 'partial' | string
  partial: boolean
  observations?: number
  media_files?: number
  thumbnail_files?: number
  searchable_records?: number
  active_agents: number
  audit_records?: number
  capture_enabled?: boolean
  mcp_enabled?: boolean
  verified_empty?: boolean
  verification?: PurgeVerification
  observations_deleted?: number
  events_deleted?: number
  media_files_deleted?: number
  thumbnail_files_deleted?: number
  bytes_freed?: number
  deleted?: Record<string, number>
  pending_files?: number
  credential_failures?: number
  error_code?: string | null
  message?: string
  authorization_impact?: string
}

export type AgentPreset = 'overview' | 'titles' | 'excerpts' | 'full' | 'custom'
export interface AgentSettings {
  display_name: string
  client_type: string
  window_hours: number
  preset: AgentPreset
  allow_titles: boolean
  allow_uia: boolean
  allow_ocr: boolean
  allow_ocr_lines: boolean
  allow_visual: boolean
  allowed_apps: string[]
  excluded_apps: string[]
  max_excerpt_lines: number
  max_excerpt_chars: number
  unrestricted?: boolean
  redact_sensitive?: boolean
  use_default_exclusions?: boolean
}

export interface Agent extends AgentSettings {
  agent_id: string
  status: 'active' | 'revoked'
  revision: number
  last_used_ms: number | null
}

export interface AgentApi {
  list(): Promise<{ agents: Agent[] }>
  create(input: Partial<AgentSettings>): Promise<Agent & { token: string }>
  update(id: string, input: Partial<AgentSettings>): Promise<Agent>
  rotate(id: string): Promise<Agent & { token: string }>
  revoke(id: string): Promise<Agent & { cleanup_pending?: boolean }>
}

export interface McpState {
  agent_mode?: boolean
  enabled: boolean
  url?: string | null
  local_url?: string
  lan_urls?: string[]
  config?: McpConfig
  token_configured?: boolean
  token_state?: 'configured' | 'missing' | 'unavailable'
  generated_token?: string
  recent_calls?: McpAuditCall[]
}

export interface McpUpdate {
  enabled?: boolean
  allow_lan?: boolean
  window_hours?: number
  allow_titles?: boolean
  allow_uia?: boolean
  allow_ocr?: boolean
  allow_ocr_lines?: boolean
  allow_visual?: boolean
  excluded_apps?: string[]
  allowed_hosts?: string[]
  redact_sensitive?: boolean
  use_default_exclusions?: boolean
  unrestricted?: boolean
  max_excerpt_lines?: number
  max_excerpt_chars?: number
  port?: number
}

export interface McpDiagnoseStep {
  id: string
  label: string
  status: 'ok' | 'failed' | 'skipped'
  detail: string
  code?: string
}

export interface McpDiagnoseResult {
  ok: boolean
  url: string | null
  steps: McpDiagnoseStep[]
  conclusion: string
  error_code: string | null
}

export interface CaptureDisplay {
  id: string
  label: string
  name: string
  width: number
  height: number
  left: number
  top: number
  primary: boolean
  position: string
  selected: boolean
  connected: boolean
}

export interface CaptureDisplays {
  mode: 'all' | 'selected'
  selected_displays: string[]
  displays: CaptureDisplay[]
}

export interface CaptureDisplaysUpdate {
  mode: 'all' | 'selected'
  selected_displays?: string[]
}

export interface GameModeState {
  enabled: boolean
  apps: string[]
  paused: boolean
  pause_reason: 'game' | 'manual' | null
  paused_app: string | null
}

export interface GameModeUpdate {
  enabled?: boolean
  apps?: string[]
}

export interface CoverageToday {
  date: string
  timezone: string
  elapsed_sec: number
  foreground_sec: number
  unknown_sec: number
  paused_sec: number
  paused_game_sec: number
  paused_manual_sec: number
  paused_privacy_sec?: number
  gap_sec: number
  coverage_ratio: number | null
  recordable_coverage_ratio: number | null
}

export interface CoverageQuery {
  date?: string
  timezone?: string
}

export interface ApiError {
  code: string
  message: string
}

export type CaptureLevel = 'deny' | 'usage' | 'title' | 'content'

export interface PrivacyAppRule {
  match: string
  level: CaptureLevel
}

export interface PersonalTermSummary {
  id: string
  summary: string
  length: number
}

export interface PrivacyPolicy {
  default_level: CaptureLevel
  protect_private_windows: boolean
  use_default_rules: boolean
  password_manager_level?: CaptureLevel
  chat_app_level?: CaptureLevel
  app_rules: PrivacyAppRule[]
  personal_terms_enabled: boolean
  redaction_version: number
  policy_revision: number
  personal_terms: PersonalTermSummary[]
  personal_terms_count: number
  personal_terms_available: boolean
  rules_version: number
  added?: boolean
  removed?: boolean
}

export interface PrivacyPolicyUpdate {
  default_level?: CaptureLevel
  protect_private_windows?: boolean
  use_default_rules?: boolean
  password_manager_level?: CaptureLevel
  chat_app_level?: CaptureLevel
  app_rules?: PrivacyAppRule[]
  personal_terms_enabled?: boolean
}

export type ImageRetentionDays = 0 | 3 | 7 | 30

export interface StoragePolicy {
  image_retention_days: ImageRetentionDays
  max_media_mb: number
}

export interface StorageStats extends StoragePolicy {
  originals_bytes: number
  database_bytes: number
  total_bytes: number
  max_bytes: number
  available_originals: number
  expired_originals: number
  encryption_available: boolean
}

export interface StoragePolicyUpdate {
  image_retention_days?: ImageRetentionDays
  max_media_mb?: number
}

export interface LocalApi {
  health(): Promise<Health>
  capture(): Promise<CaptureState>
  startCapture(): Promise<CaptureState>
  stopCapture(): Promise<CaptureState>
  captureDisplays(): Promise<CaptureDisplays>
  setCaptureDisplays(input: CaptureDisplaysUpdate): Promise<CaptureDisplays>
  coverage(query?: CoverageQuery): Promise<CoverageToday>
  gameMode(): Promise<GameModeState>
  setGameMode(input: GameModeUpdate): Promise<GameModeState>
  pauseCapture(durationMinutes?: number | null): Promise<CaptureState>
  resumeCapture(): Promise<CaptureState>
  timeline(query: Day & PageQuery): Promise<Page<Segment>>
  timelineDay?(query: Day): Promise<TimelineDay>
  frames(query: FrameQuery): Promise<Page<Frame>>
  frameDetail(id: number, signal?: AbortSignal): Promise<FrameDetail>
  thumbnail(id: number, signal?: AbortSignal): Promise<Blob>
  frameImage(id: number, signal?: AbortSignal): Promise<Blob>
  search(query: SearchQuery): Promise<Page<SearchHit>>
  agents?: AgentApi
  mcp(): Promise<McpState>
  setMcp(input: McpUpdate): Promise<McpState>
  diagnoseMcp(input?: { url?: string; agent_id?: string }): Promise<McpDiagnoseResult>
  rotateMcpToken(): Promise<{ token: string; token_configured: boolean }>
  privacyPolicy(): Promise<PrivacyPolicy>
  setPrivacyPolicy(input: PrivacyPolicyUpdate): Promise<PrivacyPolicy>
  addPrivacyTerm(term: string): Promise<PrivacyPolicy>
  removePrivacyTerm(id: string): Promise<PrivacyPolicy>
  storageStats(): Promise<StorageStats>
  storagePolicy(): Promise<StorageStats>
  setStoragePolicy(input: StoragePolicyUpdate): Promise<StorageStats>
  audit(filters?: AuditFilters): Promise<AuditPage>
  exportAudit(filters: AuditFilters, format: 'json' | 'csv'): Promise<Blob>
  purgePreview(input: { scope: PurgeScope; timezone?: string }): Promise<PurgePreview>
  purgeStorage(input: { scope: PurgeScope; timezone?: string; cutoff_ms?: number }): Promise<PurgeResult>
}
