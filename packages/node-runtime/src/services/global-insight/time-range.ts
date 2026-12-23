import type { AnnualSummaryRange } from '@openchatlab/shared-types'
import { formatZonedDate, getZonedDateParts, zonedDateToUnixSeconds, zonedDayNumber } from '@openchatlab/core'

export interface AnnualSummaryRangeInput {
  mode?: unknown
  year?: unknown
  days?: unknown
}

export function normalizeAnnualSummaryRange(
  input: AnnualSummaryRangeInput,
  nowInput: Date = new Date()
): AnnualSummaryRange {
  const now = new Date(nowInput)
  const nowTs = Math.floor(now.getTime() / 1000)
  const nowParts = getZonedDateParts(nowTs)
  if (input.mode === 'recent') {
    const startTs = zonedDateToUnixSeconds(nowParts.year, nowParts.month, nowParts.day - 364, 0, 0, 0)
    return {
      mode: 'recent',
      days: 365,
      startTs,
      endTs: nowTs,
    }
  }

  const currentYear = nowParts.year
  const parsedYear = Number(input.year)
  const year =
    Number.isInteger(parsedYear) && parsedYear >= 1970 && parsedYear <= currentYear ? parsedYear : currentYear
  const startTs = zonedDateToUnixSeconds(year, 1, 1, 0, 0, 0)
  const endTs = year === currentYear ? nowTs : zonedDateToUnixSeconds(year, 12, 31, 23, 59, 59)
  return {
    mode: 'year',
    year,
    startTs,
    endTs,
  }
}

export function getAnnualSummaryElapsedDayCount(range: AnnualSummaryRange): number {
  const startDay = zonedDayNumber(range.startTs)
  const endDay = zonedDayNumber(range.endTs)
  return Math.max(Math.floor(endDay - startDay) + 1, 0)
}

export function toAnnualSummaryRangeKey(range: AnnualSummaryRange): string {
  return range.mode === 'year' ? `year-${range.year}` : 'recent-365'
}

export function toAnnualSummaryLocalDate(range: AnnualSummaryRange): string {
  return formatZonedDate(range.endTs)
}
