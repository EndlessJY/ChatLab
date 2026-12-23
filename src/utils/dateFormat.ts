import dayjs from 'dayjs'
import {
  formatZonedDate,
  formatZonedDateTime,
  formatZonedFullDateTime,
  getActiveTimezone,
  getZonedDateParts,
} from '@openchatlab/core'

/**
 * 日期格式化工具函数
 * 统一按当前配置时区（默认 Asia/Shanghai）处理时间戳格式化展示
 */

/**
 * 格式化为日期 (YYYY-MM-DD)
 * @param ts Unix 时间戳（秒）
 */
export function formatDate(ts: number): string {
  return formatZonedDate(ts)
}

/**
 * 格式化为日期时间 (YYYY-MM-DD HH:mm)
 * @param ts Unix 时间戳（秒）
 */
export function formatDateTime(ts: number): string {
  return formatZonedDateTime(ts)
}

/**
 * 格式化为完整日期时间 (YYYY-MM-DD HH:mm:ss)
 * @param ts Unix 时间戳（秒）
 */
export function formatFullDateTime(ts: number): string {
  return formatZonedFullDateTime(ts)
}

/**
 * 格式化时间段
 * @param startTs 开始时间戳（秒）
 * @param endTs 结束时间戳（秒），null 表示至今
 */
export function formatPeriod(startTs: number, endTs: number | null): string {
  const start = formatDate(startTs)
  if (endTs === null) {
    return `${start} ~ 至今`
  }
  const end = formatDate(endTs)
  if (start === end) {
    return start
  }
  return `${start} ~ ${end}`
}

/**
 * 格式化距今天数
 * @param days 天数
 */
export function formatDaysSince(days: number): string {
  if (days === 0) return '今天'
  if (days === 1) return '昨天'
  if (days < 30) return `${days} 天前`
  if (days < 365) return `${Math.floor(days / 30)} 个月前`
  return `${Math.floor(days / 365)} 年前`
}

/**
 * 使用配置时区格式化日期（兼容原有 dayjs 格式串）
 * @param ts Unix 时间戳（秒）
 * @param format 格式字符串
 */
export function formatWithDayjs(ts: number, format: string): string {
  const tz = getActiveTimezone()
  if (tz === 'system') {
    return dayjs.unix(ts).format(format)
  }
  const p = getZonedDateParts(ts, tz)
  const localProxy = new Date(p.year, p.month - 1, p.day, p.hour, p.minute, p.second)
  return dayjs(localProxy).format(format)
}

/**
 * 格式化日期范围（支持自定义格式）
 * @param startTs 开始时间戳（秒）
 * @param endTs 结束时间戳（秒）
 * @param format 日期格式，默认 'YYYY/MM/DD'
 * @param separator 分隔符，默认 ' - '
 */
export function formatDateRange(
  startTs: number,
  endTs: number,
  format: string = 'YYYY/MM/DD',
  separator: string = ' - '
): string {
  const start = formatWithDayjs(startTs, format)
  const end = formatWithDayjs(endTs, format)
  if (start === end) {
    return start
  }
  return `${start}${separator}${end}`
}

/**
 * 按指定语言环境格式化日期（默认长日期）
 * @param ts Unix 时间戳（秒）
 * @param locale 语言环境（如 zh-CN / en-US / ja-JP）
 */
export function formatLocalizedDate(ts: number, locale: string): string {
  const tz = getActiveTimezone()
  return new Intl.DateTimeFormat(locale, {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
    ...(tz !== 'system' ? { timeZone: tz } : {}),
  }).format(new Date(ts * 1000))
}
