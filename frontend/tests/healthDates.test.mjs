import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ageAt, beijingDay, latestMetrics } from '../src/lib/healthDates.ts'

test('Beijing date rolls over at 16:00 UTC, not at the browser midnight', () => {
  assert.equal(beijingDay(new Date('2026-12-31T15:59:59Z')), '2026-12-31')
  assert.equal(beijingDay(new Date('2026-12-31T16:00:00Z')), '2027-01-01')
})

test('birthday is a date, missing birth date is not age zero', () => {
  assert.equal(ageAt('2008-12-23', '2026-12-22'), 17)
  assert.equal(ageAt('2008-12-23', '2026-12-23'), 18)
  assert.equal(ageAt(null), null)
})

test('latest measurement wins, with a stable tie break for equal instants', () => {
  const rows = [
    { id: 2, metric_name: 'a', measured_at: '2026-12-23T08:00:00+08:00' },
    { id: 3, metric_name: 'a', measured_at: '2026-12-23T00:00:00Z' },
    { id: 4, metric_name: 'a', measured_at: '2026-12-22T00:00:00Z' },
    { id: 1, metric_name: 'b', measured_at: '2020-01-01T00:00:00Z' },
  ]
  assert.deepEqual(latestMetrics(rows).map(row => row.id), [3, 1])
})
