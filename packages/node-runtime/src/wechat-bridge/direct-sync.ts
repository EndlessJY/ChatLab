/**
 * Direct sync engine: streams WeChat 4.x sessions from the local Python sidecar
 * into ChatLab's native SQLite session databases with full deduplication,
 * avatar proxy URLs, and sidecar media metadata indexing.
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import { randomBytes } from 'node:crypto'
import { PARSER_FORMAT_IDS } from '@openchatlab/parser'
import { MessageType } from '@openchatlab/shared-types'
import { appLogger } from '../logging/app-logger'
import { createChatLabTempDir, removeChatLabTempDir } from '../temp-workspace'
import { withDataDirImportLock } from '../import/import-lock'
import { streamingImport } from '../import/streaming-importer'
import { incrementalImport } from '../import/incremental-importer'
import type { DatabaseManager } from '../database-manager'
import type { WeChatBridgeStore } from './bridge-store'
import type { WeChatSidecarManager } from './sidecar-manager'
import type { DirectSyncProgress, DirectSyncSessionRequest, WeChatMediaMeta, WeChatSessionLink } from './types'

interface SidecarMessageItem {
  server_id: number
  local_id?: number
  timestamp: number
  is_sender: boolean
  content: string
  type_name: string
  sender: string
  sender_name?: string
  talker: string
  local_type?: number
  extra?: Record<string, unknown>
}

interface SidecarMessagesPage {
  talker: string
  total: number
  page: number
  page_size: number
  has_more: boolean
  messages: SidecarMessageItem[]
}

interface SidecarSessionItem {
  username: string
  display_name: string
  category: string
  message_count?: number
  sort_timestamp?: number
  summary?: string
  labels?: string[]
}

const WECHAT_TYPE_TO_CHATLAB: Record<string, number> = {
  文本: MessageType.TEXT,
  图片: MessageType.IMAGE,
  语音: MessageType.VOICE,
  视频: MessageType.VIDEO,
  文件: MessageType.FILE,
  表情: MessageType.EMOJI,
  链接: MessageType.LINK,
  位置: MessageType.LOCATION,
  红包: MessageType.RED_PACKET,
  转账: MessageType.TRANSFER,
  拍一拍: MessageType.POKE,
  音视频通话: MessageType.CALL,
  小程序: MessageType.SHARE,
  视频号: MessageType.SHARE,
  引用回复: MessageType.REPLY,
  合并转发: MessageType.FORWARD,
  笔记: MessageType.FORWARD,
  名片: MessageType.CONTACT,
  系统消息: MessageType.SYSTEM,
  系统提醒: MessageType.SYSTEM,
  好友验证: MessageType.SYSTEM,
  群公告: MessageType.SYSTEM,
  撤回: MessageType.RECALL,
}

function mapMediaKind(typeName: string): WeChatMediaMeta['kind'] | null {
  switch (typeName) {
    case '图片':
      return 'image'
    case '表情':
      return 'sticker'
    case '语音':
      return 'voice'
    case '视频':
      return 'video'
    case '文件':
      return 'file'
    case '链接':
    case '小程序':
    case '视频号':
      return 'link'
    default:
      return null
  }
}

export function buildAvatarProxyUrl(wxid: string): string {
  return `/_web/wechat-bridge/avatar/${encodeURIComponent(wxid)}`
}

export class WeChatDirectSyncService {
  private readonly sidecar: WeChatSidecarManager
  private readonly store: WeChatBridgeStore
  private readonly dbManager: DatabaseManager
  private readonly jobs = new Map<string, DirectSyncProgress>()
  private readonly cancelFlags = new Set<string>()

  constructor(sidecar: WeChatSidecarManager, store: WeChatBridgeStore, dbManager: DatabaseManager) {
    this.sidecar = sidecar
    this.store = store
    this.dbManager = dbManager
  }

  getJob(jobId: string): DirectSyncProgress | null {
    return this.jobs.get(jobId) ?? null
  }

  listJobs(): DirectSyncProgress[] {
    return [...this.jobs.values()]
  }

  cancelJob(jobId: string): boolean {
    const job = this.jobs.get(jobId)
    if (!job || job.status !== 'running') return false
    this.cancelFlags.add(jobId)
    return true
  }

  startSyncBatch(requests: DirectSyncSessionRequest[]): DirectSyncProgress {
    const jobId = `wxsync_${randomBytes(6).toString('hex')}`
    const job: DirectSyncProgress = {
      jobId,
      status: 'running',
      totalSessions: requests.length,
      completedSessions: 0,
      currentTalker: '',
      currentName: '',
      fetchedMessages: 0,
      importedMessages: 0,
      results: [],
    }
    this.jobs.set(jobId, job)
    void this.runBatch(job, requests)
    return job
  }

  private async runBatch(job: DirectSyncProgress, requests: DirectSyncSessionRequest[]): Promise<void> {
    try {
      const status = await this.sidecar.requestJson<{ current_account?: string }>('GET', '/api/status')
      const account = status.current_account || ''

      // Fetch session list once to hydrate missing display names / categories
      let sessionMap = new Map<string, SidecarSessionItem>()
      try {
        const sessResp = await this.sidecar.requestJson<{ sessions: SidecarSessionItem[] }>('GET', '/api/sessions', {
          query: { counts: 0, emoji_mode: 'token' },
        })
        sessionMap = new Map((sessResp.sessions ?? []).map((s) => [s.username, s]))
      } catch {
        /* fallback to request fields */
      }

      // Build a quick adoption index of already-imported local WeChat sessions (e.g. manually imported before direct sync)
      const localAdoptionIndex = this.buildLocalAdoptionIndex()

      for (const req of requests) {
        if (this.cancelFlags.has(job.jobId)) {
          job.status = 'cancelled'
          return
        }

        const remoteInfo = sessionMap.get(req.talker)
        const displayName = req.displayName || remoteInfo?.display_name || req.talker
        const category = req.category || remoteInfo?.category || (req.talker.endsWith('@chatroom') ? 'group' : 'friend')
        job.currentTalker = req.talker
        job.currentName = displayName

        try {
          const outcome = await this.syncOneSession(job, {
            account,
            talker: req.talker,
            displayName,
            category,
            mode: req.mode ?? 'incremental',
            startTime: req.startTime,
            endTime: req.endTime,
            remoteSortTimestamp: remoteInfo?.sort_timestamp,
            adopted: localAdoptionIndex.get(req.talker),
          })
          job.results.push({
            talker: req.talker,
            displayName,
            localSessionId: outcome.localSessionId,
            newMessageCount: outcome.newMessageCount,
            duplicateCount: outcome.duplicateCount,
          })
          job.importedMessages += outcome.newMessageCount
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err)
          appLogger.error('wechat-bridge', `Direct sync failed for ${req.talker}`, err)
          job.results.push({
            talker: req.talker,
            displayName,
            newMessageCount: 0,
            error: message,
          })
        }
        job.completedSessions++
      }

      job.status = this.cancelFlags.has(job.jobId) ? 'cancelled' : 'completed'
    } catch (err) {
      job.status = 'failed'
      job.error = err instanceof Error ? err.message : String(err)
    } finally {
      this.cancelFlags.delete(job.jobId)
    }
  }

  private buildLocalAdoptionIndex(): Map<
    string,
    { localSessionId: string; lastTs: number; messageCount: number; ownerPlatformId?: string }
  > {
    const map = new Map<
      string,
      { localSessionId: string; lastTs: number; messageCount: number; ownerPlatformId?: string }
    >()
    try {
      const sessionIds = this.dbManager.listSessionIds()
      for (const sessionId of sessionIds) {
        try {
          const db = this.dbManager.openReadonly(sessionId)
          if (!db) continue
          const metaRow = db.prepare('SELECT platform, type, group_id, owner_id FROM meta LIMIT 1').get() as
            | { platform?: string; type?: string; group_id?: string | null; owner_id?: string | null }
            | undefined
          if (metaRow?.platform !== 'weixin') continue
          const statsRow = db.prepare('SELECT COUNT(*) as cnt, COALESCE(MAX(ts), 0) as max_ts FROM message').get() as
            | { cnt: number; max_ts: number }
            | undefined
          const entry = {
            localSessionId: sessionId,
            lastTs: statsRow?.max_ts ?? 0,
            messageCount: statsRow?.cnt ?? 0,
            ownerPlatformId: metaRow?.owner_id || undefined,
          }
          if (metaRow?.type === 'group' && metaRow.group_id) {
            const prev = map.get(metaRow.group_id)
            if (!prev || entry.messageCount > prev.messageCount) {
              map.set(metaRow.group_id, entry)
            }
          } else if (metaRow?.type === 'private') {
            const members = db.prepare('SELECT platform_id FROM member').all() as Array<{ platform_id: string }>
            const peer = members.find((m) => m.platform_id && m.platform_id !== metaRow.owner_id)
            if (peer?.platform_id) {
              const prev = map.get(peer.platform_id)
              if (!prev || entry.messageCount > prev.messageCount) {
                map.set(peer.platform_id, entry)
              }
            }
          }
        } catch {
          /* skip unreadable db */
        }
      }
    } catch {
      /* ignore */
    }
    return map
  }

  private async syncOneSession(
    job: DirectSyncProgress,
    params: {
      account: string
      talker: string
      displayName: string
      category: string
      mode: 'incremental' | 'full'
      startTime?: number
      endTime?: number
      remoteSortTimestamp?: number
      adopted?: { localSessionId: string; lastTs: number; messageCount: number; ownerPlatformId?: string }
    }
  ): Promise<{ localSessionId: string; newMessageCount: number; duplicateCount: number }> {
    const existingLink = this.store.findSessionLinkByTalker(params.talker, params.account)
    let existingLocalId =
      existingLink && fs.existsSync(this.dbManager.getDbPath(existingLink.localSessionId))
        ? existingLink.localSessionId
        : undefined
    let effectiveLastSyncedTs = existingLink?.lastSyncedTs ?? 0

    // Adopt previously imported local WeChat DB (e.g. manually imported via file before direct sync)
    if (!existingLocalId && params.adopted && fs.existsSync(this.dbManager.getDbPath(params.adopted.localSessionId))) {
      existingLocalId = params.adopted.localSessionId
      effectiveLastSyncedTs = params.adopted.lastTs
      this.store.upsertSessionLink({
        localSessionId: existingLocalId,
        account: params.account,
        talker: params.talker,
        displayName: params.displayName,
        category: params.category,
        lastSyncedTs: effectiveLastSyncedTs,
        lastSyncedAt: Math.floor(Date.now() / 1000),
        messageCount: params.adopted.messageCount,
        ownerPlatformId: params.adopted.ownerPlatformId,
      })
    }

    // Zero-cost skip in incremental mode when remote session has no newer messages than local DB
    if (
      params.mode === 'incremental' &&
      existingLocalId &&
      effectiveLastSyncedTs > 0 &&
      params.startTime === undefined &&
      params.endTime === undefined &&
      typeof params.remoteSortTimestamp === 'number' &&
      params.remoteSortTimestamp > 0 &&
      params.remoteSortTimestamp <= effectiveLastSyncedTs
    ) {
      return { localSessionId: existingLocalId, newMessageCount: 0, duplicateCount: 0 }
    }

    // Incremental overlap of 120s prevents boundary drops while platformMessageId guarantees zero duplicates.
    let fetchStartTime = params.startTime
    if (params.mode === 'incremental' && existingLocalId && effectiveLastSyncedTs > 0 && fetchStartTime === undefined) {
      fetchStartTime = Math.max(0, effectiveLastSyncedTs - 120)
    }

    // Fast single-request NDJSON path for full/initial syncs (50-100x faster than 500-msg pagination)
    if (fetchStartTime === undefined && params.endTime === undefined) {
      const fastOutcome = await this.tryFastStreamSync(job, params, existingLocalId, existingLink)
      if (fastOutcome) return fastOutcome
    }

    const allMessages: SidecarMessageItem[] = []
    let page = 1
    const pageSize = 500
    for (;;) {
      if (this.cancelFlags.has(job.jobId)) {
        throw new Error('Sync cancelled')
      }
      const res = await this.sidecar.requestJson<SidecarMessagesPage>('GET', '/api/messages', {
        query: {
          talker: params.talker,
          page,
          page_size: pageSize,
          emoji_mode: 'token',
          start_time: fetchStartTime,
          end_time: params.endTime,
        },
        timeoutMs: 120_000,
      })
      const batch = res.messages ?? []
      allMessages.push(...batch)
      job.fetchedMessages += batch.length
      if (!res.has_more || batch.length === 0) break
      page++
      if (page > 2000) break
    }

    allMessages.sort((a, b) => a.timestamp - b.timestamp || (a.server_id || 0) - (b.server_id || 0))

    if (allMessages.length === 0) {
      return { localSessionId: existingLocalId || '', newMessageCount: 0, duplicateCount: 0 }
    }

    // Resolve owner platformId (self)
    let ownerPlatformId = existingLink?.ownerPlatformId || ''
    if (!ownerPlatformId) {
      const selfMsg = allMessages.find((m) => m.is_sender && m.sender)
      ownerPlatformId = selfMsg?.sender || (params.account ? params.account.replace(/_[0-9a-fA-F]{4}$/, '') : 'self')
    }

    // Collect unique members with real avatar proxy URLs
    const members = new Map<string, { accountName: string; avatar: string }>()
    members.set(ownerPlatformId, {
      accountName: '我',
      avatar: buildAvatarProxyUrl(ownerPlatformId),
    })

    const mediaEntries: Record<string, WeChatMediaMeta> = {}
    let maxTs = existingLink?.lastSyncedTs ?? 0

    for (const msg of allMessages) {
      if (msg.timestamp > maxTs) maxTs = msg.timestamp
      const senderId = msg.sender || (msg.is_sender ? ownerPlatformId : params.talker || 'other')
      if (!members.has(senderId)) {
        members.set(senderId, {
          accountName: msg.is_sender ? '我' : msg.sender_name || senderId,
          avatar: buildAvatarProxyUrl(senderId),
        })
      }

      const platformMessageId =
        msg.server_id > 0 ? String(msg.server_id) : `local_${msg.local_id ?? 0}_${msg.timestamp}`
      const mediaKind = mapMediaKind(msg.type_name)
      if (mediaKind) {
        const extra = msg.extra ?? {}
        mediaEntries[platformMessageId] = {
          platformMessageId,
          serverId: msg.server_id || 0,
          localId: msg.local_id || 0,
          timestamp: msg.timestamp,
          typeName: msg.type_name,
          kind: mediaKind,
          md5: typeof extra.md5 === 'string' ? extra.md5 : undefined,
          packedHex: typeof extra.packed_hex === 'string' ? extra.packed_hex : undefined,
          duration:
            typeof extra.duration === 'number'
              ? extra.duration
              : typeof extra.voice_len === 'number'
                ? extra.voice_len
                : undefined,
          filename: typeof extra.filename === 'string' ? extra.filename : undefined,
          title: typeof extra.title === 'string' ? extra.title : undefined,
          url: typeof extra.url === 'string' ? extra.url : undefined,
          extra,
        }
      }
    }

    // Write ChatLab JSONL v0.0.2 temp file
    const tempDir = createChatLabTempDir('sync', 'wechat-sync-')
    const jsonlPath = path.join(tempDir, 'session.jsonl')
    try {
      const meta: Record<string, unknown> = {
        name: params.displayName,
        platform: 'weixin',
        type: params.category === 'group' ? 'group' : 'private',
        ownerId: ownerPlatformId,
      }
      if (params.category === 'group') {
        meta.groupId = params.talker
        meta.groupAvatar = buildAvatarProxyUrl(params.talker)
      }

      const lines: string[] = [
        JSON.stringify({
          _type: 'header',
          chatlab: {
            version: '0.0.2',
            exportedAt: Math.floor(Date.now() / 1000),
            generator: 'ChatLab-WeChatBridge',
          },
          meta,
        }),
      ]

      for (const [platformId, info] of members) {
        lines.push(
          JSON.stringify({
            _type: 'member',
            platformId,
            accountName: info.accountName,
            avatar: info.avatar,
          })
        )
      }

      for (const msg of allMessages) {
        const senderId = msg.sender || (msg.is_sender ? ownerPlatformId : params.talker || 'other')
        const memberInfo = members.get(senderId)
        const platformMessageId =
          msg.server_id > 0 ? String(msg.server_id) : `local_${msg.local_id ?? 0}_${msg.timestamp}`
        lines.push(
          JSON.stringify({
            _type: 'message',
            sender: senderId,
            accountName: memberInfo?.accountName || (msg.is_sender ? '我' : params.displayName),
            timestamp: msg.timestamp,
            type: WECHAT_TYPE_TO_CHATLAB[msg.type_name] ?? MessageType.OTHER,
            content: msg.content ?? '',
            platformMessageId,
          })
        )
      }

      fs.writeFileSync(jsonlPath, `${lines.join('\n')}\n`, { encoding: 'utf8', mode: 0o600 })

      const importOutcome = await withDataDirImportLock(this.dbManager.getUserDataDir(), async () => {
        if (existingLocalId) {
          const inc = await incrementalImport(
            existingLocalId,
            jsonlPath,
            {
              openDatabase: (id) => this.dbManager.openRawSessionDatabase(id, { create: false }),
              onProgress: () => {},
            },
            { formatId: PARSER_FORMAT_IDS.CHATLAB_JSONL }
          )
          if (!inc.success) {
            throw new Error(inc.error || 'Incremental WeChat sync failed')
          }
          return {
            localSessionId: existingLocalId,
            newMessageCount: inc.newMessageCount,
            duplicateCount: inc.batch?.duplicateCount ?? 0,
          }
        }

        const full = await streamingImport(
          jsonlPath,
          {
            openDatabase: (id) =>
              this.dbManager.openRawSessionDatabase(id, { create: true, initializeChatTables: true }),
            deleteDatabase: (id) => this.dbManager.deleteSessionDatabaseFiles(id),
            onProgress: () => {},
          },
          { formatId: PARSER_FORMAT_IDS.CHATLAB_JSONL }
        )
        if (!full.success || !full.sessionId) {
          throw new Error(full.error || 'Full WeChat sync failed')
        }
        return {
          localSessionId: full.sessionId,
          newMessageCount: allMessages.length,
          duplicateCount: 0,
        }
      })

      // Ensure member avatars & group avatar are populated in the local DB even after incremental sync
      try {
        const db = this.dbManager.openRawSessionDatabase(importOutcome.localSessionId, { create: false })
        const updateAvatar = db.prepare(
          `UPDATE member SET avatar = ? WHERE platform_id = ? AND (avatar IS NULL OR avatar = '')`
        )
        for (const [platformId, info] of members) {
          updateAvatar.run(info.avatar, platformId)
        }
        if (params.category === 'group') {
          db.prepare(`UPDATE meta SET group_avatar = ? WHERE group_avatar IS NULL OR group_avatar = ''`).run(
            buildAvatarProxyUrl(params.talker)
          )
        }
        const totalRow = db.prepare('SELECT COUNT(*) as cnt FROM message').get() as { cnt: number } | undefined
        const link: WeChatSessionLink = {
          localSessionId: importOutcome.localSessionId,
          account: params.account,
          talker: params.talker,
          displayName: params.displayName,
          category: params.category,
          lastSyncedTs: maxTs,
          lastSyncedAt: Math.floor(Date.now() / 1000),
          messageCount: totalRow?.cnt ?? allMessages.length,
          ownerPlatformId,
        }
        this.store.upsertSessionLink(link)
      } catch (err) {
        appLogger.warn('wechat-bridge', `Post-sync metadata update failed: ${err}`)
      }

      this.store.mergeSessionMediaMap(importOutcome.localSessionId, mediaEntries)
      return importOutcome
    } finally {
      removeChatLabTempDir(tempDir, 'sync')
    }
  }

  /**
   * Fast single-request NDJSON import via `/api/report/chatlab-stream?talker=<wxid>`.
   * Reads an entire 70k+ message conversation in 1 SQLite query instead of 150 paginated HTTP round-trips.
   */
  private async tryFastStreamSync(
    job: DirectSyncProgress,
    params: {
      account: string
      talker: string
      displayName: string
      category: string
      mode: 'incremental' | 'full'
    },
    existingLocalId: string | undefined,
    existingLink: WeChatSessionLink | null
  ): Promise<{ localSessionId: string; newMessageCount: number; duplicateCount: number } | null> {
    let rawResp
    try {
      rawResp = await this.sidecar.requestRaw('GET', '/api/report/chatlab-stream', {
        query: { talker: params.talker },
        timeoutMs: 180_000,
      })
    } catch {
      return null
    }
    if (rawResp.status !== 200 || !rawResp.body.length) {
      return null
    }
    if (this.cancelFlags.has(job.jobId)) {
      throw new Error('Sync cancelled')
    }

    const rawLines = rawResp.body.toString('utf8').split('\n')
    const outLines: string[] = []
    const members = new Map<string, { accountName: string; avatar: string }>()
    let ownerPlatformId = existingLink?.ownerPlatformId || ''
    let maxTs = existingLink?.lastSyncedTs ?? 0
    let messageCount = 0

    for (const rawLine of rawLines) {
      const trimmed = rawLine.trim()
      if (!trimmed) continue
      let obj: Record<string, unknown>
      try {
        obj = JSON.parse(trimmed) as Record<string, unknown>
      } catch {
        continue
      }
      const recType = obj._type
      if (recType === 'header') {
        const meta = (obj.meta ?? {}) as Record<string, unknown>
        if (!ownerPlatformId && typeof meta.ownerId === 'string' && meta.ownerId) {
          ownerPlatformId = meta.ownerId
        }
        if (params.category === 'group') {
          if (!meta.groupId) meta.groupId = params.talker
          if (!meta.groupAvatar) meta.groupAvatar = buildAvatarProxyUrl(params.talker)
          obj.meta = meta
        }
        outLines.push(JSON.stringify(obj))
      } else if (recType === 'member') {
        const pid = String(obj.platformId || '')
        const accName = String(obj.accountName || pid || params.displayName)
        if (pid) {
          const avatar = buildAvatarProxyUrl(pid)
          members.set(pid, { accountName: accName, avatar })
          obj.avatar = avatar
        }
        outLines.push(JSON.stringify(obj))
      } else if (recType === 'message') {
        const ts = Number(obj.timestamp || 0)
        if (ts > maxTs) maxTs = ts
        const sender = String(obj.sender || 'other')
        if (!obj.platformMessageId) {
          obj.platformMessageId = `wxs_${ts}_${sender}_${messageCount}`
        }
        messageCount++
        outLines.push(JSON.stringify(obj))
      }
    }

    job.fetchedMessages += messageCount

    if (messageCount === 0) {
      return { localSessionId: existingLocalId || '', newMessageCount: 0, duplicateCount: 0 }
    }

    const tempDir = createChatLabTempDir('sync', 'wechat-fast-')
    const jsonlPath = path.join(tempDir, 'session.jsonl')
    try {
      fs.writeFileSync(jsonlPath, `${outLines.join('\n')}\n`, { encoding: 'utf8', mode: 0o600 })

      const importOutcome = await withDataDirImportLock(this.dbManager.getUserDataDir(), async () => {
        if (existingLocalId) {
          const inc = await incrementalImport(
            existingLocalId,
            jsonlPath,
            {
              openDatabase: (id) => this.dbManager.openRawSessionDatabase(id, { create: false }),
              onProgress: () => {},
            },
            { formatId: PARSER_FORMAT_IDS.CHATLAB_JSONL }
          )
          if (!inc.success) {
            throw new Error(inc.error || 'Incremental fast WeChat sync failed')
          }
          return {
            localSessionId: existingLocalId,
            newMessageCount: inc.newMessageCount,
            duplicateCount: inc.batch?.duplicateCount ?? 0,
          }
        }

        const full = await streamingImport(
          jsonlPath,
          {
            openDatabase: (id) =>
              this.dbManager.openRawSessionDatabase(id, { create: true, initializeChatTables: true }),
            deleteDatabase: (id) => this.dbManager.deleteSessionDatabaseFiles(id),
            onProgress: () => {},
          },
          { formatId: PARSER_FORMAT_IDS.CHATLAB_JSONL }
        )
        if (!full.success || !full.sessionId) {
          throw new Error(full.error || 'Full fast WeChat sync failed')
        }
        return {
          localSessionId: full.sessionId,
          newMessageCount: messageCount,
          duplicateCount: 0,
        }
      })

      try {
        const db = this.dbManager.openRawSessionDatabase(importOutcome.localSessionId, { create: false })
        const updateAvatar = db.prepare(
          `UPDATE member SET avatar = ? WHERE platform_id = ? AND (avatar IS NULL OR avatar = '')`
        )
        for (const [platformId, info] of members) {
          updateAvatar.run(info.avatar, platformId)
        }
        if (params.category === 'group') {
          db.prepare(`UPDATE meta SET group_avatar = ? WHERE group_avatar IS NULL OR group_avatar = ''`).run(
            buildAvatarProxyUrl(params.talker)
          )
        }
        const totalRow = db.prepare('SELECT COUNT(*) as cnt FROM message').get() as { cnt: number } | undefined
        const link: WeChatSessionLink = {
          localSessionId: importOutcome.localSessionId,
          account: params.account,
          talker: params.talker,
          displayName: params.displayName,
          category: params.category,
          lastSyncedTs: maxTs,
          lastSyncedAt: Math.floor(Date.now() / 1000),
          messageCount: totalRow?.cnt ?? messageCount,
          ownerPlatformId:
            ownerPlatformId || (params.account ? params.account.replace(/_[0-9a-fA-F]{4}$/, '') : 'self'),
        }
        this.store.upsertSessionLink(link)
      } catch (err) {
        appLogger.warn('wechat-bridge', `Post-fast-sync metadata update failed: ${err}`)
      }

      return importOutcome
    } finally {
      removeChatLabTempDir(tempDir, 'sync')
    }
  }
}
