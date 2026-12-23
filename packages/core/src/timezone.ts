/**
 * Unified timezone utilities shared across core queries, Node runtime, and Web UI.
 *
 * Defaults to `'system'` unless explicitly configured via `setActiveTimezone()` or
 * `CHATLAB_TIMEZONE`, preserving existing unit-test determinism while allowing the
 * desktop/CLI apps to default to `'Asia/Shanghai'` (UTC+8) and let users customize it.
 */

export const DEFAULT_APP_TIMEZONE = 'Asia/Shanghai'

export interface TimezonePreset {
  value: string
  label: string
}

export const PRESET_TIMEZONES: readonly TimezonePreset[] = [
  { value: 'Asia/Shanghai', label: 'Asia/Shanghai (UTC+8 北京时间)' },
  { value: 'system', label: 'System Local Time (跟随系统)' },
  { value: 'Asia/Hong_Kong', label: 'Asia/Hong_Kong (UTC+8)' },
  { value: 'Asia/Taipei', label: 'Asia/Taipei (UTC+8)' },
  { value: 'Asia/Singapore', label: 'Asia/Singapore (UTC+8)' },
  { value: 'Asia/Tokyo', label: 'Asia/Tokyo (UTC+9)' },
  { value: 'UTC', label: 'UTC (UTC+0)' },
  { value: 'Europe/London', label: 'Europe/London' },
  { value: 'America/Los_Angeles', label: 'America/Los_Angeles' },
  { value: 'America/New_York', label: 'America/New_York' },
] as const

const FIXED_OFFSET_MINUTES: Record<string, number> = {
  'Asia/Shanghai': 480,
  'Asia/Chongqing': 480,
  'Asia/Harbin': 480,
  'Asia/Urumqi': 480,
  'Asia/Hong_Kong': 480,
  'Asia/Taipei': 480,
  'Asia/Singapore': 480,
  'Asia/Tokyo': 540,
  'Asia/Seoul': 540,
  UTC: 0,
  'Etc/UTC': 0,
  GMT: 0,
}

const FORMATTER_CACHE = new Map<string, Intl.DateTimeFormat>()

function readInitialTimezone(): string {
  if (typeof process !== 'undefined' && process.env?.CHATLAB_TIMEZONE) {
    return normalizeTimezone(process.env.CHATLAB_TIMEZONE)
  }
  return 'system'
}

let activeTimezone: string = readInitialTimezone()

export function normalizeTimezone(tz?: string | null): string {
  const trimmed = (tz ?? '').trim()
  if (!trimmed || trimmed.toLowerCase() === 'system' || trimmed.toLowerCase() === 'local') {
    return 'system'
  }
  if (Object.prototype.hasOwnProperty.call(FIXED_OFFSET_MINUTES, trimmed)) {
    return trimmed
  }
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: trimmed })
    return trimmed
  } catch {
    return DEFAULT_APP_TIMEZONE
  }
}

export function getActiveTimezone(): string {
  return activeTimezone
}

export function setActiveTimezone(tz?: string | null): string {
  activeTimezone = normalizeTimezone(tz)
  return activeTimezone
}

function getFormatter(tz: string): Intl.DateTimeFormat {
  let fmt = FORMATTER_CACHE.get(tz)
  if (!fmt) {
    fmt = new Intl.DateTimeFormat('en-US', {
      timeZone: tz,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      weekday: 'short',
      hourCycle: 'h23',
    })
    FORMATTER_CACHE.set(tz, fmt)
  }
  return fmt
}

export interface ZonedDateParts {
  year: number
  month: number
  day: number
  hour: number
  minute: number
  second: number
  /** 1 = Monday ... 7 = Sunday */
  weekday: number
}

const WEEKDAY_MAP: Record<string, number> = {
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
  Sun: 7,
}

export function getZonedDateParts(unixSeconds: number, tz?: string): ZonedDateParts {
  const resolved = tz ? normalizeTimezone(tz) : activeTimezone
  const date = new Date(unixSeconds * 1000)

  if (resolved === 'system') {
    const rawDay = date.getDay()
    return {
      year: date.getFullYear(),
      month: date.getMonth() + 1,
      day: date.getDate(),
      hour: date.getHours(),
      minute: date.getMinutes(),
      second: date.getSeconds(),
      weekday: rawDay === 0 ? 7 : rawDay,
    }
  }

  if (Object.prototype.hasOwnProperty.call(FIXED_OFFSET_MINUTES, resolved)) {
    const shifted = new Date((unixSeconds + FIXED_OFFSET_MINUTES[resolved] * 60) * 1000)
    const rawDay = shifted.getUTCDay()
    return {
      year: shifted.getUTCFullYear(),
      month: shifted.getUTCMonth() + 1,
      day: shifted.getUTCDate(),
      hour: shifted.getUTCHours(),
      minute: shifted.getUTCMinutes(),
      second: shifted.getUTCSeconds(),
      weekday: rawDay === 0 ? 7 : rawDay,
    }
  }

  const parts = getFormatter(resolved).formatToParts(date)
  let year = 1970
  let month = 1
  let day = 1
  let hour = 0
  let minute = 0
  let second = 0
  let weekday = 1

  for (const part of parts) {
    switch (part.type) {
      case 'year':
        year = Number(part.value)
        break
      case 'month':
        month = Number(part.value)
        break
      case 'day':
        day = Number(part.value)
        break
      case 'hour':
        hour = Number(part.value) % 24
        break
      case 'minute':
        minute = Number(part.value)
        break
      case 'second':
        second = Number(part.value)
        break
      case 'weekday':
        weekday = WEEKDAY_MAP[part.value] ?? 1
        break
    }
  }

  return { year, month, day, hour, minute, second, weekday }
}

/**
 * Compute offset minutes from UTC (east positive, e.g. Asia/Shanghai => +480).
 */
export function getTimezoneOffsetMinutes(tz?: string, referenceDate: Date = new Date()): number {
  const resolved = tz ? normalizeTimezone(tz) : activeTimezone
  if (resolved === 'system') {
    return -referenceDate.getTimezoneOffset()
  }
  if (Object.prototype.hasOwnProperty.call(FIXED_OFFSET_MINUTES, resolved)) {
    return FIXED_OFFSET_MINUTES[resolved]
  }
  const refSec = Math.floor(referenceDate.getTime() / 1000)
  const p = getZonedDateParts(refSec, resolved)
  const asUtcMs = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second)
  return Math.round((asUtcMs - refSec * 1000) / 60_000)
}

/**
 * Return a safe SQLite datetime modifier string: either `'localtime'` or `'+480 minutes'` / `'-480 minutes'`.
 * Safe for direct SQL interpolation because output is strictly constrained to validated syntax.
 */
export function getSqlTimeModifier(tz?: string): string {
  const resolved = tz ? normalizeTimezone(tz) : activeTimezone
  if (resolved === 'system') return 'localtime'
  const offset = getTimezoneOffsetMinutes(resolved)
  return offset >= 0 ? `+${offset} minutes` : `${offset} minutes`
}

export function formatZonedDate(unixSeconds: number, tz?: string): string {
  const p = getZonedDateParts(unixSeconds, tz)
  return `${p.year}-${String(p.month).padStart(2, '0')}-${String(p.day).padStart(2, '0')}`
}

export function formatZonedMonth(unixSeconds: number, tz?: string): string {
  const p = getZonedDateParts(unixSeconds, tz)
  return `${p.year}-${String(p.month).padStart(2, '0')}`
}

export function formatZonedDateTime(unixSeconds: number, tz?: string): string {
  const p = getZonedDateParts(unixSeconds, tz)
  return `${p.year}-${String(p.month).padStart(2, '0')}-${String(p.day).padStart(2, '0')} ${String(p.hour).padStart(2, '0')}:${String(p.minute).padStart(2, '0')}`
}

export function formatZonedFullDateTime(unixSeconds: number, tz?: string): string {
  const p = getZonedDateParts(unixSeconds, tz)
  return `${p.year}-${String(p.month).padStart(2, '0')}-${String(p.day).padStart(2, '0')} ${String(p.hour).padStart(2, '0')}:${String(p.minute).padStart(2, '0')}:${String(p.second).padStart(2, '0')}`
}

/**
 * Consecutive integer day number in the active timezone (immune to DST jumps).
 */
export function zonedDayNumber(unixSeconds: number, tz?: string): number {
  const p = getZonedDateParts(unixSeconds, tz)
  return Date.UTC(p.year, p.month - 1, p.day) / 86_400_000
}

/**
 * Compute Unix timestamp (seconds) of the next calendar midnight (00:00:00) after `unixSeconds` in `tz`.
 */
export function zonedNextDayMidnightTs(unixSeconds: number, tz?: string): number {
  const resolved = tz ? normalizeTimezone(tz) : activeTimezone
  if (resolved === 'system') {
    const d = new Date(unixSeconds * 1000)
    return Math.floor(new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).getTime() / 1000)
  }
  const offsetSec = getTimezoneOffsetMinutes(resolved, new Date(unixSeconds * 1000)) * 60
  const p = getZonedDateParts(unixSeconds, resolved)
  const nextUtcMs = Date.UTC(p.year, p.month - 1, p.day + 1, 0, 0, 0)
  return Math.floor(nextUtcMs / 1000) - offsetSec
}

/**
 * Compute Unix timestamp (seconds) for a calendar date/time in `tz`.
 */
export function zonedDateToUnixSeconds(
  year: number,
  month: number,
  day: number,
  hour = 0,
  minute = 0,
  second = 0,
  tz?: string
): number {
  const resolved = tz ? normalizeTimezone(tz) : activeTimezone
  if (resolved === 'system') {
    return Math.floor(new Date(year, month - 1, day, hour, minute, second).getTime() / 1000)
  }
  const approxUtc = new Date(Date.UTC(year, month - 1, day, hour, minute, second))
  const offsetMin = getTimezoneOffsetMinutes(resolved, approxUtc)
  return Math.floor(approxUtc.getTime() / 1000) - offsetMin * 60
}
