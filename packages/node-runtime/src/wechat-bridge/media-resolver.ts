/**
 * On-demand WeChat 4.x rich media metadata resolver.
 *
 * Fast-stream synced sessions (`/api/report/chatlab-stream`) import 70k+ messages in ~3s
 * without per-message `md5`/`packed_hex`/`server_id` metadata. When a user views an image,
 * sticker, SILK voice, or video in ChatLab+, this resolver looks up the exact message in
 * the local WeChat sidecar via a targeted 2-second timestamp window (~5ms SQLite index query)
 * and persists the metadata into `media-map` so subsequent loads hit disk immediately.
 */

import { MessageType } from '@openchatlab/shared-types'
import type { DatabaseManager } from '../database-manager'
import type { WeChatBridgeStore } from './bridge-store'
import type { WeChatSidecarManager } from './sidecar-manager'
import type { WeChatMediaMeta } from './types'

interface SidecarMessageRow {
  server_id?: number
  local_id?: number
  timestamp?: number
  type_name?: string
  extra?: Record<string, unknown>
}

const KIND_TO_TYPE_NAMES: Record<WeChatMediaMeta['kind'], string[]> = {
  image: ['图片'],
  sticker: ['表情'],
  voice: ['语音'],
  video: ['视频'],
  file: ['文件'],
  link: ['链接', '小程序', '视频号'],
  other: [],
}

function messageTypeToKind(msgType: number): WeChatMediaMeta['kind'] | null {
  switch (msgType) {
    case MessageType.IMAGE:
      return 'image'
    case MessageType.EMOJI:
      return 'sticker'
    case MessageType.VOICE:
      return 'voice'
    case MessageType.VIDEO:
      return 'video'
    case MessageType.FILE:
      return 'file'
    case MessageType.LINK:
    case MessageType.SHARE:
      return 'link'
    default:
      return null
  }
}

function parseTimestampFromSyntheticId(platformMessageId: string): number {
  const m = platformMessageId.match(/^wxs_(\d{9,11})_/)
  return m ? Number(m[1]) : 0
}

export class WeChatMediaResolver {
  private readonly sidecar: WeChatSidecarManager
  private readonly store: WeChatBridgeStore
  private readonly dbManager: DatabaseManager
  private readonly inflight = new Map<string, Promise<WeChatMediaMeta | null>>()

  constructor(sidecar: WeChatSidecarManager, store: WeChatBridgeStore, dbManager: DatabaseManager) {
    this.sidecar = sidecar
    this.store = store
    this.dbManager = dbManager
  }

  async resolve(sessionId: string, platformMessageId: string, kindHint?: string): Promise<WeChatMediaMeta | null> {
    if (!sessionId || !platformMessageId) return null

    const existing = this.store.getSessionMediaMap(sessionId)[platformMessageId]
    if (existing && (existing.md5 || existing.packedHex || existing.serverId || existing.localId)) {
      return existing
    }

    const cacheKey = `${sessionId}|${platformMessageId}|${kindHint || ''}`
    const pending = this.inflight.get(cacheKey)
    if (pending) return pending

    const task = this.resolveFromSidecar(sessionId, platformMessageId, kindHint).finally(() => {
      this.inflight.delete(cacheKey)
    })
    this.inflight.set(cacheKey, task)
    return task
  }

  private async resolveFromSidecar(
    sessionId: string,
    platformMessageId: string,
    kindHint?: string
  ): Promise<WeChatMediaMeta | null> {
    const link = this.store.getSessionLink(sessionId)
    if (!link?.talker) return null

    let ts = parseTimestampFromSyntheticId(platformMessageId)
    let resolvedKind = (kindHint || '') as WeChatMediaMeta['kind'] | ''

    try {
      const db = this.dbManager.openReadonly(sessionId)
      if (db) {
        const row = db
          .prepare('SELECT ts, type FROM message WHERE platform_message_id = ? LIMIT 1')
          .get(platformMessageId) as { ts?: number; type?: number } | undefined
        if (row?.ts && row.ts > 0) ts = row.ts
        if (!resolvedKind && typeof row?.type === 'number') {
          resolvedKind = messageTypeToKind(row.type) ?? ''
        }
      }
    } catch {
      /* fallback to parsed ts */
    }

    const numericServerId = /^\d+$/.test(platformMessageId) ? Number(platformMessageId) : 0
    if (ts <= 0 && numericServerId <= 0) return null

    const targetTypeNames = resolvedKind && resolvedKind in KIND_TO_TYPE_NAMES ? KIND_TO_TYPE_NAMES[resolvedKind] : null
    const typeFilter = targetTypeNames && targetTypeNames.length === 1 ? targetTypeNames[0] : undefined

    try {
      const resp = await this.sidecar.requestJson<{ messages?: SidecarMessageRow[] }>('GET', '/api/messages', {
        query: {
          talker: link.talker,
          page: 1,
          page_size: 30,
          type: typeFilter,
          start_time: ts > 0 ? Math.max(0, ts - 2) : undefined,
          end_time: ts > 0 ? ts + 2 : undefined,
        },
        timeoutMs: 15_000,
      })

      const candidates = resp.messages ?? []
      if (candidates.length === 0) return null

      let best: SidecarMessageRow | null = null
      if (numericServerId > 0) {
        best = candidates.find((c) => Number(c.server_id || 0) === numericServerId) ?? null
      }
      if (!best) {
        const filtered = targetTypeNames
          ? candidates.filter((c) => c.type_name && targetTypeNames.includes(c.type_name))
          : candidates
        const pool = filtered.length > 0 ? filtered : candidates
        pool.sort((a, b) => Math.abs(Number(a.timestamp || 0) - ts) - Math.abs(Number(b.timestamp || 0) - ts))
        best = pool[0] ?? null
      }

      if (!best) return null
      const extra = best.extra ?? {}
      const kind: WeChatMediaMeta['kind'] = (resolvedKind ||
        (best.type_name === '语音'
          ? 'voice'
          : best.type_name === '视频'
            ? 'video'
            : best.type_name === '表情'
              ? 'sticker'
              : 'image')) as WeChatMediaMeta['kind']

      const meta: WeChatMediaMeta = {
        platformMessageId,
        serverId: Number(best.server_id || 0),
        localId: Number(best.local_id || 0),
        timestamp: Number(best.timestamp || ts),
        typeName: best.type_name || '',
        kind,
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

      this.store.mergeSessionMediaMap(sessionId, { [platformMessageId]: meta })
      return meta
    } catch {
      return null
    }
  }
}
