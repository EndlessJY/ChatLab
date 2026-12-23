/**
 * Local FTS5 full-text search index over ChatLab SQLite sessions.
 *
 * Stored in an isolated `<systemDir>/wechat-bridge/fts5.db` database so it never alters
 * ChatLab session schemas (preserving schema_version = 10) and never competes with any
 * external WeChatExport.app process for index locks.
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import Database from 'better-sqlite3'
import { getSessionMeta, isChatSessionDb } from '@openchatlab/core'
import { appLogger } from '../logging/app-logger'
import type { DatabaseManager } from '../database-manager'
import type { FtsSearchHit } from './types'

export interface FtsIndexStatus {
  ready: boolean
  indexedSessions: number
  indexedMessages: number
  building: boolean
  progress: number
  lastBuiltAt: number | null
  error: string | null
}

export interface FtsSearchOptions {
  query: string
  sessionId?: string
  senderKeyword?: string
  messageType?: number
  startTs?: number
  endTs?: number
  limit?: number
  offset?: number
}

/**
 * Segment CJK text into space-separated bigrams alongside original tokens so SQLite FTS5
 * `unicode61` achieves accurate Chinese substring recall without requiring external ICU plugins.
 */
export function buildSearchTokens(text: string): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (!clean) return ''
  const cjkRuns = clean.match(/[\u4e00-\u9fff\u3400-\u4dbf]{2,}/g) ?? []
  const extras: string[] = []
  for (const run of cjkRuns) {
    for (let i = 0; i < run.length; i++) {
      extras.push(run[i])
      if (i + 1 < run.length) extras.push(run.slice(i, i + 2))
    }
  }
  return extras.length > 0 ? `${clean} ${extras.join(' ')}` : clean
}

function buildFtsMatchQuery(rawQuery: string): string {
  const clean = rawQuery.replace(/["'*^():-]/g, ' ').trim()
  if (!clean) return ''
  const parts = clean.split(/\s+/).filter(Boolean)
  const terms: string[] = []
  for (const part of parts) {
    if (/^[\u4e00-\u9fff\u3400-\u4dbf]+$/.test(part)) {
      if (part.length <= 2) {
        terms.push(`"${part}"`)
      } else {
        for (let i = 0; i < part.length - 1; i++) {
          terms.push(`"${part.slice(i, i + 2)}"`)
        }
      }
    } else {
      terms.push(`"${part}"*`)
    }
  }
  return terms.join(' AND ')
}

function makeSnippet(content: string, query: string, maxLen = 120): string {
  if (!content) return ''
  const lower = content.toLowerCase()
  const q = query.trim().toLowerCase()
  const idx = q ? lower.indexOf(q) : -1
  if (idx < 0) {
    return content.length > maxLen ? `${content.slice(0, maxLen)}…` : content
  }
  const start = Math.max(0, idx - 32)
  const end = Math.min(content.length, idx + q.length + 64)
  return `${start > 0 ? '…' : ''}${content.slice(start, end)}${end < content.length ? '…' : ''}`
}

export class ChatLabFtsService {
  private readonly dbPath: string
  private readonly dbManager: DatabaseManager
  private readonly nativeBinding?: string
  private ftsDb: Database.Database | null = null
  private building = false
  private progress = 0
  private lastError: string | null = null

  constructor(systemDir: string, dbManager: DatabaseManager, nativeBinding?: string) {
    const dir = path.join(systemDir, 'wechat-bridge')
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    this.dbPath = path.join(dir, 'fts5.db')
    this.dbManager = dbManager
    this.nativeBinding = nativeBinding
  }

  private openFtsDb(): Database.Database {
    if (this.ftsDb && this.ftsDb.open) return this.ftsDb
    const db = this.nativeBinding
      ? new Database(this.dbPath, { nativeBinding: this.nativeBinding })
      : new Database(this.dbPath)
    db.pragma('journal_mode = WAL')
    db.pragma('synchronous = NORMAL')
    db.exec(`
      CREATE TABLE IF NOT EXISTS fts_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS fts_docs (
        doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        session_name TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        platform_message_id TEXT,
        ts INTEGER NOT NULL,
        msg_type INTEGER NOT NULL,
        sender_name TEXT NOT NULL,
        sender_platform_id TEXT NOT NULL,
        content TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_fts_docs_session ON fts_docs(session_id, ts);
      CREATE INDEX IF NOT EXISTS idx_fts_docs_type_ts ON fts_docs(msg_type, ts);
      CREATE VIRTUAL TABLE IF NOT EXISTS fts_messages USING fts5(
        tokens,
        sender_name,
        tokenize='unicode61'
      );
    `)
    this.ftsDb = db
    return db
  }

  close(): void {
    try {
      this.ftsDb?.close()
    } catch {
      /* ignore */
    }
    this.ftsDb = null
  }

  getStatus(): FtsIndexStatus {
    try {
      const db = this.openFtsDb()
      const msgRow = db.prepare('SELECT COUNT(*) as cnt FROM fts_docs').get() as { cnt: number }
      const sessRow = db.prepare('SELECT COUNT(DISTINCT session_id) as cnt FROM fts_docs').get() as { cnt: number }
      const metaRow = db.prepare("SELECT value FROM fts_meta WHERE key = 'last_built_at'").get() as
        | { value: string }
        | undefined
      return {
        ready: msgRow.cnt > 0,
        indexedSessions: sessRow.cnt,
        indexedMessages: msgRow.cnt,
        building: this.building,
        progress: this.progress,
        lastBuiltAt: metaRow ? Number(metaRow.value) : null,
        error: this.lastError,
      }
    } catch (err) {
      return {
        ready: false,
        indexedSessions: 0,
        indexedMessages: 0,
        building: this.building,
        progress: this.progress,
        lastBuiltAt: null,
        error: err instanceof Error ? err.message : String(err),
      }
    }
  }

  rebuildIndex(sessionIds?: string[]): FtsIndexStatus {
    if (this.building) return this.getStatus()
    this.building = true
    this.progress = 0
    this.lastError = null

    try {
      const fts = this.openFtsDb()
      const targets = sessionIds?.length ? sessionIds : this.dbManager.listSessionIds()

      if (!sessionIds?.length) {
        fts.exec('DELETE FROM fts_messages; DELETE FROM fts_docs;')
      } else {
        const delFts = fts.prepare(
          'DELETE FROM fts_messages WHERE rowid IN (SELECT doc_id FROM fts_docs WHERE session_id = ?)'
        )
        const delDocs = fts.prepare('DELETE FROM fts_docs WHERE session_id = ?')
        for (const sid of targets) {
          delFts.run(sid)
          delDocs.run(sid)
        }
      }

      const insertDoc = fts.prepare(`
        INSERT INTO fts_docs (
          session_id, session_name, message_id, platform_message_id, ts, msg_type, sender_name, sender_platform_id, content
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
      `)
      const insertFts = fts.prepare(`
        INSERT INTO fts_messages (rowid, tokens, sender_name) VALUES (?, ?, ?)
      `)

      const batchInsert = fts.transaction(
        (
          sid: string,
          sessionName: string,
          rows: Array<{
            id: number
            platform_message_id: string | null
            ts: number
            type: number
            content: string
            sender_name: string
            platform_id: string
          }>
        ) => {
          for (const row of rows) {
            const content = row.content?.trim()
            if (!content) continue
            const tokens = buildSearchTokens(content)
            const info = insertDoc.run(
              sid,
              sessionName,
              row.id,
              row.platform_message_id,
              row.ts,
              row.type,
              row.sender_name,
              row.platform_id,
              content
            )
            insertFts.run(info.lastInsertRowid, tokens, row.sender_name)
          }
        }
      )

      for (let i = 0; i < targets.length; i++) {
        const sid = targets[i]
        try {
          const db = this.dbManager.openReadonly(sid)
          if (!db || !isChatSessionDb(db)) continue
          const meta = getSessionMeta(db)
          const sessionName = meta?.name || sid
          const rows = db
            .prepare(
              `SELECT msg.id, msg.platform_message_id, msg.ts, msg.type, msg.content,
                      COALESCE(m.group_nickname, m.account_name, m.platform_id) as sender_name,
                      m.platform_id
               FROM message msg
               JOIN member m ON msg.sender_id = m.id
               WHERE msg.content IS NOT NULL AND LENGTH(TRIM(msg.content)) > 0`
            )
            .all() as Array<{
            id: number
            platform_message_id: string | null
            ts: number
            type: number
            content: string
            sender_name: string
            platform_id: string
          }>
          batchInsert(sid, sessionName, rows)
        } catch (err) {
          appLogger.warn('wechat-bridge', `Skipping session ${sid} during FTS5 build: ${err}`)
        }
        this.progress = Math.round(((i + 1) / Math.max(1, targets.length)) * 100)
      }

      fts
        .prepare("INSERT OR REPLACE INTO fts_meta (key, value) VALUES ('last_built_at', ?)")
        .run(String(Math.floor(Date.now() / 1000)))
      this.progress = 100
      return this.getStatus()
    } catch (err) {
      this.lastError = err instanceof Error ? err.message : String(err)
      throw err
    } finally {
      this.building = false
    }
  }

  clearIndex(): void {
    const fts = this.openFtsDb()
    fts.exec('DELETE FROM fts_messages; DELETE FROM fts_docs; DELETE FROM fts_meta;')
  }

  search(options: FtsSearchOptions): { total: number; hits: FtsSearchHit[]; tookMs: number } {
    const t0 = Date.now()
    const rawQuery = options.query.trim()
    const limit = Math.min(200, Math.max(1, options.limit ?? 50))
    const offset = Math.max(0, options.offset ?? 0)
    const fts = this.openFtsDb()

    const where: string[] = []
    const params: unknown[] = []

    const matchExpr = buildFtsMatchQuery(rawQuery)
    let fromClause = 'FROM fts_docs d'
    if (matchExpr) {
      fromClause = 'FROM fts_messages JOIN fts_docs d ON d.doc_id = fts_messages.rowid'
      where.push('fts_messages MATCH ?')
      params.push(matchExpr)
    }

    if (options.sessionId) {
      where.push('d.session_id = ?')
      params.push(options.sessionId)
    }
    if (options.senderKeyword?.trim()) {
      where.push('d.sender_name LIKE ?')
      params.push(`%${options.senderKeyword.trim()}%`)
    }
    if (typeof options.messageType === 'number') {
      where.push('d.msg_type = ?')
      params.push(options.messageType)
    }
    if (typeof options.startTs === 'number') {
      where.push('d.ts >= ?')
      params.push(options.startTs)
    }
    if (typeof options.endTs === 'number') {
      where.push('d.ts <= ?')
      params.push(options.endTs)
    }

    const whereSql = where.length > 0 ? `WHERE ${where.join(' AND ')}` : ''
    const totalRow = fts.prepare(`SELECT COUNT(*) as cnt ${fromClause} ${whereSql}`).get(...params) as { cnt: number }

    const rows = fts
      .prepare(
        `SELECT d.session_id, d.session_name, d.message_id, d.platform_message_id, d.ts, d.msg_type,
                d.sender_name, d.sender_platform_id, d.content
         ${fromClause}
         ${whereSql}
         ORDER BY d.ts DESC
         LIMIT ? OFFSET ?`
      )
      .all(...params, limit, offset) as Array<{
      session_id: string
      session_name: string
      message_id: number
      platform_message_id: string | null
      ts: number
      msg_type: number
      sender_name: string
      sender_platform_id: string
      content: string
    }>

    // Verify exact substring match for CJK queries >= 3 chars to avoid bigram false positives
    const lowerQ = rawQuery.toLowerCase()
    const hits: FtsSearchHit[] = rows
      .filter(
        (r) => !lowerQ || r.content.toLowerCase().includes(lowerQ) || r.sender_name.toLowerCase().includes(lowerQ)
      )
      .map((r) => ({
        sessionId: r.session_id,
        sessionName: r.session_name,
        messageId: r.message_id,
        platformMessageId: r.platform_message_id,
        ts: r.ts,
        type: r.msg_type,
        senderName: r.sender_name,
        senderPlatformId: r.sender_platform_id,
        content: r.content,
        snippet: makeSnippet(r.content, rawQuery),
      }))

    return {
      total: totalRow?.cnt ?? hits.length,
      hits,
      tookMs: Date.now() - t0,
    }
  }
}
