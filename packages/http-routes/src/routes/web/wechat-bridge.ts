/**
 * Shared HTTP routes for WeChat 4.x Direct Bridge, Rich Media, Voice Whisper,
 * FTS5 Full-Text Search, Multi-Format Batch Export, Same-Source Recap Studio,
 * AI Deep-Read (`agy` / LLM), and E2EE Share Management.
 *
 * Mounted under `/_web/wechat-bridge/*` for both Electron Desktop and CLI Web.
 */

import * as fs from 'node:fs'
import type { FastifyInstance, FastifyReply } from 'fastify'
import {
  WeChatBridgeService,
  appLogger,
  type BatchExportRequest,
  type DirectSyncSessionRequest,
  type RecapAiInsights,
  type WeChatBridgeConfig,
} from '@openchatlab/node-runtime'
import type { RuntimeRouteContext } from '../../context/runtime'
import type { ServiceRouteContext } from '../../context/services'
import type { StorageRouteContext } from '../../context/storage'

type WeChatBridgeRouteContext = Pick<RuntimeRouteContext, 'dbManager' | 'pathProvider' | 'nativeBinding'> &
  Pick<ServiceRouteContext, 'wechatBridgeService'> &
  Pick<StorageRouteContext, 'openDirectory' | 'showInFolder'>

function sendError(reply: FastifyReply, err: unknown, fallbackStatus = 500) {
  const message = err instanceof Error ? err.message : String(err)
  const status = /not found|不存在|未找到/i.test(message)
    ? 404
    : /invalid|缺少|请先|尚未配置|unsupported|supported on macOS/i.test(message)
      ? 400
      : fallbackStatus
  return reply.code(status).send({ error: message })
}

export function registerWeChatBridgeRoutes(server: FastifyInstance, ctx: WeChatBridgeRouteContext): void {
  const bridge =
    ctx.wechatBridgeService ??
    new WeChatBridgeService({
      systemDir: ctx.pathProvider.getSystemDir(),
      dbManager: ctx.dbManager,
      nativeBinding: ctx.nativeBinding,
    })

  // ==================== Config & Sidecar Status ====================

  server.get('/_web/wechat-bridge/config', async () => {
    return bridge.getPublicConfig()
  })

  server.patch<{ Body: Partial<WeChatBridgeConfig> & { shareAdminToken?: string } }>(
    '/_web/wechat-bridge/config',
    async (request, reply) => {
      try {
        return bridge.updateConfig(request.body ?? {})
      } catch (err) {
        return sendError(reply, err, 400)
      }
    }
  )

  server.get<{ Querystring: { probe?: string } }>('/_web/wechat-bridge/status', async (request, reply) => {
    try {
      const probe = request.query?.probe === '1' || request.query?.probe === 'true'
      return await bridge.sidecar.getStatus(probe)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.post('/_web/wechat-bridge/sidecar/start', async (_request, reply) => {
    try {
      await bridge.sidecar.ensureStarted()
      return await bridge.sidecar.getStatus(true)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.post('/_web/wechat-bridge/sidecar/stop', async () => {
    await bridge.sidecar.stop()
    return { ok: true }
  })

  // ==================== WeChat 4.x Account & Keychain Management ====================

  const postProxyRoutes: Array<[string, string]> = [
    ['/_web/wechat-bridge/accounts/switch', '/api/accounts/switch'],
    ['/_web/wechat-bridge/accounts/import-key', '/api/accounts/import-key'],
    ['/_web/wechat-bridge/accounts/verify', '/api/accounts/verify'],
    ['/_web/wechat-bridge/accounts/auto-media-key', '/api/accounts/auto-media-key'],
    ['/_web/wechat-bridge/accounts/import-media-key', '/api/accounts/import-media-key'],
    ['/_web/wechat-bridge/accounts/auto-capture/start', '/api/accounts/auto-capture/start'],
    ['/_web/wechat-bridge/accounts/auto-capture/cancel', '/api/accounts/auto-capture/cancel'],
    ['/_web/wechat-bridge/cache/clear', '/api/cache/clear'],
  ]

  for (const [routePath, sidecarPath] of postProxyRoutes) {
    server.post<{ Body: Record<string, unknown> }>(routePath, async (request, reply) => {
      try {
        return await bridge.sidecar.requestJson('POST', sidecarPath, {
          body: request.body ?? {},
          timeoutMs: 120_000,
        })
      } catch (err) {
        return sendError(reply, err)
      }
    })
  }

  server.get('/_web/wechat-bridge/accounts/auto-capture/status', async (_request, reply) => {
    try {
      return await bridge.sidecar.requestJson('GET', '/api/accounts/auto-capture/status')
    } catch (err) {
      return sendError(reply, err)
    }
  })

  // ==================== Remote Sessions & Direct Incremental Sync ====================

  server.get<{ Querystring: { category?: string; q?: string; counts?: string } }>(
    '/_web/wechat-bridge/remote-sessions',
    async (request, reply) => {
      try {
        const res = await bridge.sidecar.requestJson<{ sessions: unknown[] }>('GET', '/api/sessions', {
          query: {
            category: request.query?.category,
            q: request.query?.q,
            counts: request.query?.counts ?? '1',
            emoji_mode: 'token',
          },
          timeoutMs: 60_000,
        })
        return {
          sessions: res.sessions ?? [],
          links: bridge.store.listSessionLinks(),
        }
      } catch (err) {
        return sendError(reply, err)
      }
    }
  )

  server.get('/_web/wechat-bridge/links', async () => {
    return { links: bridge.store.listSessionLinks() }
  })

  server.get<{ Params: { sessionId: string } }>('/_web/wechat-bridge/links/:sessionId', async (request) => {
    const link = bridge.store.getSessionLink(request.params.sessionId)
    const mediaMap = bridge.store.getSessionMediaMap(request.params.sessionId)
    const transcripts = bridge.store.getTranscriptMap(request.params.sessionId)
    return { link, mediaMap, transcripts }
  })

  server.post<{ Body: { sessions: DirectSyncSessionRequest[] } }>(
    '/_web/wechat-bridge/sync/start',
    async (request, reply) => {
      try {
        const list = request.body?.sessions
        if (!Array.isArray(list) || list.length === 0) {
          return reply.code(400).send({ error: '请至少选择一个需要同步的微信会话' })
        }
        return bridge.directSync.startSyncBatch(list)
      } catch (err) {
        return sendError(reply, err)
      }
    }
  )

  server.get<{ Params: { jobId: string } }>('/_web/wechat-bridge/sync/status/:jobId', async (request, reply) => {
    const job = bridge.directSync.getJob(request.params.jobId)
    if (!job) return reply.code(404).send({ error: 'Sync job not found' })
    return job
  })

  server.post<{ Params: { jobId: string } }>('/_web/wechat-bridge/sync/cancel/:jobId', async (request) => {
    return { ok: bridge.directSync.cancelJob(request.params.jobId) }
  })

  // ==================== Rich Media, Emoji & Real Avatar Proxy ====================

  server.get<{ Params: { wxid: string } }>('/_web/wechat-bridge/avatar/:wxid', async (request, reply) => {
    const wxid = (request.params.wxid || '').trim()
    if (!wxid) return reply.code(404).send()

    const resolved = await bridge.resolveAvatar(wxid)
    if (!resolved) return reply.code(404).send()

    reply
      .code(200)
      .header('Content-Type', resolved.contentType)
      .header('Access-Control-Allow-Origin', '*')
      .header('Cache-Control', 'private, max-age=86400')
    return reply.send(resolved.body)
  })

  server.get('/_web/wechat-bridge/emoji/map', async () => {
    try {
      return await bridge.sidecar.requestJson('GET', '/api/wechat-emoji/map', { timeoutMs: 15_000 })
    } catch {
      return { available: false, count: 0, tokens: {}, codes: {} }
    }
  })

  server.get<{ Params: { file: string } }>('/_web/wechat-bridge/emoji/:file', async (request, reply) => {
    try {
      const resp = await bridge.sidecar.requestRaw(
        'GET',
        `/api/wechat-emoji/${encodeURIComponent(request.params.file)}`,
        {
          timeoutMs: 15_000,
        }
      )
      if (resp.status !== 200) return reply.code(resp.status).send()
      reply
        .code(200)
        .header('Content-Type', resp.headers['content-type'] || 'image/png')
        .header('Cache-Control', 'private, max-age=604800')
      return reply.send(resp.body)
    } catch {
      return reply.code(404).send()
    }
  })

  server.get<{
    Querystring: {
      sessionId?: string
      platformMessageId?: string
      kind?: string
      md5?: string
      packed_hex?: string
      talker?: string
      server_id?: string
      local_id?: string
      timestamp?: string
    }
  }>('/_web/wechat-bridge/media', async (request, reply) => {
    try {
      const q = request.query ?? {}
      let talker = q.talker || ''
      let kind = q.kind || ''
      let md5 = q.md5 || ''
      let packedHex = q.packed_hex || ''
      let serverId = q.server_id || ''
      let localId = q.local_id || ''
      let timestamp = q.timestamp || ''

      if (q.sessionId) {
        const link = bridge.store.getSessionLink(q.sessionId)
        if (link && !talker) talker = link.talker
        if (q.platformMessageId) {
          let meta = bridge.store.getSessionMediaMap(q.sessionId)[q.platformMessageId]
          if (!meta || (!meta.md5 && !meta.packedHex && !meta.serverId && !meta.localId)) {
            meta = (await bridge.resolveMediaMeta(q.sessionId, q.platformMessageId, kind)) ?? meta
          }
          if (meta) {
            kind = kind || meta.kind
            md5 = md5 || meta.md5 || ''
            packedHex = packedHex || meta.packedHex || ''
            serverId = serverId || (meta.serverId ? String(meta.serverId) : '')
            localId = localId || (meta.localId ? String(meta.localId) : '')
            timestamp = timestamp || (meta.timestamp ? String(meta.timestamp) : '')
          }
        }
      }

      const fwdHeaders: Record<string, string> = {}
      if (typeof request.headers.range === 'string') {
        fwdHeaders.Range = request.headers.range
      }

      const resp = await bridge.sidecar.requestRaw('GET', '/api/media', {
        query: {
          kind,
          md5,
          packed_hex: packedHex,
          talker,
          server_id: serverId,
          local_id: localId,
          timestamp,
        },
        headers: fwdHeaders,
        timeoutMs: 60_000,
      })

      reply.code(resp.status)
      for (const h of ['content-type', 'content-range', 'accept-ranges', 'content-disposition']) {
        if (resp.headers[h]) reply.header(h, resp.headers[h])
      }
      reply.header('Cache-Control', 'private, max-age=3600')
      return reply.send(resp.body)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  // ==================== On-Demand Whisper Voice Transcription ====================

  server.post<{
    Body: {
      sessionId: string
      platformMessageId: string
      messageId?: number
      model?: string
      writeBackToDb?: boolean
      force?: boolean
    }
  }>('/_web/wechat-bridge/voice/transcribe', async (request, reply) => {
    try {
      const body = request.body
      if (!body?.sessionId || !body?.platformMessageId) {
        return reply.code(400).send({ error: '缺少 sessionId 或 platformMessageId' })
      }
      return await bridge.voice.transcribe(body)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  // ==================== FTS5 Full-Text Search ====================

  server.get('/_web/wechat-bridge/fts/status', async () => {
    return bridge.fts.getStatus()
  })

  server.post<{ Body: { sessionIds?: string[] } }>('/_web/wechat-bridge/fts/build', async (request, reply) => {
    try {
      return bridge.fts.rebuildIndex(request.body?.sessionIds)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.post('/_web/wechat-bridge/fts/clear', async () => {
    bridge.fts.clearIndex()
    return { ok: true }
  })

  server.get<{
    Querystring: {
      q?: string
      sessionId?: string
      sender?: string
      type?: string
      startTs?: string
      endTs?: string
      limit?: string
      offset?: string
    }
  }>('/_web/wechat-bridge/fts/search', async (request, reply) => {
    try {
      const q = request.query ?? {}
      return bridge.fts.search({
        query: q.q || '',
        sessionId: q.sessionId || undefined,
        senderKeyword: q.sender || undefined,
        messageType: q.type !== undefined && q.type !== '' ? Number(q.type) : undefined,
        startTs: q.startTs ? Number(q.startTs) : undefined,
        endTs: q.endTs ? Number(q.endTs) : undefined,
        limit: q.limit ? Number(q.limit) : 50,
        offset: q.offset ? Number(q.offset) : 0,
      })
    } catch (err) {
      return sendError(reply, err)
    }
  })

  // ==================== Multi-Step Batch Export Center ====================

  server.post<{ Body: BatchExportRequest }>('/_web/wechat-bridge/export/start', async (request, reply) => {
    try {
      const body = request.body
      if (!Array.isArray(body?.sessionIds) || body.sessionIds.length === 0) {
        return reply.code(400).send({ error: '请至少选择一个会话进行导出' })
      }
      return bridge.batchExport.startBatchExport(body)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.get<{ Params: { jobId: string } }>('/_web/wechat-bridge/export/status/:jobId', async (request, reply) => {
    const job = bridge.batchExport.getJob(request.params.jobId)
    if (!job) return reply.code(404).send({ error: 'Export job not found' })
    return job
  })

  server.post<{ Params: { jobId: string } }>('/_web/wechat-bridge/export/cancel/:jobId', async (request) => {
    return { ok: bridge.batchExport.cancelJob(request.params.jobId) }
  })

  server.post<{ Body: { path: string } }>('/_web/wechat-bridge/open-path', async (request, reply) => {
    const target = String(request.body?.path || '').trim()
    if (!target || !fs.existsSync(target)) {
      return reply.code(404).send({ error: '路径不存在' })
    }
    try {
      const stat = fs.statSync(target)
      if (stat.isDirectory()) {
        await ctx.openDirectory?.(target)
      } else {
        await ctx.showInFolder?.(target)
      }
      return { ok: true }
    } catch (err) {
      return sendError(reply, err)
    }
  })

  // ==================== Same-Source Recap Studio + AI Deep-Read + E2EE Share ====================

  server.post<{
    Body: {
      sessionId: string
      startTs?: number
      endTs?: number
      timezone?: string
      selfName?: string
      peerName?: string
      includeAvatars?: boolean
    }
  }>('/_web/wechat-bridge/recap/build', async (request, reply) => {
    try {
      const body = request.body
      if (!body?.sessionId) return reply.code(400).send({ error: '缺少 sessionId' })
      const { cacheKey, insight } = bridge.recapAi.getCachedInsight(body.sessionId, body.startTs, body.endTs)
      const recap = await bridge.buildRecap({
        sessionId: body.sessionId,
        startTs: body.startTs,
        endTs: body.endTs,
        timezone: body.timezone,
        selfName: body.selfName,
        peerName: body.peerName,
        includeAvatars: body.includeAvatars,
        aiInsights: insight,
      })
      return { cacheKey, recap }
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.post<{
    Body: {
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
    }
  }>('/_web/wechat-bridge/recap/ai/start', async (request, reply) => {
    try {
      const body = request.body
      if (!body?.sessionId) return reply.code(400).send({ error: '缺少 sessionId' })
      return bridge.recapAi.startDeepRead(body)
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.get<{ Params: { jobId: string } }>('/_web/wechat-bridge/recap/ai/status/:jobId', async (request, reply) => {
    const job = bridge.recapAi.getJob(request.params.jobId)
    if (!job) return reply.code(404).send({ error: 'AI job not found' })
    return job
  })

  server.post<{ Params: { jobId: string } }>('/_web/wechat-bridge/recap/ai/cancel/:jobId', async (request) => {
    return { ok: bridge.recapAi.cancelJob(request.params.jobId) }
  })

  server.post<{ Body: { cacheKey: string; patch: Partial<RecapAiInsights> } }>(
    '/_web/wechat-bridge/recap/ai/update',
    async (request, reply) => {
      try {
        const { cacheKey, patch } = request.body ?? {}
        if (!cacheKey) return reply.code(400).send({ error: '缺少 cacheKey' })
        const updated = bridge.recapAi.updateInsight(cacheKey, patch ?? {})
        return { ok: true, insight: updated }
      } catch (err) {
        return sendError(reply, err)
      }
    }
  )

  server.post<{
    Body: {
      sessionId: string
      startTs?: number
      endTs?: number
      timezone?: string
      selfName?: string
      peerName?: string
      title?: string
      subtitle?: string
      ttlSeconds?: number
      passcode?: string
      theme?:
        | 'ai_custom'
        | 'celestial'
        | 'sunset_film'
        | 'ocean_mist'
        | 'botanical'
        | 'editorial'
        | 'polaroid_warm'
        | 'nebula'
        | 'film'
      hideWords?: boolean
      hideCatchphrases?: boolean
      endpoint?: string
    }
  }>('/_web/wechat-bridge/recap/share/create', async (request, reply) => {
    try {
      const body = request.body
      if (!body?.sessionId) return reply.code(400).send({ error: '缺少 sessionId' })
      const { insight } = bridge.recapAi.getCachedInsight(body.sessionId, body.startTs, body.endTs)
      const recap = await bridge.buildRecap({
        sessionId: body.sessionId,
        startTs: body.startTs,
        endTs: body.endTs,
        timezone: body.timezone,
        selfName: body.selfName,
        peerName: body.peerName,
        includeAvatars: true,
        aiInsights: insight,
      })
      const record = await bridge.recapShare.publishShare({
        recap,
        title: body.title,
        subtitle: body.subtitle,
        ttlSeconds: body.ttlSeconds,
        passcode: body.passcode,
        theme: body.theme,
        hideWords: body.hideWords,
        hideCatchphrases: body.hideCatchphrases,
        endpoint: body.endpoint,
      })
      appLogger.info('wechat-bridge', 'Published E2EE recap share', { shareId: record.shareId })
      return { ok: true, record }
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.get('/_web/wechat-bridge/recap/share/list', async () => {
    return { shares: bridge.store.listShares() }
  })

  server.post<{ Body: { shareId: string } }>('/_web/wechat-bridge/recap/share/revoke', async (request, reply) => {
    try {
      return await bridge.recapShare.revokeShare(request.body?.shareId ?? '')
    } catch (err) {
      return sendError(reply, err)
    }
  })

  server.post<{ Body: { shareId: string } }>('/_web/wechat-bridge/recap/share/delete-record', async (request) => {
    return { ok: true, removed: bridge.store.removeShareRecord(request.body?.shareId ?? '') }
  })

  server.post('/_web/wechat-bridge/recap/share/purge-inactive', async () => {
    return { ok: true, removed: bridge.store.purgeInactiveShares() }
  })
}
