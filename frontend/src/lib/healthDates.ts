/** Due dates and birthdays are calendar days in the application's time zone. */
export function beijingDay(now = new Date()): string {
  return now.toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' })
}

export function ageAt(birth?: string | null, day = beijingDay()): number | null {
  if (!birth || !/^\d{4}-\d{2}-\d{2}$/.test(birth) || birth > day) return null
  return Number(day.slice(0, 4)) - Number(birth.slice(0, 4)) - Number(day.slice(5) < birth.slice(5))
}

export function latestMetrics<T extends { metric_name: string; measured_at: string; id: number }>(rows: T[]) {
  const latest = new Map<string, T>()
  for (const row of rows) {
    const prev = latest.get(row.metric_name)
    const stamp = Date.parse(row.measured_at)
    if (!prev || stamp > Date.parse(prev.measured_at) ||
        (stamp === Date.parse(prev.measured_at) && row.id > prev.id)) {
      latest.set(row.metric_name, row)
    }
  }
  return [...latest.values()]
}
