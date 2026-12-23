import { describe, it, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import Database from 'better-sqlite3'
import { CHAT_DB_SCHEMA } from './schema/tables'
import {
  formatZonedDate,
  formatZonedDateTime,
  getActiveTimezone,
  getSqlTimeModifier,
  setActiveTimezone,
} from './timezone'
import { getDailyActivity, getHourlyActivity, getTimeDistribution } from './query/basic-queries'
import { getNightOwlAnalysis } from './query/advanced/ranking'
import type { DatabaseAdapter } from './interfaces'

function createTestDb(): DatabaseAdapter {
  const db = new Database(':memory:')
  db.exec(CHAT_DB_SCHEMA)
  db.prepare(
    `INSERT INTO meta (name, platform, type, imported_at) VALUES ('Test Chat', 'wechat', 'private', 1700000000)`
  ).run()
  db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (1, 'wx_a', 'Alice')`).run()
  // 2025-05-01T15:30:00Z => Beijing (UTC+8): 2025-05-01 23:30 (Thu, hour=23, weekday=4)
  //                      => Los Angeles (UTC-7): 2025-05-01 08:30 (Thu, hour=8, weekday=4)
  // 2025-05-01T17:15:00Z => Beijing (UTC+8): 2025-05-02 01:15 (Fri, hour=1, weekday=5)
  //                      => UTC: 2025-05-01 17:15 (Thu, hour=17, weekday=4)
  const ts1 = Math.floor(Date.parse('2025-05-01T15:30:00Z') / 1000)
  const ts2 = Math.floor(Date.parse('2025-05-01T17:15:00Z') / 1000)
  const stmt = db.prepare(`INSERT INTO message (sender_id, ts, type, content) VALUES (1, ?, 0, ?)`)
  stmt.run(ts1, 'late night hi')
  stmt.run(ts2, 'after midnight')
  return db as unknown as DatabaseAdapter
}

describe('timezone support for statistics & heatmaps', () => {
  const originalTz = getActiveTimezone()

  afterEach(() => {
    setActiveTimezone(originalTz)
  })

  it('produces safe SQLite modifiers for Asia/Shanghai and UTC', () => {
    assert.equal(getSqlTimeModifier('Asia/Shanghai'), '+480 minutes')
    assert.equal(getSqlTimeModifier('UTC'), '+0 minutes')
    assert.equal(getSqlTimeModifier('system'), 'localtime')
  })

  it('aligns 24h distribution, heatmap, daily activity, and night-owl stats to Asia/Shanghai regardless of host TZ', () => {
    const db = createTestDb()

    setActiveTimezone('Asia/Shanghai')
    const bjHourly = getHourlyActivity(db)
    assert.equal(bjHourly[23].messageCount, 1)
    assert.equal(bjHourly[1].messageCount, 1)
    assert.equal(bjHourly[15].messageCount, 0)

    const bjDist = getTimeDistribution(db)
    // 2025-05-01 is Thursday (dayIndex = 3), 2025-05-02 is Friday (dayIndex = 4)
    const thu23 = bjDist.heatmap.find(([h, d]) => h === 23 && d === 3)
    const fri01 = bjDist.heatmap.find(([h, d]) => h === 1 && d === 4)
    assert.equal(thu23?.[2], 1)
    assert.equal(fri01?.[2], 1)

    const bjDaily = getDailyActivity(db)
    assert.deepEqual(
      bjDaily.map((d) => [d.date, d.messageCount]),
      [
        ['2025-05-01', 1],
        ['2025-05-02', 1],
      ]
    )

    const bjNight = getNightOwlAnalysis(db)
    assert.equal(bjNight.nightOwlRank[0]?.totalNightMessages, 2)
    assert.equal(bjNight.nightOwlRank[0]?.hourlyBreakdown.h23, 1)
    assert.equal(bjNight.nightOwlRank[0]?.hourlyBreakdown.h1, 1)

    // Switch to UTC and verify buckets shift cleanly
    setActiveTimezone('UTC')
    const utcHourly = getHourlyActivity(db)
    assert.equal(utcHourly[15].messageCount, 1)
    assert.equal(utcHourly[17].messageCount, 1)
    assert.equal(utcHourly[23].messageCount, 0)

    const utcDaily = getDailyActivity(db)
    assert.deepEqual(
      utcDaily.map((d) => [d.date, d.messageCount]),
      [['2025-05-01', 2]]
    )

    const utcNight = getNightOwlAnalysis(db)
    assert.equal(utcNight.nightOwlRank[0]?.totalNightMessages ?? 0, 0)
  })

  it('formats dates accurately in Asia/Shanghai', () => {
    const ts = Math.floor(Date.parse('2025-05-01T17:15:00Z') / 1000)
    assert.equal(formatZonedDate(ts, 'Asia/Shanghai'), '2025-05-02')
    assert.equal(formatZonedDateTime(ts, 'Asia/Shanghai'), '2025-05-02 01:15')
    assert.equal(formatZonedDate(ts, 'UTC'), '2025-05-01')
  })
})
