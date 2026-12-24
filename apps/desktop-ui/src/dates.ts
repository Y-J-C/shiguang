export const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone

export function localDate(date = new Date()) {
  const fields = new Intl.DateTimeFormat('en-CA', {
    year: 'numeric', month: '2-digit', day: '2-digit', timeZone: timezone,
  }).formatToParts(date)
  return ['year', 'month', 'day'].map(field => fields.find(part => part.type === field)?.value).join('-')
}

export function midnight(date: string) {
  return new Date(`${date}T00:00:00`).getTime()
}

export function shiftDate(date: string, days: number) {
  const shifted = new Date(`${date}T12:00:00`)
  shifted.setDate(shifted.getDate() + days)
  return localDate(shifted)
}

export function clock(timestamp: number) {
  return new Date(timestamp).toLocaleTimeString('zh-CN', { hour12: false })
}
