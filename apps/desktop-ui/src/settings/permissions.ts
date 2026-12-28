import type { McpConfig } from '../api/contracts'

export const AGENT_PRESETS = {
  overview: '仅概览',
  titles: '概览与标题',
  excerpts: '允许文字摘录',
  full: '完全开放（不限制）',
  custom: '自定义',
}

export const AGENT_SWITCHES = {
  allow_titles: '窗口标题',
  allow_uia: '应用中的文字',
  allow_ocr: '从截图识别的文字',
  allow_ocr_lines: '逐行文字和屏幕位置',
  allow_visual: '查看截图画面（原图与视觉分析）',
} as const

export type McpPresetId = 'overview' | 'titles' | 'text' | 'custom'

export interface PermissionFlags {
  allow_titles: boolean
  allow_uia: boolean
  allow_ocr: boolean
  allow_ocr_lines: boolean
  allow_visual: boolean
  redact_sensitive: boolean
}

export const PRESETS: Record<Exclude<McpPresetId, 'custom'>, { label: string; description: string; flags: PermissionFlags }> = {
  overview: {
    label: '仅概览',
    description: '只看用过哪些应用与时长。',
    flags: {
      allow_titles: false,
      allow_uia: false,
      allow_ocr: false,
      allow_ocr_lines: false,
      allow_visual: false,
      redact_sensitive: true,
    },
  },
  titles: {
    label: '概览与标题',
    description: '还可以看脱敏后的窗口标题摘要。',
    flags: {
      allow_titles: true,
      allow_uia: false,
      allow_ocr: false,
      allow_ocr_lines: false,
      allow_visual: false,
      redact_sensitive: true,
    },
  },
  text: {
    label: '概览、标题与文字',
    description: '还可以按需查看脱敏后的屏幕文字摘录。',
    flags: {
      allow_titles: true,
      allow_uia: true,
      allow_ocr: true,
      allow_ocr_lines: false,
      allow_visual: false,
      redact_sensitive: true,
    },
  },
}

export const PRESET_LABELS: Record<McpPresetId, string> = {
  overview: PRESETS.overview.label,
  titles: PRESETS.titles.label,
  text: PRESETS.text.label,
  custom: '自定义',
}

export function permissionFlags(config: McpConfig | undefined): PermissionFlags {
  return {
    allow_titles: Boolean(config?.allow_titles),
    allow_uia: Boolean(config?.allow_uia),
    allow_ocr: Boolean(config?.allow_ocr),
    allow_ocr_lines: Boolean(config?.allow_ocr_lines),
    allow_visual: Boolean(config?.allow_visual),
    redact_sensitive: config?.redact_sensitive ?? true,
  }
}

function sameFlags(left: PermissionFlags, right: PermissionFlags): boolean {
  return (
    left.allow_titles === right.allow_titles
    && left.allow_uia === right.allow_uia
    && left.allow_ocr === right.allow_ocr
    && left.allow_ocr_lines === right.allow_ocr_lines
    && left.allow_visual === right.allow_visual
    && left.redact_sensitive === right.redact_sensitive
  )
}

export function presetForConfig(config: McpConfig | undefined): McpPresetId {
  if (config?.unrestricted || config?.use_default_exclusions === false) return 'custom'
  const flags = permissionFlags(config)
  if (sameFlags(flags, PRESETS.overview.flags)) return 'overview'
  if (sameFlags(flags, PRESETS.titles.flags)) return 'titles'
  if (sameFlags(flags, PRESETS.text.flags)) return 'text'
  return 'custom'
}

export function timeLabel(hours: number): string {
  if (hours === 1) return '最近 1 小时'
  if (hours === 6) return '最近 6 小时'
  if (hours === 24) return '最近 24 小时'
  if (hours === 168) return '最近 7 天'
  if (hours === 720) return '最近 30 天'
  if (hours === 8760) return '全部历史（365 天）'
  return `最近 ${hours} 小时`
}

export const TOOL_LABELS: Record<string, string> = {
  data_range: '查看可用时间',
  recent_context: '查询近期活动',
  timeline: '查看时间线',
  search: '搜索记录',
  evidence: '查看文字内容',
  ocr_lines: '查看文字位置',
  get_image: '查看截图画面',
  visual_review: '分析截图',
  activity_summary: '查询活动概览',
}

export function toolLabel(tool: string): string {
  return TOOL_LABELS[tool] ?? tool
}

export function callStatusLabel(status: string): string {
  if (status === 'ok' || status === 'succeeded') return '成功'
  if (status === 'denied') return '已拒绝'
  if (status === 'error' || status === 'failed') return '失败'
  if (status === 'cancelled') return '已取消'
  if (status === 'interrupted') return '已中断'
  if (status === 'in_progress') return '进行中'
  return status
}

export function callTime(at: string): string {
  const date = new Date(at)
  if (Number.isNaN(date.getTime())) return at
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}
