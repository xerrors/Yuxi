const formatters = new Map()
const dayFormatter = new Intl.DateTimeFormat('zh-CN', { timeZone: 'UTC', month: 'long', day: 'numeric' })
const fullDayFormatter = new Intl.DateTimeFormat('zh-CN', { timeZone: 'UTC', year: 'numeric', month: 'long', day: 'numeric' })

/** 以工作台时区取得日期，截止日保留文件中的写法。 */
export function dayInTimezone(value, timezone) {
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value
  if (!formatters.has(timezone)) {
    formatters.set(timezone, new Intl.DateTimeFormat('en', {
      timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit'
    }))
  }
  const parts = Object.fromEntries(formatters.get(timezone).formatToParts(new Date(value)).map(({ type, value }) => [type, value]))
  return `${parts.year.padStart(4, '0')}-${parts.month}-${parts.day}`
}

/** 按日期加天，避免浏览器本地时区改变日序。 */
export function addDays(day, count) {
  const date = new Date(`${day}T00:00:00Z`)
  date.setUTCDate(date.getUTCDate() + count)
  return date.toISOString().slice(0, 10)
}

export function workboardTime(value, timezone) {
  if (value.length === 10) return value
  const time = new Intl.DateTimeFormat('zh-CN', { timeZone: timezone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
  return `${dayInTimezone(value, timezone)} ${time.format(new Date(value))}`
}

/** 动态和详情共用工作台日期，按真实发生时刻倒序排列。 */
export function groupWorkboardChanges(changes, timezone, { from = '', to = '', query = '' } = {}) {
  const term = query.trim().toLowerCase()
  const groups = new Map()
  for (const change of changes.toSorted((left, right) => Date.parse(right.at) - Date.parse(left.at))) {
    if (term && ![change.title, change.text].some(value => value?.toLowerCase().includes(term))) continue
    const day = dayInTimezone(change.at, timezone)
    if ((from && day < from) || (to && day > to)) continue
    if (!groups.has(day)) groups.set(day, [])
    groups.get(day).push(change)
  }
  return [...groups].map(([day, entries]) => ({ day, entries }))
}

/** 相对日标题仍带日期，方便跨日查看和核对原件。 */
export function workboardDayLabel(day, today) {
  const date = new Date(`${day}T00:00:00Z`)
  const formatter = day.slice(0, 4) === today.slice(0, 4) ? dayFormatter : fullDayFormatter
  const label = formatter.format(date)
  if (day === today) return `今天 · ${label}`
  if (day === addDays(today, -1)) return `昨天 · ${label}`
  return label
}
