/**
 * Multi-step batch export center supporting 7 formats:
 * HTML (styled offline single-page), Markdown, JSON, CSV (UTF-8 BOM), TXT, PDF, and ChatLab JSONL.
 *
 * Uses ChatLab's native SQLite databases + configured timezone (default Asia/Shanghai).
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import { randomBytes } from 'node:crypto'
import {
  formatZonedDate,
  formatZonedFullDateTime,
  getActiveTimezone,
  getSessionMeta,
  messageTypeToString,
  normalizeTimezone,
} from '@openchatlab/core'
import { MessageType } from '@openchatlab/shared-types'
import { appLogger } from '../logging/app-logger'
import type { DatabaseManager } from '../database-manager'
import { resolveDefaultExportDir, type WeChatBridgeStore } from './bridge-store'
import type { BatchExportFormat, BatchExportJob, BatchExportRequest } from './types'

export type PdfRendererFn = (htmlContent: string, outputPdfPath: string) => Promise<void>

interface ExportRow {
  id: number
  sender_id: number
  ts: number
  type: number
  content: string | null
  platform_message_id: string | null
  reply_to_message_id: string | null
  sender_name: string
  sender_platform_id: string
}

function sanitizeFileName(name: string): string {
  const cleaned = [...name]
    .map((ch) => (ch.charCodeAt(0) < 32 || /[\\/:*?"<>|]/.test(ch) ? '_' : ch))
    .join('')
    .trim()
  return cleaned.slice(0, 80) || 'chat'
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function escapeCsvCell(value: string): string {
  const str = String(value ?? '')
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`
  }
  return str
}

function typeLabelZh(type: number): string {
  const map: Record<number, string> = {
    [MessageType.TEXT]: '文本',
    [MessageType.IMAGE]: '图片',
    [MessageType.VOICE]: '语音',
    [MessageType.VIDEO]: '视频',
    [MessageType.FILE]: '文件',
    [MessageType.EMOJI]: '表情',
    [MessageType.LINK]: '链接',
    [MessageType.LOCATION]: '位置',
    [MessageType.RED_PACKET]: '红包',
    [MessageType.TRANSFER]: '转账',
    [MessageType.POKE]: '拍一拍',
    [MessageType.CALL]: '音视频通话',
    [MessageType.SHARE]: '分享',
    [MessageType.REPLY]: '引用回复',
    [MessageType.FORWARD]: '合并转发',
    [MessageType.CONTACT]: '名片',
    [MessageType.SYSTEM]: '系统消息',
    [MessageType.RECALL]: '撤回',
  }
  return map[type] ?? '其他'
}

export function renderStyledHtml(params: {
  sessionName: string
  platform: string
  chatType: string
  ownerId: string | null
  timezone: string
  rows: ExportRow[]
}): string {
  const { sessionName, platform, chatType, ownerId, timezone, rows } = params
  const exportedAt = formatZonedFullDateTime(Math.floor(Date.now() / 1000), timezone)
  const parts: string[] = []
  let lastDate = ''

  for (const row of rows) {
    const dateKey = formatZonedDate(row.ts, timezone)
    const timeStr = formatZonedFullDateTime(row.ts, timezone).slice(11, 16)
    if (dateKey !== lastDate) {
      parts.push(`<div class="day-divider"><span>${escapeHtml(dateKey)}</span></div>`)
      lastDate = dateKey
    }
    const isSystem = row.type === MessageType.SYSTEM || row.type === MessageType.RECALL || row.type === MessageType.POKE
    if (isSystem) {
      parts.push(
        `<div class="sys-msg"><span>${escapeHtml(timeStr)} · ${escapeHtml(row.content || typeLabelZh(row.type))}</span></div>`
      )
      continue
    }
    const isSelf = Boolean(ownerId && row.sender_platform_id === ownerId)
    const side = isSelf ? 'self' : 'other'
    const typeBadge =
      row.type !== MessageType.TEXT ? `<span class="badge">${escapeHtml(typeLabelZh(row.type))}</span>` : ''
    const bodyHtml = escapeHtml(row.content || `[${typeLabelZh(row.type)}]`).replace(/\n/g, '<br>')
    parts.push(`
      <div class="msg-row ${side}">
        <div class="meta">
          <span class="sender">${escapeHtml(row.sender_name)}</span>
          <span class="time">${escapeHtml(timeStr)}</span>
          ${typeBadge}
        </div>
        <div class="bubble">${bodyHtml}</div>
      </div>
    `)
  }

  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escapeHtml(sessionName)} - 聊天记录导出</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f5f6fa;color:#1f2329;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;line-height:1.6}
.container{max-width:860px;margin:28px auto;padding:0 18px 48px}
.header{background:linear-gradient(135deg,#fff,#fdf2f8);border:1px solid #f1d4e5;border-radius:16px;padding:22px 24px;margin-bottom:20px;box-shadow:0 4px 16px rgba(15,23,42,.04)}
.header h1{margin:0 0 8px;font-size:20px;color:#111827}
.header .sub{font-size:13px;color:#6b7280;display:flex;flex-wrap:wrap;gap:14px}
.day-divider{text-align:center;margin:22px 0 12px}
.day-divider span{display:inline-block;padding:3px 12px;border-radius:999px;background:#e5e7eb;color:#4b5563;font-size:12px}
.sys-msg{text-align:center;margin:10px 0}
.sys-msg span{display:inline-block;padding:3px 10px;border-radius:8px;background:rgba(0,0,0,.05);color:#6b7280;font-size:12px}
.msg-row{display:flex;flex-direction:column;margin-bottom:12px;max-width:78%}
.msg-row.self{margin-left:auto;align-items:flex-end}
.msg-row.other{margin-right:auto;align-items:flex-start}
.meta{font-size:11px;color:#6b7280;margin-bottom:4px;display:flex;gap:8px;align-items:center}
.badge{background:#fce7f3;color:#be185d;padding:1px 6px;border-radius:4px;font-size:10px}
.bubble{padding:10px 14px;border-radius:14px;font-size:14px;word-break:break-word;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.msg-row.other .bubble{background:#fff;border:1px solid #e5e7eb;border-top-left-radius:4px}
.msg-row.self .bubble{background:#dcfce7;border:1px solid #bbf7d0;border-top-right-radius:4px}
@media print{body{background:#fff}.container{margin:0;max-width:none}.header{box-shadow:none}}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>${escapeHtml(sessionName)}</h1>
    <div class="sub">
      <span>平台：${escapeHtml(platform)}</span>
      <span>类型：${chatType === 'group' ? '群聊' : '私聊'}</span>
      <span>消息数：${rows.length}</span>
      <span>时区：${escapeHtml(timezone)}</span>
      <span>导出时间：${escapeHtml(exportedAt)}</span>
    </div>
  </div>
  ${parts.join('\n')}
</div>
</body>
</html>`
}

export class WeChatBatchExportService {
  private readonly dbManager: DatabaseManager
  private readonly store: WeChatBridgeStore
  private readonly renderPdf?: PdfRendererFn
  private readonly jobs = new Map<string, BatchExportJob>()
  private readonly cancelFlags = new Set<string>()

  constructor(dbManager: DatabaseManager, store: WeChatBridgeStore, renderPdf?: PdfRendererFn) {
    this.dbManager = dbManager
    this.store = store
    this.renderPdf = renderPdf
  }

  getJob(jobId: string): BatchExportJob | null {
    return this.jobs.get(jobId) ?? null
  }

  listJobs(): BatchExportJob[] {
    return [...this.jobs.values()].sort((a, b) => b.createdAt - a.createdAt)
  }

  cancelJob(jobId: string): boolean {
    const job = this.jobs.get(jobId)
    if (!job || job.status !== 'running') return false
    this.cancelFlags.add(jobId)
    return true
  }

  startBatchExport(req: BatchExportRequest): BatchExportJob {
    const outDir = resolveDefaultExportDir(req.outDir || this.store.getConfig().defaultExportDir)
    fs.mkdirSync(outDir, { recursive: true, mode: 0o700 })

    const jobId = `exp_${randomBytes(6).toString('hex')}`
    const job: BatchExportJob = {
      jobId,
      status: 'running',
      format: req.format,
      outDir,
      totalSessions: req.sessionIds.length,
      completedSessions: 0,
      currentSessionName: '',
      files: [],
      createdAt: Math.floor(Date.now() / 1000),
    }
    this.jobs.set(jobId, job)
    void this.runExport(job, req)
    return job
  }

  private async runExport(job: BatchExportJob, req: BatchExportRequest): Promise<void> {
    const tz = normalizeTimezone(req.timezone || getActiveTimezone() || 'Asia/Shanghai')
    try {
      for (const sessionId of req.sessionIds) {
        if (this.cancelFlags.has(job.jobId)) {
          job.status = 'cancelled'
          job.finishedAt = Math.floor(Date.now() / 1000)
          return
        }

        try {
          const db = this.dbManager.openReadonly(sessionId)
          if (!db) throw new Error(`Session database not found: ${sessionId}`)
          const meta = getSessionMeta(db)
          const sessionName = meta?.name || sessionId
          job.currentSessionName = sessionName

          const conds: string[] = []
          const params: unknown[] = []
          if (!req.allTime) {
            if (typeof req.startTs === 'number') {
              conds.push('msg.ts >= ?')
              params.push(req.startTs)
            }
            if (typeof req.endTs === 'number') {
              conds.push('msg.ts <= ?')
              params.push(req.endTs)
            }
          }
          const whereSql = conds.length > 0 ? `WHERE ${conds.join(' AND ')}` : ''
          const rows = db
            .prepare(
              `SELECT msg.id, msg.sender_id, msg.ts, msg.type, msg.content,
                      msg.platform_message_id, msg.reply_to_message_id,
                      COALESCE(m.group_nickname, m.account_name, m.platform_id) as sender_name,
                      m.platform_id as sender_platform_id
               FROM message msg
               JOIN member m ON msg.sender_id = m.id
               ${whereSql}
               ORDER BY msg.ts ASC, msg.id ASC`
            )
            .all(...params) as unknown as ExportRow[]

          const baseName = `${sanitizeFileName(sessionName)}_${sessionId.slice(0, 8)}`
          const ext = req.format === 'pdf' && !this.renderPdf ? 'html' : req.format
          const outPath = path.join(job.outDir, `${baseName}.${ext}`)

          await this.writeSingleSession({
            outPath,
            format: req.format,
            sessionName,
            platform: meta?.platform || 'weixin',
            chatType: meta?.type || 'private',
            ownerId: meta?.ownerId ?? null,
            groupId: meta?.groupId ?? null,
            timezone: tz,
            rows,
            db,
          })

          job.files.push({
            sessionId,
            sessionName,
            filePath: outPath,
            messageCount: rows.length,
          })
        } catch (err) {
          const errMsg = err instanceof Error ? err.message : String(err)
          appLogger.error('wechat-bridge', `Batch export failed for session ${sessionId}`, err)
          job.files.push({
            sessionId,
            sessionName: sessionId,
            filePath: '',
            messageCount: 0,
            error: errMsg,
          })
        }
        job.completedSessions++
      }

      job.status = this.cancelFlags.has(job.jobId) ? 'cancelled' : 'completed'
      job.finishedAt = Math.floor(Date.now() / 1000)
    } catch (err) {
      job.status = 'failed'
      job.error = err instanceof Error ? err.message : String(err)
      job.finishedAt = Math.floor(Date.now() / 1000)
    } finally {
      this.cancelFlags.delete(job.jobId)
    }
  }

  private async writeSingleSession(ctx: {
    outPath: string
    format: BatchExportFormat
    sessionName: string
    platform: string
    chatType: string
    ownerId: string | null
    groupId: string | null
    timezone: string
    rows: ExportRow[]
    db: NonNullable<ReturnType<DatabaseManager['openReadonly']>>
  }): Promise<void> {
    const { outPath, format, sessionName, platform, chatType, ownerId, groupId, timezone, rows, db } = ctx

    if (format === 'html' || format === 'pdf') {
      const html = renderStyledHtml({ sessionName, platform, chatType, ownerId, timezone, rows })
      if (format === 'pdf' && this.renderPdf) {
        await this.renderPdf(html, outPath)
        try {
          fs.chmodSync(outPath, 0o600)
        } catch {
          /* ignore */
        }
        return
      }
      fs.writeFileSync(outPath, html, { encoding: 'utf8', mode: 0o600 })
      return
    }

    if (format === 'md') {
      const lines: string[] = [
        `# ${sessionName}`,
        '',
        `- 平台: ${platform}`,
        `- 消息数: ${rows.length}`,
        `- 时区: ${timezone}`,
        '',
      ]
      let lastDate = ''
      for (const row of rows) {
        const dateKey = formatZonedDate(row.ts, timezone)
        const timeStr = formatZonedFullDateTime(row.ts, timezone)
        if (dateKey !== lastDate) {
          lines.push(`## ${dateKey}`, '')
          lastDate = dateKey
        }
        const body = (row.content || `[${typeLabelZh(row.type)}]`).trim()
        lines.push(`**${row.sender_name}** \`${timeStr}\` *(${typeLabelZh(row.type)})*`, '', body, '')
      }
      fs.writeFileSync(outPath, lines.join('\n'), { encoding: 'utf8', mode: 0o600 })
      return
    }

    if (format === 'txt') {
      const lines: string[] = [
        `会话: ${sessionName}`,
        `平台: ${platform} | 消息数: ${rows.length} | 时区: ${timezone}`,
        '============================================================',
        '',
      ]
      for (const row of rows) {
        const timeStr = formatZonedFullDateTime(row.ts, timezone)
        const body = (row.content || `[${typeLabelZh(row.type)}]`).replace(/\r?\n/g, '\n  ')
        lines.push(`[${timeStr}] ${row.sender_name} (${typeLabelZh(row.type)}):`, `  ${body}`, '')
      }
      fs.writeFileSync(outPath, lines.join('\n'), { encoding: 'utf8', mode: 0o600 })
      return
    }

    if (format === 'csv') {
      const header = [
        'timestamp',
        'datetime',
        'sender_id',
        'sender_name',
        'type',
        'type_name',
        'content',
        'platform_message_id',
      ]
      const lines = [header.join(',')]
      for (const row of rows) {
        lines.push(
          [
            String(row.ts),
            formatZonedFullDateTime(row.ts, timezone),
            row.sender_platform_id,
            row.sender_name,
            String(row.type),
            typeLabelZh(row.type),
            row.content ?? '',
            row.platform_message_id ?? '',
          ]
            .map(escapeCsvCell)
            .join(',')
        )
      }
      // UTF-8 BOM ensures Excel opens Chinese CSV without garbled characters.
      fs.writeFileSync(outPath, `\ufeff${lines.join('\r\n')}`, { encoding: 'utf8', mode: 0o600 })
      return
    }

    if (format === 'json') {
      const payload = {
        meta: {
          name: sessionName,
          platform,
          type: chatType,
          ownerId,
          timezone,
          exportedAt: Math.floor(Date.now() / 1000),
          messageCount: rows.length,
        },
        messages: rows.map((row) => ({
          id: row.id,
          platformMessageId: row.platform_message_id,
          timestamp: row.ts,
          datetime: formatZonedFullDateTime(row.ts, timezone),
          sender: row.sender_platform_id,
          senderName: row.sender_name,
          type: row.type,
          typeName: messageTypeToString(row.type),
          content: row.content ?? '',
        })),
      }
      fs.writeFileSync(outPath, JSON.stringify(payload, null, 2), { encoding: 'utf8', mode: 0o600 })
      return
    }

    // ChatLab JSONL v0.0.2
    const members = db.prepare('SELECT platform_id, account_name, group_nickname, avatar FROM member').all() as Array<{
      platform_id: string
      account_name: string | null
      group_nickname: string | null
      avatar: string | null
    }>

    const lines: string[] = [
      JSON.stringify({
        _type: 'header',
        chatlab: {
          version: '0.0.2',
          exportedAt: Math.floor(Date.now() / 1000),
          generator: 'ChatLab-BatchExport',
        },
        meta: {
          name: sessionName,
          platform,
          type: chatType,
          ...(ownerId ? { ownerId } : {}),
          ...(groupId ? { groupId } : {}),
        },
      }),
    ]
    for (const m of members) {
      lines.push(
        JSON.stringify({
          _type: 'member',
          platformId: m.platform_id,
          accountName: m.account_name || m.platform_id,
          ...(m.group_nickname ? { groupNickname: m.group_nickname } : {}),
        })
      )
    }
    for (const row of rows) {
      lines.push(
        JSON.stringify({
          _type: 'message',
          sender: row.sender_platform_id,
          accountName: row.sender_name,
          timestamp: row.ts,
          type: row.type,
          content: row.content ?? '',
          ...(row.platform_message_id ? { platformMessageId: row.platform_message_id } : {}),
          ...(row.reply_to_message_id ? { replyToMessageId: row.reply_to_message_id } : {}),
        })
      )
    }
    fs.writeFileSync(outPath, `${lines.join('\n')}\n`, { encoding: 'utf8', mode: 0o600 })
  }
}
