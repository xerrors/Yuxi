import assert from 'node:assert/strict'

import {
  applyFrequencyChange,
  buildCronExpression,
  compareScheduledJobs,
  describeSchedule,
  describeScheduledJob,
  oneTimeScheduleAt,
  parseCronExpression,
  scheduleStatus
} from '../../src/modules/agents/model/scheduleFrequency.js'

assert.equal(buildCronExpression({ frequency: 'daily', time: '09:05' }), '5 9 * * *')
assert.equal(
  buildCronExpression({ frequency: 'weekly', time: '18:30', weekdays: [1, 5] }),
  '30 18 * * 1,5'
)
assert.equal(
  buildCronExpression({ frequency: 'yearly', time: '10:03', dayOfMonth: 5, month: 8 }),
  '3 10 5 8 *'
)
assert.deepEqual(parseCronExpression('0 9 * * 1-5'), {
  frequency: 'weekly',
  cronExpression: '0 9 * * 1-5',
  time: '09:00',
  weekdays: [1, 2, 3, 4, 5],
  dayOfMonth: 1,
  month: 1
})
assert.deepEqual(parseCronExpression('*/15 * * * *'), {
  frequency: 'custom',
  cronExpression: '*/15 * * * *',
  time: '09:00',
  weekdays: [1],
  dayOfMonth: 1,
  month: 1
})
assert.equal(
  buildCronExpression({ frequency: 'custom', cronExpression: '*/15 * * * *' }),
  '*/15 * * * *'
)
assert.equal(
  applyFrequencyChange(
    {
      frequency: 'weekly',
      cronExpression: '0 9 * * 1-5',
      time: '10:00',
      weekdays: [1, 2, 3, 4, 5]
    },
    'custom'
  ).cronExpression,
  '0 10 * * 1,2,3,4,5'
)
assert.equal(parseCronExpression('0 */2 * * *').frequency, 'custom')
assert.equal(parseCronExpression('0 9 * * 5-1').frequency, 'custom')
assert.equal(
  describeSchedule({ frequency: 'monthly', time: '10:03', dayOfMonth: 5 }),
  '每月 5 号 10:03'
)
assert.equal(
  describeSchedule({ frequency: 'weekly', time: '09:00', weekdays: [1, 2, 3, 4, 5] }),
  '工作日 09:00'
)

assert.equal(buildCronExpression({ frequency: 'once' }), null)
assert.equal(oneTimeScheduleAt('2027-01-10T09:30', 'Asia/Shanghai'), '2027-01-10T09:30:00+08:00')
assert.equal(oneTimeScheduleAt('2027-01-10T09:30', '-03:30'), '2027-01-10T09:30:00-03:30')
assert.equal(oneTimeScheduleAt('2027-03-14T02:15', 'America/New_York'), null)
assert.equal(oneTimeScheduleAt('2027-11-07T01:30', 'America/New_York'), null)
assert.equal(oneTimeScheduleAt('2027-04-04T01:45', 'Australia/Lord_Howe'), null)
assert.equal(oneTimeScheduleAt('2027-11-07T02:30', 'America/New_York'), '2027-11-07T02:30:00-05:00')
assert.equal(oneTimeScheduleAt('2027-11-07T02:30', 'Legacy/Removed'), null)
const endedJob = { status: 'ended', at: '2027-01-10T09:30:00+08:00', timezone: 'Asia/Shanghai' }
assert.equal(describeScheduledJob(endedJob), '单次 2027-01-10 09:30 · Asia/Shanghai')
assert.equal(scheduleStatus(endedJob), 'ended')
assert.equal(scheduleStatus({ enabled: false }), 'paused')

const scheduleJobs = [
  { id: 'ended', status: 'ended', enabled: false, next_run_at: null },
  { id: 'paused-newer', status: 'paused', next_run_at: '2026-11-29T00:00:00Z' },
  { id: 'later', status: 'active', next_run_at: '2026-11-29T08:00:00Z' },
  { id: 'unscheduled', status: 'active', next_run_at: null },
  { id: 'sooner', enabled: true, next_run_at: '2026-11-29T09:00:00+08:00' },
  { id: 'same-instant', status: 'active', next_run_at: '2026-11-29T01:00:00Z' },
  { id: '900-us', status: 'active', next_run_at: '2026-11-29T01:00:00.000900Z' },
  { id: '100-us', status: 'active', next_run_at: '2026-11-29T01:00:00.000100Z' },
  { id: 'paused-older', enabled: false, next_run_at: '2026-11-28T00:00:00Z' }
]
assert.deepEqual(
  [...scheduleJobs].sort(compareScheduledJobs).map(({ id }) => id),
  ['sooner', 'same-instant', '100-us', '900-us', 'later', 'unscheduled', 'paused-newer', 'paused-older', 'ended']
)

console.log('scheduleFrequency: all assertions passed')
