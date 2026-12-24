export const CLIPBOARD_ERROR = '复制失败，请检查剪贴板权限后重试。'

export async function copyToClipboard(text: string): Promise<void> {
  if (typeof navigator === 'undefined' || !navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
    throw new Error('clipboard_unavailable')
  }
  await navigator.clipboard.writeText(text)
}
