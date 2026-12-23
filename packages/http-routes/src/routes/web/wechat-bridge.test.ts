import { describe, it, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import * as fs from 'node:fs'
import * as http from 'node:http'
import * as os from 'node:os'
import * as path from 'node:path'
import Database from 'better-sqlite3'
import Fastify from 'fastify'
import { CHAT_DB_SCHEMA } from '@openchatlab/core'
import {
  DatabaseManager,
  NodePathProvider,
  WeChatBridgeService,
  decryptRecapEnvelope,
  type EncryptedRecapEnvelope,
} from '@openchatlab/node-runtime'
import { registerWeChatBridgeRoutes } from './wechat-bridge'

function createIsolatedRouteEnv() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'chatlab-wx-routes-'))
  const systemDir = path.join(root, 'system')
  fs.mkdirSync(systemDir, { recursive: true })
  const pathProvider = new NodePathProvider(root)
  fs.mkdirSync(pathProvider.getDatabaseDir(), { recursive: true })

  const sessionId = 'route_sess_01'
  const db = new Database(path.join(pathProvider.getDatabaseDir(), `${sessionId}.db`))
  db.exec(CHAT_DB_SCHEMA)
  db.prepare(
    `INSERT INTO meta (name, platform, type, imported_at, owner_id) VALUES ('测试对话', 'weixin', 'private', 1700000000, 'u_self')`
  ).run()
  db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (1, 'u_self', '我')`).run()
  db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (2, 'u_peer', '阿星')`).run()

  const ts1 = Math.floor(Date.parse('2025-06-01T15:10:00Z') / 1000) // BJ 23:10
  const ts2 = Math.floor(Date.parse('2025-06-01T16:40:00Z') / 1000) // BJ 00:40 next day
  const ins = db.prepare(
    `INSERT INTO message (sender_id, ts, type, content, platform_message_id) VALUES (?, ?, ?, ?, ?)`
  )
  ins.run(1, ts1, 0, '明天去海边看日出吧', '90001')
  ins.run(2, ts2, 0, '太好了，记得带防晒和胶片机！', '90002')
  db.close()

  const dbManager = new DatabaseManager(pathProvider, { runtime: { kind: 'cli', version: '0.38.0' } })
  const pdfGenerated: string[] = []
  const bridge = new WeChatBridgeService({
    systemDir,
    dbManager,
    renderPdf: async (html, outputPath) => {
      pdfGenerated.push(outputPath)
      fs.writeFileSync(outputPath, `%PDF-1.4\n%length:${html.length}\n`, 'utf8')
    },
  })

  const server = Fastify()
  registerWeChatBridgeRoutes(server, {
    dbManager,
    pathProvider,
    wechatBridgeService: bridge,
  })

  return { root, systemDir, sessionId, dbManager, bridge, server, pdfGenerated }
}

describe('WeChat Bridge HTTP Routes E2E', () => {
  const cleanups: Array<() => Promise<void> | void> = []

  afterEach(async () => {
    while (cleanups.length > 0) {
      const fn = cleanups.pop()!
      await fn()
    }
  })

  it('serves config, FTS5 build/search, batch export (incl. PDF), recap build, and Easter-egg edits', async () => {
    const env = createIsolatedRouteEnv()
    cleanups.push(async () => {
      await env.server.close()
      await env.bridge.close()
      env.dbManager.closeAll()
      fs.rmSync(env.root, { recursive: true, force: true })
    })

    // 1. Config GET & PATCH
    const cfgRes = await env.server.inject({ method: 'GET', url: '/_web/wechat-bridge/config' })
    assert.equal(cfgRes.statusCode, 200)
    const cfgJson = cfgRes.json()
    assert.equal(cfgJson.aiMainModel, 'gemini-4-neon-high')
    assert.equal(cfgJson.aiMapModel, 'gemini-4-hydrogen-medium')

    const patchRes = await env.server.inject({
      method: 'PATCH',
      url: '/_web/wechat-bridge/config',
      payload: { whisperModel: 'mlx-community/whisper-large-v3-turbo' },
    })
    assert.equal(patchRes.statusCode, 200)

    // 2. FTS5 build & Chinese search
    const buildFts = await env.server.inject({
      method: 'POST',
      url: '/_web/wechat-bridge/fts/build',
      payload: { sessionIds: [env.sessionId] },
    })
    assert.equal(buildFts.statusCode, 200)
    assert.equal(buildFts.json().indexedMessages, 2)

    const searchFts = await env.server.inject({
      method: 'GET',
      url: `/_web/wechat-bridge/fts/search?q=${encodeURIComponent('胶片机')}&sessionId=${env.sessionId}`,
    })
    assert.equal(searchFts.statusCode, 200)
    assert.equal(searchFts.json().hits.length, 1)
    assert.equal(searchFts.json().hits[0].platformMessageId, '90002')

    // 3. Batch Export PDF via injected renderer
    const outDir = path.join(env.root, 'pdf-out')
    const expStart = await env.server.inject({
      method: 'POST',
      url: '/_web/wechat-bridge/export/start',
      payload: {
        sessionIds: [env.sessionId],
        format: 'pdf',
        allTime: true,
        outDir,
        timezone: 'Asia/Shanghai',
      },
    })
    assert.equal(expStart.statusCode, 200)
    const jobId = expStart.json().jobId as string

    let expStatus: any = null
    for (let i = 0; i < 40; i++) {
      const r = await env.server.inject({ method: 'GET', url: `/_web/wechat-bridge/export/status/${jobId}` })
      expStatus = r.json()
      if (expStatus.status !== 'running') break
      await new Promise((res) => setTimeout(res, 20))
    }
    assert.equal(expStatus.status, 'completed')
    assert.equal(env.pdfGenerated.length, 1)
    assert.equal(fs.existsSync(env.pdfGenerated[0]), true)

    // 4. Same-source Recap build + Easter Egg editor update
    const recapRes = await env.server.inject({
      method: 'POST',
      url: '/_web/wechat-bridge/recap/build',
      payload: { sessionId: env.sessionId, timezone: 'Asia/Shanghai', includeAvatars: false },
    })
    assert.equal(recapRes.statusCode, 200)
    const { cacheKey, recap } = recapRes.json()
    assert.equal(recap.metrics.totalMessages, 2)
    assert.equal(recap.charts.hourly[23].messageCount, 1)
    assert.equal(recap.charts.hourly[0].messageCount, 1)

    const editRes = await env.server.inject({
      method: 'POST',
      url: '/_web/wechat-bridge/recap/ai/update',
      payload: {
        cacheKey,
        patch: {
          headline: '海边日出之约',
          easterEggs: [{ id: 'egg-1', title: '胶片彩蛋', body: '记得带柯达金200' }],
        },
      },
    })
    assert.equal(editRes.statusCode, 200)
    assert.equal(editRes.json().insight.easterEggs.length, 1)

    // Read back recap to confirm Easter egg is attached
    const recapRes2 = await env.server.inject({
      method: 'POST',
      url: '/_web/wechat-bridge/recap/build',
      payload: { sessionId: env.sessionId, timezone: 'Asia/Shanghai', includeAvatars: false },
    })
    assert.equal(recapRes2.json().recap.ai.headline, '海边日出之约')
    assert.equal(recapRes2.json().recap.ai.easterEggs[0].body, '记得带柯达金200')
  })

  it('publishes and revokes E2EE recap against a mock Worker with exact byte compatibility', async () => {
    const env = createIsolatedRouteEnv()
    const storedEnvelopes = new Map<string, EncryptedRecapEnvelope>()
    const expectedToken = 'test_worker_admin_token_xyz'

    const mockWorker = http.createServer(async (req, res) => {
      const auth = req.headers.authorization || ''
      if (auth !== `Bearer ${expectedToken}`) {
        res.writeHead(401, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ error: 'unauthorized' }))
        return
      }
      if (req.method === 'POST' && req.url === '/api/share') {
        const chunks: Buffer[] = []
        for await (const chunk of req) chunks.push(Buffer.from(chunk))
        const body = JSON.parse(Buffer.concat(chunks).toString('utf8')) as {
          envelope: EncryptedRecapEnvelope
          ttl_seconds: number
        }
        const id = 'AbCdEf123456'
        storedEnvelopes.set(id, body.envelope)
        res.writeHead(201, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ id, expires_at: 2000000000, ttl_seconds: body.ttl_seconds }))
        return
      }
      if (req.method === 'DELETE' && req.url?.startsWith('/api/share/')) {
        const id = req.url.slice('/api/share/'.length)
        storedEnvelopes.delete(id)
        res.writeHead(200, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ ok: true, deleted: id }))
        return
      }
      res.writeHead(404)
      res.end()
    })

    await new Promise<void>((resolve) => mockWorker.listen(0, '127.0.0.1', resolve))
    const addr = mockWorker.address()
    const port = typeof addr === 'object' && addr ? addr.port : 0

    cleanups.push(async () => {
      mockWorker.close()
      await env.server.close()
      await env.bridge.close()
      env.dbManager.closeAll()
      fs.rmSync(env.root, { recursive: true, force: true })
    })

    // Save mock token to store directly (uses temp fallback if keychain is skipped; test via publishShare override)
    // Bypass HTTPS guard only in unit test by monkey-patching store token & calling fetch directly via share service
    const origGetToken = env.bridge.store.getShareAdminToken.bind(env.bridge.store)
    env.bridge.store.getShareAdminToken = () => expectedToken
    try {
      // Confirm HTTPS enforcement rejects plain HTTP endpoints
      await assert.rejects(
        () =>
          env.bridge.recapShare.publishShare({
            recap: {
              schemaVersion: 2,
              generatedAt: 1,
              timezone: 'Asia/Shanghai',
              session: {
                sessionId: env.sessionId,
                name: '测试对话',
                chatType: 'private',
                platform: 'weixin',
                periodStartTs: 1,
                periodEndTs: 2,
                periodLabel: '2025',
              },
              participants: {
                self: { name: '我', platformId: 'u_self', avatarDataUri: null, messageCount: 1, share: 50 },
                partner: { name: '阿星', platformId: 'u_peer', avatarDataUri: null, messageCount: 1, share: 50 },
                members: [],
              },
              metrics: {
                totalMessages: 2,
                activeDays: 2,
                spanDays: 2,
                avgMessagesPerActiveDay: 1,
                textCount: 2,
                avgTextLength: 10,
                maxTextLength: 15,
                longestStreakDays: 2,
                longestStreakRange: '2025-06-01 ~ 2025-06-02',
                peakDay: null,
                peakHour: null,
                peakMonth: null,
                lateNightMessages: 2,
                longestSilenceDays: 0,
                avgResponseSecondsSelf: null,
                avgResponseSecondsPartner: null,
                initiateRatioSelf: null,
              },
              charts: {
                hourly: Array.from({ length: 24 }, (_, hour) => ({ hour, messageCount: 0 })),
                weekday: Array.from({ length: 7 }, (_, i) => ({ weekday: i + 1, messageCount: 0 })),
                heatmap: [],
                monthly: [],
                daily: [],
                messageTypes: [],
                topWords: [],
              },
              ai: null,
            },
            endpoint: `http://127.0.0.1:${port}`,
          }),
        /HTTPS/
      )

      // Test full round-trip against mock Worker over local HTTP via temporary fetch rewrite
      const origFetch = globalThis.fetch
      globalThis.fetch = ((input: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
        return origFetch(urlStr.replace('https://mock-worker.local', `http://127.0.0.1:${port}`), init)
      }) as typeof fetch

      try {
        const recap = await env.bridge.buildRecap({
          sessionId: env.sessionId,
          timezone: 'Asia/Shanghai',
          includeAvatars: false,
        })
        const record = await env.bridge.recapShare.publishShare({
          recap,
          title: '端到端测试画册',
          passcode: '6688',
          theme: 'film',
          ttlSeconds: 7 * 86_400,
          endpoint: 'https://mock-worker.local',
        })
        assert.equal(record.shareId, 'AbCdEf123456')
        assert.ok(record.shareUrl.startsWith('https://mock-worker.local/s/AbCdEf123456#k='))

        // Verify stored envelope decrypts with URL fragment key + passcode
        const urlKey = record.shareUrl.split('#k=')[1]
        const storedEnv = storedEnvelopes.get('AbCdEf123456')!
        assert.equal(storedEnv.v, 2)
        assert.equal(storedEnv.z, 1)
        assert.equal(storedEnv.locked, true)
        const decrypted = decryptRecapEnvelope(storedEnv, urlKey, '6688')
        assert.equal(decrypted.total_messages, 2)

        // Verify remote revoke deletes envelope & marks local record revoked
        const revokeRes = await env.bridge.recapShare.revokeShare('AbCdEf123456')
        assert.equal(revokeRes.ok, true)
        assert.equal(storedEnvelopes.has('AbCdEf123456'), false)
        const list = env.bridge.store.listShares()
        assert.equal(list[0].revoked, true)
      } finally {
        globalThis.fetch = origFetch
      }
    } finally {
      env.bridge.store.getShareAdminToken = origGetToken
    }
  })
})
