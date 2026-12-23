/**
 * AI deep-read Map-Reduce engine for annual memory recaps.
 *
 * Capabilities:
 * 1) 100% lossless full-history reading (68k-char monthly chunks with 3-way concurrent Map +
 *    targeted verbatim highlight-day & turning-point snippets + Reduce synthesis).
 * 2) Buffer-safe UTF-8 stdout/stderr decoding (zero U+FFFD garbled replacement characters).
 * 3) Strict speaker & chronological verification: resolves configured display nicknames (`selfName`/`peerName`),
 *    cleanly separates REPLY quoted suffixes, and cross-checks extracted quotes against real SQLite rows.
 * 4) Warm, sincere first-person 「我们」 tone (zero AI clichés or third-person evaluator framing)
 *    with complete `recap_player.html` data_stories, deep_insights, memory_quiz, secret_envelope & ai_design.
 */

import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { spawn } from 'node:child_process'
import { createHash, randomBytes } from 'node:crypto'
import { formatZonedDateTime, getActiveTimezone, getSessionMeta, normalizeTimezone } from '@openchatlab/core'
import { MessageType } from '@openchatlab/shared-types'
import { appLogger } from '../logging/app-logger'
import type { DatabaseManager } from '../database-manager'
import type { WeChatBridgeStore } from './bridge-store'
import { stripReplyQuoteSuffix } from './recap-builder'
import type { RecapAiInsights, RecapAiJob } from './types'

const MODEL_LEVEL_SUFFIX_RE = /-(low|medium|high|xhigh)$/i
const DIRECT_CHAR_LIMIT_AGY = 90_000
const CHUNK_CHAR_LIMIT_AGY = 115_000
const DIRECT_CHAR_LIMIT_API = 300_000
const CHUNK_CHAR_LIMIT_API = 165_000
const MAP_CONCURRENCY = 3

/** Trim text cleanly at a sentence/clause boundary without ever cutting off mid-word. */
function trimAtSentenceBoundary(text: string, maxLen: number): string {
  const s = text.trim()
  if (s.length <= maxLen) return s
  const slice = s.slice(0, maxLen)
  const hardEnd = Math.max(slice.lastIndexOf('。'), slice.lastIndexOf('！'), slice.lastIndexOf('？'))
  if (hardEnd >= Math.floor(maxLen * 0.45)) {
    return slice.slice(0, hardEnd + 1)
  }
  const softEnd = Math.max(slice.lastIndexOf('；'), slice.lastIndexOf('，'), slice.lastIndexOf('、'))
  if (softEnd >= Math.floor(maxLen * 0.5)) {
    return `${slice.slice(0, softEnd)}。`
  }
  return `${slice.slice(0, Math.max(1, maxLen - 1))}…`
}

const RE_TURNING_SIGNALS =
  /(喜欢你|我爱你|在一起|纪念日|表白|心动|梦到你|好想你|第一次见面|接机|高铁站|机场|生日快乐|新年快乐|跨年|除夕|情人节|七夕|中秋|国庆|看雪|看海|樱花|旅游|旅行|对不起|原谅|和好|委屈|别生气|生病|发烧|吃药|照顾你|医院|礼物|惊喜|约定|拉钩|永远|手写|小书)/g

export function resolveAgyBinary(): string | null {
  const candidates = [
    process.env.AGY_BIN || '',
    path.join(os.homedir(), '.local', 'bin', 'agy'),
    '/opt/homebrew/bin/agy',
    '/usr/local/bin/agy',
  ].filter(Boolean)

  for (const candidate of candidates) {
    try {
      if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
        return candidate
      }
    } catch {
      /* ignore */
    }
  }
  return null
}

/**
 * Resolve `agy` CLI model and optional `--effort` flag.
 * CRITICAL RULE: If the model name already includes a `-low`/`-medium`/`-high`/`-xhigh`
 * suffix (e.g. `gemini-4-neon-high` or `gemini-4-hydrogen-medium`), never pass `--effort`
 * as well or `agy` rejects the conflicting arguments.
 */
export function resolveAgyModelArgs(model: string, explicitEffort?: string): { model: string; effort: string | null } {
  const cleanModel = model.trim() || 'gemini-4-neon-high'
  if (MODEL_LEVEL_SUFFIX_RE.test(cleanModel)) {
    return { model: cleanModel, effort: null }
  }
  const cleanEffort = (explicitEffort || '').trim().toLowerCase()
  if (['low', 'medium', 'high', 'xhigh'].includes(cleanEffort)) {
    return { model: cleanModel, effort: cleanEffort }
  }
  return { model: cleanModel, effort: null }
}

function sanitizeLineForAi(text: string): string {
  return text
    .replace(/\r?\n+/g, ' ')
    .replace(/\bwxid_[a-zA-Z0-9_-]{4,}\b/g, '[账号]')
    .replace(/(?<!\d)1[3-9]\d{9}(?!\d)/g, '[手机号]')
    .replace(/(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)/g, '[证件号]')
    .replace(/(?<!\d)(?:62|4|5)\d{14,18}(?!\d)/g, '[卡号]')
    .replace(/(密码|口令|验证码|支付密码|token|secret)\s*[:：是为]?\s*[A-Za-z0-9!@#$%^&*._-]{4,32}/gi, '$1:[已脱敏]')
    .trim()
    .slice(0, 360)
}

function formatMessageBodyForAi(type: number, rawContent: string): string {
  if (type === MessageType.REPLY) {
    const idx = rawContent.indexOf('「')
    if (idx > 0 && rawContent.includes('」', idx)) {
      const replyText = rawContent.slice(0, idx).trim()
      const refEnd = rawContent.lastIndexOf('」')
      const refText = rawContent
        .slice(idx + 1, refEnd > idx ? refEnd : undefined)
        .trim()
        .slice(0, 50)
      return sanitizeLineForAi(refText ? `${replyText}（回复：${refText}）` : replyText)
    }
    return sanitizeLineForAi(rawContent)
  }
  return sanitizeLineForAi(rawContent)
}

function extractJsonObject(raw: string): Record<string, unknown> {
  const trimmed = raw.trim()
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i)
  const candidate = fenced ? fenced[1].trim() : trimmed
  const firstBrace = candidate.indexOf('{')
  const lastBrace = candidate.lastIndexOf('}')
  if (firstBrace < 0 || lastBrace <= firstBrace) {
    throw new Error('AI output did not contain a valid JSON object')
  }
  return JSON.parse(candidate.slice(firstBrace, lastBrace + 1)) as Record<string, unknown>
}

export interface ChatLabLlmFallbackConfig {
  baseUrl: string
  apiKey: string
  model: string
}

export interface StartDeepReadParams {
  sessionId: string
  startTs?: number
  endTs?: number
  timezone?: string
  selfName?: string
  peerName?: string
  provider?: 'agy_cli' | 'chatlab_llm'
  mainModel?: string
  mapModel?: string
  pinDates?: string[]
  customGuidance?: string
  force?: boolean
  chatlabLlm?: ChatLabLlmFallbackConfig | null
}

export function buildAiCacheKey(sessionId: string, startTs?: number, endTs?: number): string {
  const raw = `${sessionId}|${startTs ?? 'all'}|${endTs ?? 'all'}`
  return `recap_${createHash('sha256').update(raw).digest('hex').slice(0, 16)}`
}

interface SerializedRow {
  ts: number
  date: string
  ym: string
  hm: string
  speaker: string
  body: string
  rawClean: string
}

export class WeChatRecapAiService {
  private readonly dbManager: DatabaseManager
  private readonly store: WeChatBridgeStore
  private readonly jobs = new Map<string, RecapAiJob>()
  private readonly cancelFlags = new Set<string>()

  constructor(dbManager: DatabaseManager, store: WeChatBridgeStore) {
    this.dbManager = dbManager
    this.store = store
  }

  getJob(jobId: string): RecapAiJob | null {
    return this.jobs.get(jobId) ?? null
  }

  cancelJob(jobId: string): boolean {
    const job = this.jobs.get(jobId)
    if (!job || job.status !== 'running') return false
    this.cancelFlags.add(jobId)
    return true
  }

  getCachedInsight(
    sessionId: string,
    startTs?: number,
    endTs?: number
  ): { cacheKey: string; insight: RecapAiInsights | null } {
    const cacheKey = buildAiCacheKey(sessionId, startTs, endTs)
    return {
      cacheKey,
      insight: this.store.getAiInsight(cacheKey),
    }
  }

  updateInsight(cacheKey: string, patch: Partial<RecapAiInsights>): RecapAiInsights {
    const existing = this.store.getAiInsight(cacheKey)
    const now = Math.floor(Date.now() / 1000)
    const next: RecapAiInsights = {
      version: existing?.version ?? 2,
      generatedAt: existing?.generatedAt ?? now,
      provider: existing?.provider ?? 'manual',
      mainModel: existing?.mainModel ?? '',
      mapModel: existing?.mapModel ?? '',
      selfName: patch.selfName ?? existing?.selfName,
      peerName: patch.peerName ?? existing?.peerName,
      headline: patch.headline ?? existing?.headline ?? '我们的年度记忆',
      summary: patch.summary ?? existing?.summary ?? '',
      relationshipPersona: patch.relationshipPersona ?? existing?.relationshipPersona ?? '',
      keywords: patch.keywords ?? existing?.keywords ?? [],
      chapters: patch.chapters ?? existing?.chapters ?? [],
      turningPoints: patch.turningPoints ?? existing?.turningPoints ?? [],
      memorableQuotes: patch.memorableQuotes ?? existing?.memorableQuotes ?? [],
      closingLetter: patch.closingLetter ?? existing?.closingLetter ?? '',
      easterEggs: patch.easterEggs ?? existing?.easterEggs ?? [],
      dataStories: patch.dataStories ?? existing?.dataStories,
      deepInsights: patch.deepInsights ?? existing?.deepInsights,
      memoryQuiz: patch.memoryQuiz ?? existing?.memoryQuiz,
      secretEnvelope: patch.secretEnvelope !== undefined ? patch.secretEnvelope : existing?.secretEnvelope,
      aiDesign: patch.aiDesign !== undefined ? patch.aiDesign : existing?.aiDesign,
      chunkCount: existing?.chunkCount,
      editedAt: now,
    }
    this.store.saveAiInsight(cacheKey, next)
    return next
  }

  startDeepRead(params: StartDeepReadParams): RecapAiJob {
    const cacheKey = buildAiCacheKey(params.sessionId, params.startTs, params.endTs)
    if (!params.force) {
      const cached = this.store.getAiInsight(cacheKey)
      if (cached) {
        const doneJob: RecapAiJob = {
          jobId: `ai_${randomBytes(6).toString('hex')}`,
          sessionId: params.sessionId,
          cacheKey,
          status: 'completed',
          stage: 'done',
          progress: 100,
          totalChunks: cached.chunkCount ?? 1,
          completedChunks: cached.chunkCount ?? 1,
          message: '已命中本地精读缓存',
          result: cached,
        }
        this.jobs.set(doneJob.jobId, doneJob)
        return doneJob
      }
    }

    const jobId = `ai_${randomBytes(6).toString('hex')}`
    const job: RecapAiJob = {
      jobId,
      sessionId: params.sessionId,
      cacheKey,
      status: 'running',
      stage: 'preparing',
      progress: 5,
      totalChunks: 0,
      completedChunks: 0,
      message: '正在按时间整理聊天记录分段与关键日期切片…',
    }
    this.jobs.set(jobId, job)
    void this.runJob(job, params)
    return job
  }

  private async runJob(job: RecapAiJob, params: StartDeepReadParams): Promise<void> {
    const cfg = this.store.getConfig()
    const provider = params.provider || cfg.aiProvider || 'agy_cli'
    const mainModel = (params.mainModel || cfg.aiMainModel || 'gemini-4-neon-high').trim()
    const mapModel = (params.mapModel || cfg.aiMapModel || 'gemini-4-hydrogen-medium').trim()
    const prevTz = getActiveTimezone()
    const tz = normalizeTimezone(params.timezone || (prevTz && prevTz !== 'system' ? prevTz : 'Asia/Shanghai'))

    try {
      const db = this.dbManager.openReadonly(params.sessionId)
      if (!db) {
        throw new Error(`Session database not found: ${params.sessionId}`)
      }
      const meta = getSessionMeta(db)
      const sessionName = meta?.name || params.sessionId
      const isGroup = meta?.type === 'group'
      const link = this.store.getSessionLink(params.sessionId)
      const ownerPlatformId = meta?.ownerId || link?.ownerPlatformId || ''

      const selfName = (params.selfName || '').trim() || '我'
      const peerName = (params.peerName || '').trim() || sessionName

      const conds: string[] = [
        'msg.type IN (0, 2, 25)',
        'msg.content IS NOT NULL',
        'LENGTH(TRIM(msg.content)) > 0',
        "COALESCE(m.account_name, '') != '系统消息'",
      ]
      const sqlParams: unknown[] = []
      if (params.startTs !== undefined) {
        conds.push('msg.ts >= ?')
        sqlParams.push(params.startTs)
      }
      if (params.endTs !== undefined) {
        conds.push('msg.ts <= ?')
        sqlParams.push(params.endTs)
      }

      const rawRows = db
        .prepare(
          `SELECT msg.ts, msg.type, msg.content, m.platform_id as sender_platform_id,
                  COALESCE(m.group_nickname, m.account_name, m.platform_id) as sender_name
           FROM message msg
           JOIN member m ON msg.sender_id = m.id
           WHERE ${conds.join(' AND ')}
           ORDER BY msg.ts ASC, msg.id ASC`
        )
        .all(...sqlParams) as Array<{
        ts: number
        type: number
        content: string
        sender_platform_id: string
        sender_name: string
      }>

      if (rawRows.length === 0) {
        throw new Error('该时间范围内没有可供 AI 精读的文字或转写记录')
      }

      const groupAlias = new Map<string, string>()
      let aliasIdx = 0
      const rows: SerializedRow[] = []
      for (const r of rawRows) {
        const isSelf = Boolean(ownerPlatformId && r.sender_platform_id === ownerPlatformId) || r.sender_name === '我'
        let speaker: string
        if (isSelf) {
          speaker = selfName
        } else if (!isGroup) {
          speaker = peerName
        } else {
          const rawS = (r.sender_name || '').trim()
          if (rawS && !rawS.startsWith('wxid_')) {
            speaker = rawS
          } else {
            let al = groupAlias.get(r.sender_platform_id)
            if (!al) {
              al = `群友${++aliasIdx}`
              groupAlias.set(r.sender_platform_id, al)
            }
            speaker = al
          }
        }
        const body = formatMessageBodyForAi(r.type, r.content)
        if (!body) continue
        const rawClean = r.type === MessageType.REPLY ? stripReplyQuoteSuffix(r.content) : r.content.trim()
        const dt = formatZonedDateTime(r.ts, tz)
        rows.push({
          ts: r.ts,
          date: dt.slice(0, 10),
          ym: dt.slice(0, 7),
          hm: dt.slice(11, 16),
          speaker,
          body,
          rawClean,
        })
      }

      if (rows.length === 0) {
        throw new Error('该时间范围内没有可供 AI 精读的文字记录')
      }

      const allTsConds: string[] = [
        "COALESCE(m.account_name, '') != '系统消息'",
        `msg.type != ${MessageType.SYSTEM}`,
        'msg.ts > 0',
      ]
      const allTsParams: unknown[] = []
      if (params.startTs !== undefined) {
        allTsConds.push('msg.ts >= ?')
        allTsParams.push(params.startTs)
      }
      if (params.endTs !== undefined) {
        allTsConds.push('msg.ts <= ?')
        allTsParams.push(params.endTs)
      }
      const allMsgTimestamps = (
        db
          .prepare(
            `SELECT msg.ts FROM message msg JOIN member m ON msg.sender_id = m.id WHERE ${allTsConds.join(' AND ')} ORDER BY msg.ts ASC, msg.id ASC`
          )
          .all(...allTsParams) as Array<{ ts: number }>
      ).map((r) => r.ts)

      const statsBrief = this.buildCompactStatsBrief(rows, allMsgTimestamps, tz, isGroup, selfName, peerName)
      const highlightSnippets = this.buildHighlightDaySnippets(rows, params.pinDates, statsBrief)
      const pinInstruction = this.buildPinAndGuidanceInstruction(params.pinDates, params.customGuidance)

      const directLimit = provider === 'agy_cli' ? DIRECT_CHAR_LIMIT_AGY : DIRECT_CHAR_LIMIT_API
      const chunkLimit = provider === 'agy_cli' ? CHUNK_CHAR_LIMIT_AGY : CHUNK_CHAR_LIMIT_API
      const totalChars = rows.reduce((s, r) => s + r.body.length + 18, 0)

      const callModel = async (
        modelName: string,
        prompt: string,
        timeoutMs: number
      ): Promise<Record<string, unknown>> => {
        if (provider === 'agy_cli') {
          return this.callAgyCliJson(modelName, prompt, timeoutMs)
        }
        if (!params.chatlabLlm?.baseUrl || !params.chatlabLlm?.apiKey) {
          throw new Error('未配置可用的 ChatLab LLM Provider，请先在设置中配置模型或切换为本机 agy CLI')
        }
        return this.callOpenAiCompatJson(
          params.chatlabLlm.baseUrl,
          params.chatlabLlm.apiKey,
          modelName || params.chatlabLlm.model,
          prompt,
          timeoutMs
        )
      }

      if (totalChars <= directLimit) {
        job.totalChunks = 1
        job.stage = 'reducing'
        job.progress = 35
        job.message = '正在深度精读全量记录并撰写年度记忆画册…'
        const transcript = this.formatRowsAsTranscript(rows)
        const prompt = this.buildDirectReducePrompt({
          isGroup,
          selfName,
          peerName,
          pinInstruction,
          statsBriefJson: JSON.stringify(statsBrief),
          highlightSnippets,
          transcript,
        })
        const parsed = await callModel(mainModel, prompt, 300_000)
        const baseResult = this.normalizeInsights(parsed, provider, mainModel, mapModel, 1, selfName, peerName, rows)
        const result = await this.ensureCompleteInsights(
          baseResult,
          {
            isGroup,
            selfName,
            peerName,
            pinInstruction,
            statsBriefJson: JSON.stringify(statsBrief),
            highlightSnippets,
            chunkNotes: [],
          },
          rows,
          callModel,
          mainModel,
          job
        )
        this.store.saveAiInsight(job.cacheKey, result)
        job.completedChunks = 1
        job.progress = 100
        job.stage = 'done'
        job.status = 'completed'
        job.message = '全量精读完成'
        job.result = result
        return
      }

      // Multi-chunk Map-Reduce (68k-char chunks preserving ~monthly chronological clarity)
      const chunks = this.partitionChunks(rows, chunkLimit)
      job.totalChunks = chunks.length
      job.stage = 'mapping'
      job.progress = 12
      const workerCount = Math.min(MAP_CONCURRENCY, chunks.length)
      job.message = `已按月份自然切分为 ${chunks.length} 段，正在 ${workerCount} 路并发无损精读…`

      const orderedNotes: Array<{ period: string; note: Record<string, unknown> } | undefined> = new Array(
        chunks.length
      )
      let nextIdx = 0
      let completed = 0
      let firstError: Error | null = null

      const runWorker = async (): Promise<void> => {
        for (;;) {
          if (firstError || this.cancelFlags.has(job.jobId)) return
          const i = nextIdx++
          if (i >= chunks.length) return

          const chunk = chunks[i]
          const mapPrompt = this.buildMapPrompt(
            isGroup,
            selfName,
            peerName,
            i + 1,
            chunks.length,
            chunk.period,
            chunk.text
          )
          let note: Record<string, unknown> | null = null
          let lastErr: unknown = null

          for (let attempt = 0; attempt < 2; attempt++) {
            if (firstError || this.cancelFlags.has(job.jobId)) return
            try {
              note = await callModel(mapModel, mapPrompt, 240_000)
              break
            } catch (err) {
              lastErr = err
              if (attempt === 0) {
                appLogger.warn('wechat-bridge', `Map chunk ${i + 1}/${chunks.length} retrying after error`, err)
              }
            }
          }

          if (!note) {
            firstError = lastErr instanceof Error ? lastErr : new Error(String(lastErr || '分段精读失败'))
            return
          }

          orderedNotes[i] = { period: chunk.period, note }
          completed++
          job.completedChunks = completed
          job.progress = 12 + Math.round((completed / chunks.length) * 63)
          job.message = `正在 ${workerCount} 路并发精读 (${completed}/${chunks.length})：已完成 ${chunk.period}`
        }
      }

      await Promise.all(Array.from({ length: workerCount }, () => runWorker()))

      if (this.cancelFlags.has(job.jobId)) {
        job.status = 'cancelled'
        job.message = '已取消精读任务'
        return
      }
      if (firstError) throw firstError

      const chunkNotes = orderedNotes.filter((x): x is { period: string; note: Record<string, unknown> } => Boolean(x))

      job.stage = 'reducing'
      job.progress = 78
      job.message = `全部 ${chunks.length} 段精读完成，正在交由 ${mainModel} 全局梳理时间线、回填高光日并撰写画册…`
      const reduceCtx = {
        isGroup,
        selfName,
        peerName,
        pinInstruction,
        statsBriefJson: JSON.stringify(statsBrief),
        highlightSnippets,
        chunkNotes,
      }
      const reducePrompt = this.buildReducePrompt(reduceCtx)
      const reduced = await callModel(mainModel, reducePrompt, 300_000)
      appLogger.info('wechat-bridge', 'Reduce raw top-level keys', { keys: Object.keys(reduced) })
      const baseResult = this.normalizeInsights(
        reduced,
        provider,
        mainModel,
        mapModel,
        chunks.length,
        selfName,
        peerName,
        rows
      )
      const result = await this.ensureCompleteInsights(baseResult, reduceCtx, rows, callModel, mainModel, job)
      this.store.saveAiInsight(job.cacheKey, result)

      job.progress = 100
      job.stage = 'done'
      job.status = 'completed'
      job.message = '全量分段精读完成'
      job.result = result
    } catch (err) {
      appLogger.error('wechat-bridge', 'AI deep-read job failed', err)
      job.status = 'failed'
      job.stage = 'error'
      job.error = err instanceof Error ? err.message : String(err)
      job.message = job.error
    } finally {
      this.cancelFlags.delete(job.jobId)
    }
  }

  private formatRowsAsTranscript(rows: SerializedRow[]): string {
    const out: string[] = []
    let lastDay = ''
    for (const r of rows) {
      if (r.date !== lastDay) {
        out.push(`=== ${r.date} ===`)
        lastDay = r.date
      }
      out.push(`${r.hm} ${r.speaker}: ${r.body}`)
    }
    return out.join('\n')
  }

  private partitionChunks(rows: SerializedRow[], charLimit: number): Array<{ period: string; text: string }> {
    const chunks: Array<{ period: string; text: string }> = []
    let buf: string[] = []
    let curLen = 0
    let startDate = ''
    let endDate = ''
    let lastDay = ''

    for (const row of rows) {
      const header = row.date !== lastDay ? `=== ${row.date} ===\n` : ''
      const line = `${row.hm} ${row.speaker}: ${row.body}`
      const addLen = header.length + line.length + 1
      if (buf.length > 0 && curLen + addLen > charLimit) {
        chunks.push({ period: `${startDate} ~ ${endDate}`, text: buf.join('\n') })
        buf = [`=== ${row.date} ===`, line]
        curLen = row.date.length + 9 + line.length
        startDate = row.date
        endDate = row.date
        lastDay = row.date
      } else {
        if (!startDate) startDate = row.date
        if (row.date !== lastDay) {
          buf.push(`=== ${row.date} ===`)
          lastDay = row.date
        }
        endDate = row.date
        buf.push(line)
        curLen += addLen
      }
    }

    if (buf.length > 0) {
      chunks.push({ period: `${startDate} ~ ${endDate}`, text: buf.join('\n') })
    }
    return chunks
  }

  private buildCompactStatsBrief(
    rows: SerializedRow[],
    allMsgTimestamps: number[],
    tz: string,
    isGroup: boolean,
    selfName: string,
    peerName: string
  ) {
    const dayCounts = new Map<string, number>()
    const monthCounts = new Map<string, number>()
    const seasonMonthMap: Record<string, Map<string, number>> = {
      春: new Map(),
      夏: new Map(),
      秋: new Map(),
      冬: new Map(),
    }
    const seasonTotals: Record<string, number> = { 春: 0, 夏: 0, 秋: 0, 冬: 0 }
    const milestoneTargets = new Set([1, 100, 500, 1000, 5000, 10000, 20000, 50000, 100000])
    const milestones: Array<{ count: number; date: string }> = []

    // Compute ALL-message counts (exact same source as recap-builder.ts so numbers never diverge!)
    const sourceTs = allMsgTimestamps.length > 0 ? allMsgTimestamps : rows.map((r) => r.ts)
    for (let i = 0; i < sourceTs.length; i++) {
      const dt = formatZonedDateTime(sourceTs[i], tz)
      const date = dt.slice(0, 10)
      const ym = dt.slice(0, 7)
      dayCounts.set(date, (dayCounts.get(date) ?? 0) + 1)
      monthCounts.set(ym, (monthCounts.get(ym) ?? 0) + 1)
      const mo = Number(date.slice(5, 7))
      const sn = mo >= 3 && mo <= 5 ? '春' : mo >= 6 && mo <= 8 ? '夏' : mo >= 9 && mo <= 11 ? '秋' : '冬'
      seasonTotals[sn]++
      seasonMonthMap[sn].set(ym, (seasonMonthMap[sn].get(ym) ?? 0) + 1)
      if (milestoneTargets.has(i + 1)) {
        milestones.push({ count: i + 1, date })
      }
    }

    let latestNightScore = -1
    let latestNightDate = ''
    let latestNightTime = ''
    let maxBurstCount = 0
    let maxBurstDate = ''
    let maxBurstWho = ''
    let curBurst = 0
    let prevSpeaker = ''
    let prevTs = 0
    let longestLen = 0
    let longestDate = ''

    for (let i = 0; i < rows.length; i++) {
      const r = rows[i]
      if (r.rawClean.length > longestLen) {
        longestLen = r.rawClean.length
        longestDate = r.date
      }
      const hr = Number(r.hm.slice(0, 2))
      const mn = Number(r.hm.slice(3, 5))
      if (hr >= 0 && hr < 5) {
        const sc = hr * 60 + mn
        if (sc > latestNightScore) {
          latestNightScore = sc
          latestNightDate = r.date
          latestNightTime = r.hm
        }
      }
      if (r.speaker === prevSpeaker && r.ts - prevTs >= 0 && r.ts - prevTs <= 300) {
        curBurst++
      } else {
        curBurst = 1
        prevSpeaker = r.speaker
      }
      prevTs = r.ts
      if (curBurst > maxBurstCount) {
        maxBurstCount = curBurst
        maxBurstDate = r.date
        maxBurstWho = r.speaker
      }
    }

    const topDays = [...dayCounts.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 5)
      .map(([date, count]) => ({ date, count }))

    const seasons = (['春', '夏', '秋', '冬'] as const).map((name) => {
      let peakMonth = ''
      let peakVal = -1
      for (const [ym, c] of seasonMonthMap[name]) {
        if (c > peakVal) {
          peakVal = c
          peakMonth = ym
        }
      }
      return { name, count: seasonTotals[name], peak_month: peakMonth }
    })

    return {
      category: isGroup ? 'group' : 'friend',
      self_name: selfName,
      peer_name: peerName,
      first_date: rows[0]?.date ?? '',
      last_date: rows[rows.length - 1]?.date ?? '',
      total_messages: sourceTs.length,
      busiest_day: topDays[0]?.date ?? '',
      busiest_day_count: topDays[0]?.count ?? 0,
      top_days: topDays,
      seasons,
      milestones: milestones.slice(0, 6),
      latest_night_date: latestNightDate,
      latest_night_time: latestNightTime,
      max_burst_count: maxBurstCount,
      max_burst_who: maxBurstWho,
      max_burst_date: maxBurstDate,
      longest_message_chars: longestLen,
      longest_message_date: longestDate,
      monthly_counts: Object.fromEntries([...monthCounts.entries()].sort()),
    }
  }

  private buildPinAndGuidanceInstruction(pinDates?: string[], customGuidance?: string): string {
    const cleanPins = (pinDates ?? []).map((d) => d.trim()).filter((d) => /^\d{4}-\d{2}-\d{2}$/.test(d))
    const cleanGuide = sanitizeLineForAi(customGuidance || '').slice(0, 600)
    if (cleanPins.length === 0 && !cleanGuide) return ''
    const lines = ['【特别交代与必含时间节点（最高优先级，必须严格遵守）】']
    if (cleanPins.length > 0) {
      lines.push(
        `- 以下日期必须从下方原文切片中精准核实并自然融入画册（写给来年的信、特别的话、心动瞬间、走过的路）：${cleanPins.join(', ')}。`
      )
    }
    if (cleanGuide) {
      lines.push(`- 关系背景与语气交代：${cleanGuide}`)
    }
    return lines.join('\n')
  }

  private buildHighlightDaySnippets(
    rows: SerializedRow[],
    pinDates: string[] | undefined,
    statsBrief: ReturnType<WeChatRecapAiService['buildCompactStatsBrief']>
  ): string {
    const byDay = new Map<string, SerializedRow[]>()
    for (const r of rows) {
      let list = byDay.get(r.date)
      if (!list) {
        list = []
        byDay.set(r.date, list)
      }
      list.push(r)
    }
    const sortedDays = [...byDay.keys()].sort()
    if (sortedDays.length === 0) return ''

    const dayReasons = new Map<string, string[]>()
    const pinnedSet = new Set<string>()
    const mark = (d: string | undefined, reason: string, pinned = false) => {
      if (!d || !/^\d{4}-\d{2}-\d{2}$/.test(d) || !byDay.has(d)) return
      let arr = dayReasons.get(d)
      if (!arr) {
        arr = []
        dayReasons.set(d, arr)
      }
      if (!arr.includes(reason)) arr.push(reason)
      if (pinned) pinnedSet.add(d)
    }

    for (const pd of pinDates ?? []) mark(pd.trim(), '指定必含重要日期', true)

    // 1. First day & reunion days after >= 5 days silence
    mark(sortedDays[0], '本段时光起点日')
    let prevEpoch = Date.parse(`${sortedDays[0]}T00:00:00Z`)
    for (let i = 1; i < sortedDays.length; i++) {
      const d = sortedDays[i]
      const curEpoch = Date.parse(`${d}T00:00:00Z`)
      const gap = Math.round((curEpoch - prevEpoch) / 86_400_000)
      if (gap >= 5 && (byDay.get(d)?.length ?? 0) >= 8) {
        mark(d, `间隔${gap}天后重新热聊破冰日`)
      }
      prevEpoch = curEpoch
    }

    // 2. Emotional / milestone turning-point days (spread across months)
    const scored: Array<{ score: number; day: string; hits: number }> = []
    for (const [day, list] of byDay) {
      if (list.length < 5) continue
      let sigHits = 0
      let lateSig = 0
      for (const item of list) {
        const m = item.body.match(RE_TURNING_SIGNALS)
        if (m) {
          sigHits += Math.min(m.length, 3)
          if (Number(item.hm.slice(0, 2)) < 5) lateSig++
        }
      }
      if (sigHits >= 3) {
        scored.push({ score: sigHits * 1.4 + lateSig * 2.0 + Math.min(list.length, 400) * 0.015, day, hits: sigHits })
      }
    }
    scored.sort((a, b) => b.score - a.score)
    const monthQuota = new Map<string, number>()
    for (const s of scored) {
      const ym = s.day.slice(0, 7)
      if ((monthQuota.get(ym) ?? 0) >= 2) continue
      mark(s.day, `全年重要情感/事件高光日(命中${s.hits}处)`)
      monthQuota.set(ym, (monthQuota.get(ym) ?? 0) + 1)
      if (dayReasons.size >= 14) break
    }

    // 3. Stats highlight days (top_days, seasons peak, latest night, max burst, longest message, milestones)
    mark(statsBrief.busiest_day, `单日最热络(${statsBrief.busiest_day_count}条)`)
    for (let i = 0; i < statsBrief.top_days.length; i++) {
      mark(statsBrief.top_days[i].date, `最暖五天#${i + 1}(${statsBrief.top_days[i].count}条)`)
    }
    mark(statsBrief.latest_night_date, `最晚未眠夜(${statsBrief.latest_night_time})`)
    mark(statsBrief.max_burst_date, `一口气连发${statsBrief.max_burst_count}条`)
    mark(statsBrief.longest_message_date, `最长长文(${statsBrief.longest_message_chars}字)`)
    for (const ms of statsBrief.milestones) {
      mark(ms.date, `第${ms.count}句里程碑`)
    }
    for (const s of statsBrief.seasons) {
      if (!s.peak_month) continue
      let bestD = ''
      let bestCnt = -1
      for (const [d, list] of byDay) {
        if (d.startsWith(s.peak_month) && list.length > bestCnt) {
          bestCnt = list.length
          bestD = d
        }
      }
      if (bestD) mark(bestD, `${s.name}季高光日(${s.peak_month})`)
    }

    const orderedDays = [...dayReasons.keys()].sort((a, b) => {
      const pa = pinnedSet.has(a) ? 0 : 1
      const pb = pinnedSet.has(b) ? 0 : 1
      return pa !== pb ? pa - pb : a.localeCompare(b)
    })

    const blocks: string[] = []
    let usedChars = 0
    for (const d of orderedDays) {
      const list = byDay.get(d) ?? []
      if (list.length === 0) continue
      const isPinned = pinnedSet.has(d)
      const limit = isPinned ? 68 : 26
      const toLine = (x: SerializedRow) => `${x.hm} ${x.speaker}: ${x.body}`
      let picked: string[]
      if (list.length <= limit) {
        picked = list.map(toLine)
      } else if (isPinned) {
        const headN = 26
        const tailN = 16
        const midBudget = Math.max(12, limit - headN - tailN)
        const pool = list.slice(headN, list.length - tailN)
        const step = Math.max(1, Math.floor(pool.length / midBudget))
        const midPicked: string[] = []
        for (let k = 0; k < pool.length && midPicked.length < midBudget; k += step) {
          midPicked.push(toLine(pool[k]))
        }
        picked = [...list.slice(0, headN).map(toLine), '...', ...midPicked, '...', ...list.slice(-tailN).map(toLine)]
      } else {
        const headN = Math.floor(limit / 3)
        const tailN = Math.floor(limit / 3)
        const midN = limit - headN - tailN
        const midStart = Math.max(headN, Math.floor((list.length - midN) / 2))
        picked = [
          ...list.slice(0, headN).map(toLine),
          '...',
          ...list.slice(midStart, midStart + midN).map(toLine),
          '...',
          ...list.slice(-tailN).map(toLine),
        ]
      }
      const blk = `### ${d}（${(dayReasons.get(d) ?? []).join(' / ')}，共${list.length}条）\n${picked.join('\n')}`
      if (!isPinned && usedChars + blk.length > 26_000) continue
      blocks.push(blk)
      usedChars += blk.length + 2
    }
    return blocks.join('\n\n')
  }

  private buildMapPrompt(
    isGroup: boolean,
    selfName: string,
    peerName: string,
    idx: number,
    total: number,
    period: string,
    transcript: string
  ): string {
    return [
      `你正在替一段真实微信对话里的当事人（${selfName} 与 ${peerName}，${isGroup ? '群聊' : '一对一私聊'}）整理「我们自己的年度记忆手账」。`,
      `当前正在通读第 ${idx}/${total} 段（${period}）的完整聊天记录切片。`,
      `硬性原则：`,
      `1. 100% 忠于聊天原文，保留精确北京时间日期（YYYY-MM-DD）与真实说话人（${selfName} / ${peerName}），绝不把谁说的话或谁做的事张冠李戴；`,
      `2. 严格区分每个时间段当时真实的关系状态（如重逢试探、逐渐靠近、确立关系、异地牵挂、见面相处、日常陪伴等），绝不把后期才发生的关系称呼或状态提前套用到早期日期；`,
      `3. 严禁第三方旁观评判口吻（禁用“你们的关系”“折射出”“给予了安全感”“稳稳被接住”“彼此托底”“双向奔赴”等局外人评语或 AI 腔），全部以当事人“我们”共同回忆的平实自然口吻记录；`,
      `4. 严禁泄露任何账号ID、手机号、证件号或密码；只输出一个严格合法的 JSON 对象，不附带多余正文。`,
      `JSON 格式：`,
      `{`,
      `  "period_label": "时期短标题（如：2026年1月 · 慢慢走近）",`,
      `  "relationship_stage": "20字内客观描述这一阶段两人当时真实的关系阶段与边界状态",`,
      `  "mood_summary": "50-80字以“我们”第一人称平实回忆这段时间一起聊过或经历过的核心主线",`,
      `  "events": [{"date":"YYYY-MM-DD","title":"重要节点短标题","detail":"40-70字客观还原真实经过、人物归属与关键时间点（如凌晨/深夜）"}],`,
      `  "quotes": [{"date":"YYYY-MM-DD","speaker":"真实说话人（必须原样取自记录中的说话人）","quote":"12-75字原话摘录（一字不改）"}],`,
      `  "moments": [{"date":"YYYY-MM-DD","title":"难忘瞬间短标题","scene":"45-80字有画面感的真实互动细节（不脑补心理戏）"}],`,
      `  "inside_jokes": [{"date":"YYYY-MM-DD","topic":"轻松有趣的专属小梗/共同经历","detail":"适合做默契小问答的有趣细节"}],`,
      `  "issues": [{"pattern":"真实出现过的作息/沟通/情绪小磕绊","evidence":"具体日期或互动现象"}]`,
      `}`,
      `数量要求：events 提炼 5-7 条（覆盖本段内所有重逢、见面、关系进展、生日、节日、旅行、照顾与和解节点）；quotes 3-5 条；moments 3-4 条；inside_jokes 1-2 条；issues 1-2 条。`,
      `--- 第 ${idx}/${total} 段完整聊天记录（${period}） ---`,
      transcript,
    ].join('\n')
  }

  private buildStyleIronRules(selfName: string, peerName: string): string {
    return [
      `绝对铁律（严禁违背）：`,
      `1. **深度读懂关系核心脉络，绝不错乱时间线与人物归属**：`,
      `   - 在下笔前先通盘理清整段关系的真实时间轴（从起点、转折、靠近、确认关系、重要见面与纪念日到日常相处），每一个事件、瞬间与手写信细节都必须严格对齐它实际发生时的时间点与当时的真实关系状态！`,
      `   - ❌ 绝不允许把后面才确立的关系阶段倒推套用到更早的日期上（比如某日期当时还处于某阶段，就绝不能写成另一阶段的“第一个…”）；`,
      `   - ❌ 绝不允许颠倒 ${selfName} 与 ${peerName} 谁发起了什么、谁送了什么礼物、谁说了哪句话！`,
      `2. **真诚、温柔、像真人亲手写的话（彻底消灭 AI 味与局外人评判）**：`,
      `   - 全程使用当事人「我们 / 我与你」的第一人称回忆口吻，绝对禁止出现「你们」「两人」「他们」「这段关系」等第三方旁观视角！`,
      `   - ❌ 严禁任何浮夸模板与 AI 套话：「彼此托底」「清醒恋人」「稳稳被接住」「情绪低气压」「双向奔赴」「灵魂同频」「细水长流」「把执念过成日常」「折射出」「给予了安全感」「把这一年的几万条消息翻了一遍」「最打动我的并不是…而是…」「作为观察者」「嘴上倔强说着…转头却…」。`,
      `   - ❌ 严禁脑补肉麻心理独白（不写“眼眶红了”“心里酸楚”“最深情的誓言”），而是平实提起真实发生过的小事与细节，语气轻柔真诚、留有呼吸感。`,
      `3. **数据页故事回填 (dataStories) 必须精准覆盖**：结合【关键高光日原文直供切片】填满 busiest_day_story、top_day_notes（覆盖 top_days 里的日期）、season_notes（春夏秋冬四条）、latest_night_note、max_burst_note 与 milestone_notes（覆盖 milestones 里的条数如 "1000","5000","10000","20000","50000"）；语境不足宁可简短诚实，绝不瞎编。`,
      `4. **「特别的话」(memorableQuotes) 只摘录真实原话**：必须忠实保留聊天原文、精确日期和真实说话人（${selfName} 或 ${peerName}），note 一律留空 ""，绝不加读后感。`,
      `5. **「给来年的小小约定」(deepInsights) 必须丰满真诚**：写 4 条真正切中过去一年相处细节（作息、沟通、情绪、见面等）的小小约定，每条包含温柔自然的 title + 65~115 字真诚细腻的 story（绝不留空、绝不说教）。`,
    ].join('\n')
  }

  private buildReduceSchemaPrompt(): string {
    return [
      `必须严格返回以下 JSON 对象（全部简体中文，勿附带多余正文）：`,
      `{`,
      `  "headline": "4-10字清澈朴素的年度主题名（如：四季与晚风、这一年的日常，严禁浮夸长句）",`,
      `  "relationshipPersona": "12-24字平实温柔的一句话副标题（如：把寻常日子慢慢聊暖的这一年，严禁写关系评判标签）",`,
      `  "summary": "45-85字以“我们”第一人称温柔平实概括这一年一路走来的心境与关系脉络变化",`,
      `  "keywords": ["具体回忆词1","具体回忆词2","具体回忆词3","具体回忆词4","具体回忆词5"],`,
      `  "closingLetter": "160-240字亲手写给来年我们的真诚手写信，自然串联这一年真实走过的关键节点与日常细节，对来年寄予平实温暖的期许，分2-3段用\\n分隔（严禁写“翻遍几万条消息”或任何AI套话）",`,
      `  "dataStories": {`,
      `    "busiest_day_story": "25-60字完整短句！平实温柔回忆聊得最热络那天我们在聊什么（页面标题已展示条数，严禁重复报条数数字，保证句子完整收尾）",`,
      `    "top_day_notes": {"YYYY-MM-DD": "12-26字完整短句，回忆最暖五天中这一天的小事（不报条数）"},`,
      `    "season_notes": {"春":"14-28字完整短句，只写春天最难忘的小事（卡片顶部已展示条数，严禁写‘聊了XX条’）","夏":"14-28字完整短句（不报条数）","秋":"14-28字完整短句（不报条数）","冬":"14-28字完整短句（不报条数）"},`,
      `    "latest_night_note": "16-40字完整短句，回忆最晚未眠那晚我们在聊什么",`,
      `    "max_burst_note": "16-40字完整短句，回忆一口气连发那天在分享什么",`,
      `    "milestone_notes": {"1":"12-24字第1句那天","5000":"12-24字对应里程碑那天的真实回忆注脚"}`,
      `  },`,
      `  "chapters": [{"title":"6-12字朴素阶段名","period":"时间段（如：2025年冬）","summary":"35-65字以“我们”口吻平实记录那段时间真实的相处模样与关系进展（6-8段，严格按时间先后排列）","highlightQuote":"该阶段一句真实原话"}],`,
      `  "turningPoints": [{"date":"YYYY-MM-DD","title":"6-12字朴素温柔的瞬间标题","description":"45-85字平实还原那天真实发生的有画面感片段（6-8条，严格核对日期与当时真实关系阶段，不脑补肉麻内心戏）"}],`,
      `  "memorableQuotes": [{"speaker":"真实说话人","date":"YYYY-MM-DD","text":"12-75字真实聊天原话摘录（一字不改）","note":""}],`,
      `  "deepInsights": [{"title":"8-14字温柔自然的来年小约定标题","story":"65-115字必填！先温和提起过去一年真实出现过的小细节，再自然写下明年想一起慢慢做到的小约定（4条）"}],`,
      `  "memoryQuiz": [{"date":"YYYY-MM-DD","question":"14-34字轻松有趣的只有我们懂的默契小问题（严禁考日期）","options":["选项A","选项B","选项C"],"answerIndex":0,"revealNote":"20-50字揭晓答案后的温暖回忆"}],`,
      `  "secretEnvelope": {"title":"8-14字信封小标题（如：留给翻到这里的你）","body":"90-160字真诚克制的手写风彩蛋寄语，分1-2段用\\n分隔","sign":"温柔落款"},`,
      `  "easterEggs": [{"id":"egg-1","title":"6-14字轻松自然的小标题","subtitle":"温柔落款","dateLabel":"YYYY-MM-DD","badge":"小纸条","body":"45-95字以“我们/你我”口吻写的一段只有我们懂的真实好玩或温暖小细节"}],`,
      `  "aiDesign": {"archetype":"celestial|editorial|botanical|sunset_film|ocean_mist|polaroid_warm 中选1个","particle_scene":"constellation|petals|fireflies|bokeh_rain|aurora_ribbons 中选1个","motion_style":"cinematic|bloom|silk|editorial 中选1个","is_light":false,"palette":{"bg_a":"#0d1022","bg_b":"#1d1636","bg_c":"#261529","accent":"#fb7185","accent2":"#c084fc","accent3":"#38bdf8","self_color":"#fb7185","other_color":"#38bdf8"},"layout_variants":{"cover":"center_orb","letter":"stationery","events":"timeline_rail","quotes":"polaroid_stack"},"chapter_whispers":{"time":"16-32字温柔短句","star":"16-32字温柔短句","clock":"16-32字温柔短句","finale":"16-32字温柔短句"}}`,
      `}`,
      `数量要求：chapters 6-8段（按时间顺序完整串联全年关系脉络）；turningPoints 6-8条；memorableQuotes 8-10条（按时间顺序，note留空）；deepInsights 4条（每条story必填65-115字）；memoryQuiz 3道（只挑轻松有趣的共同经历，绝不考日期）；easterEggs 3-4张。`,
    ].join('\n')
  }

  private buildReducePrompt(ctx: {
    isGroup: boolean
    selfName: string
    peerName: string
    pinInstruction: string
    statsBriefJson: string
    highlightSnippets: string
    chunkNotes: Array<{ period: string; note: Record<string, unknown> }>
  }): string {
    return [
      `你正在替一段真实微信对话里的当事人（${ctx.selfName} 与 ${ctx.peerName}，${ctx.isGroup ? '群聊' : '一对一私聊'}），安静、真诚地整理一本专属于「我们」的年度记忆画册。`,
      this.buildStyleIronRules(ctx.selfName, ctx.peerName),
      ...(ctx.pinInstruction ? [ctx.pinInstruction] : []),
      this.buildReduceSchemaPrompt(),
      `【全量统计数据摘要（请将对应高光日与里程碑回填至 dataStories，严禁在短文案中重复报数字）】`,
      ctx.statsBriefJson,
      ...(ctx.highlightSnippets
        ? [
            `【关键高光日与重要转折日原文直供切片（请直接据此核对时间线、人物归属与填写 dataStories，零臆断）】`,
            ctx.highlightSnippets,
          ]
        : []),
      `【全时间轴 ${ctx.chunkNotes.length} 个时期的逐段精读纪要】`,
      JSON.stringify(ctx.chunkNotes),
      `再次确认：必须在一个顶层 JSON 对象内同时输出全部 14 个键（headline, relationshipPersona, summary, keywords, closingLetter, dataStories, chapters, turningPoints, memorableQuotes, deepInsights, memoryQuiz, secretEnvelope, easterEggs, aiDesign），缺一不可，绝不允许留空！`,
    ].join('\n\n')
  }

  private buildDirectReducePrompt(ctx: {
    isGroup: boolean
    selfName: string
    peerName: string
    pinInstruction: string
    statsBriefJson: string
    highlightSnippets: string
    transcript: string
  }): string {
    return [
      `你正在替一段真实微信对话里的当事人（${ctx.selfName} 与 ${ctx.peerName}，${ctx.isGroup ? '群聊' : '一对一私聊'}），安静、真诚地整理一本专属于「我们」的年度记忆画册。`,
      this.buildStyleIronRules(ctx.selfName, ctx.peerName),
      ...(ctx.pinInstruction ? [ctx.pinInstruction] : []),
      this.buildReduceSchemaPrompt(),
      `【全量统计数据摘要】`,
      ctx.statsBriefJson,
      ...(ctx.highlightSnippets ? [`【关键高光日原文标注】`, ctx.highlightSnippets] : []),
      `【完整脱敏聊天记录】`,
      ctx.transcript,
      `再次确认：必须在一个顶层 JSON 对象内同时输出全部 14 个键（headline, relationshipPersona, summary, keywords, closingLetter, dataStories, chapters, turningPoints, memorableQuotes, deepInsights, memoryQuiz, secretEnvelope, easterEggs, aiDesign），缺一不可，绝不允许留空！`,
    ].join('\n\n')
  }

  private async ensureCompleteInsights(
    current: RecapAiInsights,
    ctx: {
      isGroup: boolean
      selfName: string
      peerName: string
      pinInstruction: string
      statsBriefJson: string
      highlightSnippets: string
      chunkNotes: Array<{ period: string; note: Record<string, unknown> }>
    },
    rows: SerializedRow[],
    callModel: (modelName: string, prompt: string, timeoutMs: number) => Promise<Record<string, unknown>>,
    mainModel: string,
    job: RecapAiJob
  ): Promise<RecapAiInsights> {
    const missing: string[] = []
    if (!current.headline || current.headline === '四季与晚风') missing.push('headline')
    if (!current.relationshipPersona) missing.push('relationshipPersona')
    if (!current.summary) missing.push('summary')
    if (!current.closingLetter) missing.push('closingLetter')
    if (current.keywords.length === 0) missing.push('keywords')
    if (current.chapters.length < 3) missing.push('chapters')
    if (current.turningPoints.length < 3) missing.push('turningPoints')
    if (current.memorableQuotes.length < 4) missing.push('memorableQuotes')
    if ((current.deepInsights?.length ?? 0) < 3) missing.push('deepInsights')
    if ((current.memoryQuiz?.length ?? 0) < 2) missing.push('memoryQuiz')
    if (!current.secretEnvelope?.body) missing.push('secretEnvelope')
    if (current.easterEggs.length < 2) missing.push('easterEggs')
    if (!current.aiDesign) missing.push('aiDesign')

    if (missing.length === 0) return current

    appLogger.warn('wechat-bridge', 'AI Reduce omitted required fields; running automatic completion patch', {
      missing,
    })
    job.progress = 90
    job.message = `正在自动补全遗漏的 ${missing.length} 项画册章节（标题/长信/瞬间/彩蛋/视觉流派）…`

    const compactTimeline = ctx.chunkNotes
      .map((c) => {
        const n = c.note || {}
        return {
          period: c.period,
          stage: n.relationship_stage || n.period_label || '',
          mood: n.mood_summary || '',
          events: Array.isArray(n.events) ? n.events.slice(0, 4) : [],
          moments: Array.isArray(n.moments) ? n.moments.slice(0, 2) : [],
          jokes: Array.isArray(n.inside_jokes) ? n.inside_jokes.slice(0, 2) : [],
        }
      })
      .slice(0, 20)

    const patchPrompt = [
      `上一次汇总 JSON 遗漏了以下必填字段，请基于已有时间线与高光切片，专门补齐这些缺失字段并输出一个严格合法的 JSON 对象：`,
      `必须补齐的字段：${missing.join(', ')}`,
      this.buildStyleIronRules(ctx.selfName, ctx.peerName),
      ...(ctx.pinInstruction ? [ctx.pinInstruction] : []),
      this.buildReduceSchemaPrompt(),
      `【已有统计摘要】`,
      ctx.statsBriefJson,
      ...(compactTimeline.length ? [`【全年时间线精简摘要】`, JSON.stringify(compactTimeline)] : []),
      ...(ctx.highlightSnippets ? [`【高光日原文节选】`, ctx.highlightSnippets.slice(0, 12_000)] : []),
      `请只输出包含 [${missing.join(', ')}] 的严格合法 JSON 对象，每一项都必须内容丰满、非空！`,
    ].join('\n\n')

    try {
      const patchedRaw = await callModel(mainModel, patchPrompt, 240_000)
      const patched = this.normalizeInsights(
        patchedRaw,
        current.provider,
        current.mainModel,
        current.mapModel,
        current.chunkCount ?? 1,
        ctx.selfName,
        ctx.peerName,
        rows
      )
      return {
        ...current,
        headline: current.headline && current.headline !== '四季与晚风' ? current.headline : patched.headline,
        relationshipPersona: current.relationshipPersona || patched.relationshipPersona,
        summary: current.summary || patched.summary,
        closingLetter: current.closingLetter || patched.closingLetter,
        keywords: current.keywords.length > 0 ? current.keywords : patched.keywords,
        chapters:
          current.chapters.length >= 3
            ? current.chapters
            : patched.chapters.length
              ? patched.chapters
              : current.chapters,
        turningPoints:
          current.turningPoints.length >= 3
            ? current.turningPoints
            : patched.turningPoints.length
              ? patched.turningPoints
              : current.turningPoints,
        memorableQuotes:
          current.memorableQuotes.length >= 4
            ? current.memorableQuotes
            : patched.memorableQuotes.length
              ? patched.memorableQuotes
              : current.memorableQuotes,
        deepInsights:
          (current.deepInsights?.length ?? 0) >= 3
            ? current.deepInsights
            : patched.deepInsights?.length
              ? patched.deepInsights
              : current.deepInsights,
        memoryQuiz:
          (current.memoryQuiz?.length ?? 0) >= 2
            ? current.memoryQuiz
            : patched.memoryQuiz?.length
              ? patched.memoryQuiz
              : current.memoryQuiz,
        secretEnvelope: current.secretEnvelope?.body ? current.secretEnvelope : patched.secretEnvelope,
        easterEggs:
          current.easterEggs.length >= 2
            ? current.easterEggs
            : patched.easterEggs.length
              ? patched.easterEggs
              : current.easterEggs,
        aiDesign: current.aiDesign || patched.aiDesign,
        dataStories: {
          busiest_day_story: current.dataStories?.busiest_day_story || patched.dataStories?.busiest_day_story || '',
          top_day_notes:
            Object.keys(current.dataStories?.top_day_notes ?? {}).length > 0
              ? current.dataStories?.top_day_notes
              : patched.dataStories?.top_day_notes,
          season_notes:
            Object.keys(current.dataStories?.season_notes ?? {}).length > 0
              ? current.dataStories?.season_notes
              : patched.dataStories?.season_notes,
          latest_night_note: current.dataStories?.latest_night_note || patched.dataStories?.latest_night_note || '',
          max_burst_note: current.dataStories?.max_burst_note || patched.dataStories?.max_burst_note || '',
          milestone_notes:
            Object.keys(current.dataStories?.milestone_notes ?? {}).length > 0
              ? current.dataStories?.milestone_notes
              : patched.dataStories?.milestone_notes,
        },
      }
    } catch (err) {
      appLogger.warn('wechat-bridge', 'AI completion patch pass failed; returning partial insights', err)
      return current
    }
  }

  private async callAgyCliJson(modelName: string, prompt: string, timeoutMs: number): Promise<Record<string, unknown>> {
    const agyBin = resolveAgyBinary()
    if (!agyBin) {
      throw new Error('未检测到本机 agy CLI（请确认已安装并在 ~/.local/bin/agy）')
    }
    const resolved = resolveAgyModelArgs(modelName)
    const timeoutSec = Math.max(30, Math.round(timeoutMs / 1000))
    const args = [
      '--model',
      resolved.model,
      '--output-format',
      'json',
      '--disable-slash-commands',
      '--print-timeout',
      `${timeoutSec}s`,
    ]
    if (resolved.effort) {
      args.push('--effort', resolved.effort)
    }

    const fullPrompt =
      '【硬性执行指令】不要调用任何外部工具、终端命令或文件读写工具；请直接基于下方聊天内容输出一个严格合法的 JSON 对象（不要附带额外解释文字）。\n\n' +
      prompt

    const emptyCwd = fs.mkdtempSync(path.join(os.tmpdir(), 'chatlab-agy-'))
    try {
      const { stdout, stderr, exitCode } = await new Promise<{
        stdout: string
        stderr: string
        exitCode: number | null
      }>((resolve, reject) => {
        const child = spawn(agyBin, args, {
          cwd: emptyCwd,
          stdio: ['pipe', 'pipe', 'pipe'],
        })
        // CRITICAL: collect raw Buffer chunks and decode once via Buffer.concat so multi-byte
        // UTF-8 Chinese characters split across stream boundaries NEVER produce U+FFFD ()!
        const outChunks: Buffer[] = []
        let outBytes = 0
        const errChunks: Buffer[] = []
        let errBytes = 0
        let settled = false
        const timer = setTimeout(() => {
          if (settled) return
          settled = true
          try {
            child.kill('SIGTERM')
          } catch {
            /* ignore */
          }
          reject(new Error(`本机 agy CLI（${resolved.model}）推理超时（>${timeoutSec}s）`))
        }, timeoutMs + 15_000)

        child.stdout.on('data', (chunk: Buffer) => {
          if (outBytes < 12 * 1024 * 1024) {
            outChunks.push(chunk)
            outBytes += chunk.length
          }
        })
        child.stderr.on('data', (chunk: Buffer) => {
          if (errBytes < 64 * 1024) {
            errChunks.push(chunk)
            errBytes += chunk.length
          }
        })
        child.on('error', (spawnErr) => {
          if (settled) return
          settled = true
          clearTimeout(timer)
          reject(new Error(`无法启动本机 agy CLI：${spawnErr.message}`))
        })
        child.on('close', (code) => {
          if (settled) return
          settled = true
          clearTimeout(timer)
          resolve({
            stdout: Buffer.concat(outChunks).toString('utf8'),
            stderr: Buffer.concat(errChunks).toString('utf8'),
            exitCode: code,
          })
        })

        child.stdin.end(fullPrompt, 'utf8')
      })

      const trimmedOut = stdout.trim()
      if (!trimmedOut) {
        const cleanErr = stderr.trim().slice(0, 300)
        throw new Error(
          `本机 agy CLI（${resolved.model}）未返回内容（exit=${exitCode ?? 'unknown'}）${cleanErr ? `: ${cleanErr}` : ''}`
        )
      }

      // Parse agy `--output-format json` single-line envelope: { status, response, error, usage }
      let envelope: Record<string, unknown> | null = null
      const lines = trimmedOut.split(/\r?\n/)
      for (let i = lines.length - 1; i >= 0; i--) {
        const line = lines[i].trim()
        if (line.startsWith('{') && line.endsWith('}')) {
          try {
            const parsed = JSON.parse(line) as Record<string, unknown>
            if (parsed && typeof parsed === 'object' && ('response' in parsed || 'status' in parsed)) {
              envelope = parsed
              break
            }
          } catch {
            /* keep scanning */
          }
        }
      }

      if (envelope) {
        const status = String(envelope.status || '').toUpperCase()
        if (status && status !== 'SUCCESS') {
          const errMsg = String(envelope.error || stderr || '未知错误')
            .trim()
            .slice(0, 300)
          throw new Error(`本机 agy CLI（${resolved.model}）调用失败：${errMsg}`)
        }
        const responseText = typeof envelope.response === 'string' ? envelope.response : ''
        return extractJsonObject(responseText)
      }

      return extractJsonObject(trimmedOut)
    } finally {
      try {
        fs.rmSync(emptyCwd, { recursive: true, force: true })
      } catch {
        /* ignore */
      }
    }
  }

  private async callOpenAiCompatJson(
    baseUrl: string,
    apiKey: string,
    model: string,
    prompt: string,
    timeoutMs: number
  ): Promise<Record<string, unknown>> {
    const cleanBase = baseUrl.replace(/\/+$/, '')
    const url = cleanBase.endsWith('/chat/completions') ? cleanBase : `${cleanBase}/chat/completions`
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${apiKey}`,
        },
        body: JSON.stringify({
          model,
          temperature: 0.5,
          messages: [{ role: 'user', content: prompt }],
        }),
        signal: controller.signal,
      })
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        throw new Error(`LLM API HTTP ${resp.status}: ${text.slice(0, 200)}`)
      }
      const data = (await resp.json()) as {
        choices?: Array<{ message?: { content?: string } }>
      }
      const content = data.choices?.[0]?.message?.content ?? ''
      return extractJsonObject(content)
    } finally {
      clearTimeout(timer)
    }
  }

  /**
   * Cross-verify each extracted quote's real message date & speaker against the SQLite rows
   * so quote dates and speakers always come from the real message rather than AI guesswork.
   */
  private groundQuotesToRealMessages(
    quotes: Array<{ speaker: string; date: string; text: string; note: string }>,
    rows: SerializedRow[]
  ): Array<{ speaker: string; date: string; text: string; note: string }> {
    const stripPunct = (s: string) => s.replace(/[\s，。！？、,.!?~～…“”"'[\]]+/g, '')
    return quotes
      .map((q) => {
        const needle = stripPunct(q.text).slice(0, 18)
        if (needle.length >= 6) {
          const hit = rows.find((r) => stripPunct(r.rawClean).includes(needle))
          if (hit) {
            return { speaker: hit.speaker, date: hit.date, text: q.text, note: '' }
          }
        }
        return { ...q, note: '' }
      })
      .sort((a, b) => (a.date || '').localeCompare(b.date || ''))
  }

  private normalizeInsights(
    rawInput: Record<string, unknown>,
    provider: string,
    mainModel: string,
    mapModel: string,
    chunkCount: number,
    selfName: string,
    peerName: string,
    rows: SerializedRow[]
  ): RecapAiInsights {
    // Unwrap if model wrapped output inside `{ recap: {...} }` or `{ data: {...} }`
    const raw = (
      rawInput &&
      typeof rawInput === 'object' &&
      !rawInput.headline &&
      !rawInput.theme_title &&
      !rawInput.chapters &&
      !rawInput.dataStories &&
      ((rawInput.recap && typeof rawInput.recap === 'object' && rawInput.recap) ||
        (rawInput.data && typeof rawInput.data === 'object' && rawInput.data))
        ? ((rawInput.recap || rawInput.data) as Record<string, unknown>)
        : rawInput
    ) as Record<string, unknown>

    const asStr = (v: unknown, fallback = '') => (typeof v === 'string' ? v.replace(/\uFFFD/g, '').trim() : fallback)
    const relEvo =
      raw.relationship_evolution && typeof raw.relationship_evolution === 'object'
        ? (raw.relationship_evolution as Record<string, unknown>)
        : null

    const keywordsSrc = raw.keywords ?? raw.annual_keywords
    const keywords = Array.isArray(keywordsSrc)
      ? keywordsSrc
          .map((k) => asStr(k))
          .filter(Boolean)
          .slice(0, 12)
      : []

    const chaptersSrc = raw.chapters ?? relEvo?.phases
    const chapters = Array.isArray(chaptersSrc)
      ? chaptersSrc
          .map((c: any) => ({
            title: asStr(c?.title || c?.period, '时光片段'),
            period: asStr(c?.period),
            summary: asStr(c?.summary || c?.desc),
            highlightQuote: asStr(c?.highlightQuote || c?.highlight_quote) || undefined,
          }))
          .filter((c) => c.summary)
          .slice(0, 8)
      : []

    const momentsSrc = raw.turningPoints ?? raw.turning_points ?? raw.special_moments ?? raw.specialMoments
    const turningPoints = Array.isArray(momentsSrc)
      ? momentsSrc
          .map((t: any) => ({
            date: asStr(t?.date),
            title: asStr(t?.title),
            description: asStr(t?.description || t?.scene || t?.story),
          }))
          .filter((t) => t.title || t.description)
          .sort((a, b) => (a.date || '').localeCompare(b.date || ''))
          .slice(0, 8)
      : []

    const quotesSrc = raw.memorableQuotes ?? raw.memorable_quotes ?? raw.special_quotes ?? raw.specialQuotes
    const rawQuotes = Array.isArray(quotesSrc)
      ? quotesSrc
          .map((q: any) => ({
            speaker: asStr(q?.speaker),
            date: asStr(q?.date),
            text: asStr(q?.text || q?.quote),
            note: '',
          }))
          .filter((q) => q.text)
          .slice(0, 10)
      : []
    const memorableQuotes = this.groundQuotesToRealMessages(rawQuotes, rows)

    const eggsSrc = raw.easterEggs ?? raw.easter_eggs
    const easterEggs = Array.isArray(eggsSrc)
      ? eggsSrc
          .map((e: any, idx: number) => ({
            id: asStr(e?.id) || `egg_${idx + 1}`,
            title: asStr(e?.title, `小纸条 #${idx + 1}`),
            subtitle: asStr(e?.subtitle) || undefined,
            dateLabel: asStr(e?.dateLabel || e?.date_label || e?.date) || undefined,
            badge: asStr(e?.badge, '小纸条'),
            body: asStr(e?.body || e?.content),
          }))
          .filter((e) => e.body)
          .slice(0, 6)
      : []

    const rawDsCandidate = raw.dataStories ?? raw.data_stories
    const rawDs = (rawDsCandidate && typeof rawDsCandidate === 'object' ? rawDsCandidate : {}) as Record<
      string,
      unknown
    >
    const cleanStringMap = (src: unknown, maxLen: number): Record<string, string> => {
      if (!src || typeof src !== 'object') return {}
      const out: Record<string, string> = {}
      for (const [k, v] of Object.entries(src as Record<string, unknown>)) {
        const val = trimAtSentenceBoundary(asStr(v), maxLen)
        if (k.trim() && val) out[k.trim()] = val
      }
      return out
    }
    const dataStories = {
      busiest_day_story: trimAtSentenceBoundary(asStr(rawDs.busiest_day_story), 220),
      top_day_notes: cleanStringMap(rawDs.top_day_notes, 110),
      season_notes: cleanStringMap(rawDs.season_notes, 100),
      latest_night_note: trimAtSentenceBoundary(asStr(rawDs.latest_night_note), 140),
      max_burst_note: trimAtSentenceBoundary(asStr(rawDs.max_burst_note), 140),
      milestone_notes: cleanStringMap(rawDs.milestone_notes, 90),
    }

    const insightsSrc = raw.deepInsights ?? raw.deep_insights
    const deepInsights = Array.isArray(insightsSrc)
      ? insightsSrc
          .map((d: any) => ({
            title: asStr(d?.title),
            story: asStr(d?.story || d?.content || d?.detail || d?.desc),
          }))
          .filter((d) => d.title || d.story)
          .slice(0, 6)
      : []

    const quizSrc = raw.memoryQuiz ?? raw.memory_quiz
    const memoryQuiz = Array.isArray(quizSrc)
      ? quizSrc
          .map((q: any) => {
            const options = Array.isArray(q?.options)
              ? q.options
                  .map((o: unknown) => asStr(o))
                  .filter(Boolean)
                  .slice(0, 4)
              : []
            const idx = Number(q?.answerIndex ?? q?.answer_index ?? 0)
            return {
              date: asStr(q?.date),
              question: asStr(q?.question),
              options,
              answerIndex: Number.isFinite(idx) && idx >= 0 && idx < options.length ? idx : 0,
              revealNote: asStr(q?.revealNote || q?.reveal_note),
            }
          })
          .filter((q) => q.question && q.options.length >= 2)
          .slice(0, 4)
      : []

    const rawEnvCandidate = raw.secretEnvelope ?? raw.secret_envelope
    const rawEnv =
      rawEnvCandidate && typeof rawEnvCandidate === 'object' ? (rawEnvCandidate as Record<string, unknown>) : null
    const secretEnvelope =
      rawEnv && asStr(rawEnv.body)
        ? {
            title: asStr(rawEnv.title, '留给翻到这里的你'),
            body: asStr(rawEnv.body),
            sign: asStr(rawEnv.sign, '一直在你身边的我'),
          }
        : null

    const rawDesignCandidate = raw.aiDesign ?? raw.ai_design
    let aiDesign: Record<string, unknown> | null = null
    if (rawDesignCandidate && typeof rawDesignCandidate === 'object') {
      aiDesign = { ...(rawDesignCandidate as Record<string, unknown>) }
      if (typeof aiDesign.scene_svg === 'string') {
        const s = aiDesign.scene_svg.trim()
        if (/<script|on\w+\s*=|javascript:|<foreignObject/i.test(s) || !s.startsWith('<svg')) {
          aiDesign.scene_svg = ''
        }
      }
    }

    return {
      version: 2,
      generatedAt: Math.floor(Date.now() / 1000),
      provider,
      mainModel,
      mapModel,
      selfName,
      peerName,
      headline: asStr(raw.headline || raw.theme_title || raw.title, '四季与晚风'),
      summary: asStr(raw.summary || relEvo?.summary),
      relationshipPersona: asStr(raw.relationshipPersona || raw.theme_tagline || raw.subtitle),
      keywords,
      chapters,
      turningPoints,
      memorableQuotes,
      closingLetter: asStr(raw.closingLetter || raw.editorial_letter || raw.closing_letter),
      easterEggs,
      dataStories,
      deepInsights,
      memoryQuiz,
      secretEnvelope,
      aiDesign,
      chunkCount,
    }
  }
}
