import { describe, it, afterEach } from 'node:test'
import assert from 'node:assert/strict'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import Database from 'better-sqlite3'
import { CHAT_DB_SCHEMA } from '@openchatlab/core'
import { NodePathProvider } from '../node-path-provider'
import { DatabaseManager } from '../database-manager'
import { WeChatBridgeStore } from './bridge-store'
import { WeChatSidecarManager } from './sidecar-manager'
import { ChatLabFtsService } from './fts-search'
import { WeChatBatchExportService } from './batch-export'
import { buildSameSourceRecap } from './recap-builder'
import { resolveAgyModelArgs } from './ai-deep-read'
import { buildPlayerWirePayload, decryptRecapEnvelope, encryptRecapPayload } from './recap-share'

function createTempFixture() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'chatlab-wxbridge-test-'))
  const pathProvider = new NodePathProvider(root)
  const dbDir = pathProvider.getDatabaseDir()
  fs.mkdirSync(dbDir, { recursive: true })
  fs.mkdirSync(pathProvider.getSystemDir(), { recursive: true })

  const sessionId = 'test_session_01'
  const dbFile = path.join(dbDir, `${sessionId}.db`)
  const db = new Database(dbFile)
  db.exec(CHAT_DB_SCHEMA)
  db.prepare(
    `INSERT INTO meta (name, platform, type, imported_at, owner_id) VALUES ('测试好友', 'weixin', 'private', 1700000000, 'demo_self')`
  ).run()
  db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (1, 'demo_self', '我')`).run()
  db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (2, 'demo_friend', '林小雨')`).run()

  // 2025-05-01T15:30:00Z => Beijing 2025-05-01 23:30
  const ts1 = Math.floor(Date.parse('2025-05-01T15:30:00Z') / 1000)
  const ts2 = Math.floor(Date.parse('2025-05-01T17:15:00Z') / 1000)
  const stmt = db.prepare(
    `INSERT INTO message (sender_id, ts, type, content, platform_message_id) VALUES (?, ?, ?, ?, ?)`
  )
  stmt.run(1, ts1, 0, '今晚去看星星吗？', '10001')
  stmt.run(2, ts2, 0, '好呀，带杯热拿铁出发！', '10002')
  db.close()

  const systemDir = path.join(root, 'system')
  fs.mkdirSync(systemDir, { recursive: true })
  const dbManager = new DatabaseManager(pathProvider, {
    runtime: { kind: 'cli', version: '0.38.0' },
  })
  return { root, systemDir, pathProvider, dbManager, sessionId, ts1, ts2 }
}

describe('WeChat Bridge Node Runtime Suite', () => {
  const tempRoots: string[] = []

  afterEach(() => {
    while (tempRoots.length > 0) {
      const dir = tempRoots.pop()!
      try {
        fs.rmSync(dir, { recursive: true, force: true })
      } catch {
        /* ignore */
      }
    }
  })

  it('never appends --effort when agy model already includes a thinking-level suffix', () => {
    assert.deepEqual(resolveAgyModelArgs('gemini-4-neon-high', 'high'), {
      model: 'gemini-4-neon-high',
      effort: null,
    })
    assert.deepEqual(resolveAgyModelArgs('gemini-4-hydrogen-medium', 'medium'), {
      model: 'gemini-4-hydrogen-medium',
      effort: null,
    })
    assert.deepEqual(resolveAgyModelArgs('gemini-4-neon', 'high'), {
      model: 'gemini-4-neon',
      effort: 'high',
    })
  })

  it('round-trips AES-256-GCM + zlib E2EE envelopes with and without passcode', () => {
    const sample = { peer_name: '林小雨', total_messages: 42, easter_eggs: [{ title: '秘密彩蛋', body: 'hi' }] }

    const { envelope, urlKey } = encryptRecapPayload(sample, { theme: 'nebula' })
    assert.equal(envelope.v, 2)
    assert.equal(envelope.z, 1)
    assert.equal(envelope.locked, false)
    assert.deepEqual(decryptRecapEnvelope(envelope, urlKey), sample)

    const locked = encryptRecapPayload(sample, { passcode: '20250501', theme: 'film' })
    assert.equal(locked.envelope.locked, true)
    assert.equal(locked.envelope.theme, 'film')
    assert.deepEqual(decryptRecapEnvelope(locked.envelope, locked.urlKey, '20250501'), sample)
    assert.throws(() => decryptRecapEnvelope(locked.envelope, locked.urlKey, 'wrong'))
  })

  it('builds same-source recap aligned with Asia/Shanghai and maps Worker wire payload', async () => {
    const fx = createTempFixture()
    tempRoots.push(fx.root)
    const store = new WeChatBridgeStore(fx.systemDir)
    const sidecar = new WeChatSidecarManager(store)

    const recap = await buildSameSourceRecap(fx.dbManager, store, sidecar, {
      sessionId: fx.sessionId,
      timezone: 'Asia/Shanghai',
      includeAvatars: false,
    })

    assert.equal(recap.metrics.totalMessages, 2)
    assert.equal(recap.metrics.activeDays, 2)
    assert.equal(recap.charts.hourly[23].messageCount, 1)
    assert.equal(recap.charts.hourly[1].messageCount, 1)
    assert.equal(recap.participants.self.name, '我')
    assert.equal(recap.participants.partner.name, '林小雨')

    const wire = buildPlayerWirePayload(recap)
    assert.equal(wire.total_messages, 2)
    assert.equal((wire.hourly_counts as number[])[23], 1)
    assert.equal((wire.hourly_counts as number[])[1], 1)
    await sidecar.stop()
    fx.dbManager.closeAll()
  })

  it('builds FTS5 index and supports Chinese substring + sender search', () => {
    const fx = createTempFixture()
    tempRoots.push(fx.root)
    const fts = new ChatLabFtsService(fx.systemDir, fx.dbManager)

    const status = fts.rebuildIndex([fx.sessionId])
    assert.equal(status.ready, true)
    assert.equal(status.indexedMessages, 2)

    const hit1 = fts.search({ query: '热拿铁' })
    assert.equal(hit1.hits.length, 1)
    assert.equal(hit1.hits[0].senderName, '林小雨')

    const hit2 = fts.search({ query: '星星', senderKeyword: '我' })
    assert.equal(hit2.hits.length, 1)
    assert.equal(hit2.hits[0].platformMessageId, '10001')

    fts.close()
    fx.dbManager.closeAll()
  })

  it('exports multi-format batch files (html, md, json, csv, txt, jsonl)', async () => {
    const fx = createTempFixture()
    tempRoots.push(fx.root)
    const store = new WeChatBridgeStore(fx.systemDir)
    const exporter = new WeChatBatchExportService(fx.dbManager, store)
    const outDir = path.join(fx.root, 'exports')

    const formats = ['html', 'md', 'json', 'csv', 'txt', 'jsonl'] as const
    for (const fmt of formats) {
      const job = exporter.startBatchExport({
        sessionIds: [fx.sessionId],
        format: fmt,
        allTime: true,
        outDir,
        timezone: 'Asia/Shanghai',
      })
      for (let i = 0; i < 50; i++) {
        const cur = exporter.getJob(job.jobId)
        if (cur && cur.status !== 'running') break
        await new Promise((r) => setTimeout(r, 20))
      }
      const done = exporter.getJob(job.jobId)!
      assert.equal(done.status, 'completed', `format ${fmt} failed: ${done.error}`)
      assert.equal(done.files.length, 1)
      assert.equal(done.files[0].messageCount, 2)
      assert.equal(fs.existsSync(done.files[0].filePath), true)
      const content = fs.readFileSync(done.files[0].filePath, 'utf8')
      assert.ok(content.includes('热拿铁'), `format ${fmt} missing message body`)
      if (fmt === 'csv') {
        assert.equal(content.charCodeAt(0), 0xfeff, 'CSV should contain UTF-8 BOM')
      }
    }

    fx.dbManager.closeAll()
  })
})
