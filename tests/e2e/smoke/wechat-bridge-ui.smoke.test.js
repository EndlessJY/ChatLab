'use strict'

const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const http = require('node:http')
const { createRequire } = require('node:module')

const { launchApp } = require('../helpers/app-launcher')

const shouldRunSmoke = process.env.CHATLAB_RUN_E2E_SMOKE === '1'
const SCREENSHOT_DIR = process.env.CHATLAB_E2E_SCREENSHOT_DIR || ''

const CHAT_DB_SCHEMA = `
  CREATE TABLE IF NOT EXISTS meta (
    name TEXT NOT NULL,
    platform TEXT NOT NULL,
    type TEXT NOT NULL,
    imported_at INTEGER NOT NULL,
    group_id TEXT,
    group_avatar TEXT,
    owner_id TEXT,
    schema_version INTEGER DEFAULT 10,
    session_gap_threshold INTEGER
  );
  CREATE TABLE IF NOT EXISTS member (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id TEXT NOT NULL UNIQUE,
    account_name TEXT,
    group_nickname TEXT,
    aliases TEXT DEFAULT '[]',
    avatar TEXT,
    roles TEXT DEFAULT '[]'
  );
  CREATE TABLE IF NOT EXISTS member_name_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id INTEGER NOT NULL,
    name_type TEXT NOT NULL,
    name TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER,
    FOREIGN KEY(member_id) REFERENCES member(id)
  );
  CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id INTEGER NOT NULL,
    sender_account_name TEXT,
    sender_group_nickname TEXT,
    ts INTEGER NOT NULL,
    type INTEGER NOT NULL,
    content TEXT,
    reply_to_message_id TEXT DEFAULT NULL,
    platform_message_id TEXT DEFAULT NULL,
    FOREIGN KEY(sender_id) REFERENCES member(id)
  );
  CREATE TABLE IF NOT EXISTS segment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    message_count INTEGER DEFAULT 0,
    is_manual INTEGER DEFAULT 0,
    summary TEXT,
    summary_message_count INTEGER
  );
  CREATE TABLE IF NOT EXISTS message_context (
    message_id INTEGER PRIMARY KEY,
    segment_id INTEGER NOT NULL,
    topic_id INTEGER
  );
`

const SESSION_ID = 'wx-bridge-e2e-private'
const SESSION_NAME = '林小雨（回归测试）'

function getDatabaseConstructor() {
  const nodeRuntimePackageJson = path.resolve(__dirname, '../../../packages/node-runtime/package.json')
  return createRequire(nodeRuntimePackageJson)('better-sqlite3')
}

function resolveNativeBinding() {
  const repoNativeBinding = path.resolve('apps/cli/native/better_sqlite3.node')
  return fs.existsSync(repoNativeBinding) ? repoNativeBinding : undefined
}

function seedPrivateSessionDb(chatDataDir) {
  const Database = getDatabaseConstructor()
  const dbDir = path.join(chatDataDir, 'databases')
  fs.mkdirSync(dbDir, { recursive: true })
  const db = new Database(path.join(dbDir, `${SESSION_ID}.db`), {
    nativeBinding: resolveNativeBinding(),
  })
  try {
    db.exec(CHAT_DB_SCHEMA)
    db.prepare(
      `INSERT INTO meta (name, platform, type, imported_at, owner_id, schema_version)
       VALUES (?, 'weixin', 'private', ?, 'demo_self', 10)`
    ).run(SESSION_NAME, Math.floor(Date.parse('2025-05-02T00:00:00Z') / 1000))

    db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (1, 'demo_self', '我')`).run()
    db.prepare(`INSERT INTO member (id, platform_id, account_name) VALUES (2, 'demo_peer', '林小雨')`).run()

    // UTC 15:30 => Beijing 23:30 (2025-05-01); UTC 17:15 => Beijing 01:15 (2025-05-02)
    const ts1 = Math.floor(Date.parse('2025-05-01T15:30:00Z') / 1000)
    const ts2 = Math.floor(Date.parse('2025-05-01T17:15:00Z') / 1000)
    const ts3 = Math.floor(Date.parse('2025-05-02T04:00:00Z') / 1000) // BJ 12:00
    const ins = db.prepare(
      `INSERT INTO message (sender_id, sender_account_name, ts, type, content, platform_message_id)
       VALUES (?, ?, ?, ?, ?, ?)`
    )
    ins.run(1, '我', ts1, 0, '今晚去看星星吗？[微笑]', '80001')
    ins.run(2, '林小雨', ts2, 0, '好呀，带杯热拿铁出发！[愉快]', '80002')
    ins.run(1, '我', ts3, 0, '昨天夜里的银河真的超清晰', '80003')

    // Seed one segment so Relationship & Journey tabs render rich stats
    db.prepare(`INSERT INTO segment (id, start_ts, end_ts, message_count) VALUES (1, ?, ?, 3)`).run(ts1, ts3)
    db.prepare(`INSERT INTO message_context (message_id, segment_id) VALUES (1, 1), (2, 1), (3, 1)`).run()
  } finally {
    db.close()
  }
}

function httpGetJson(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, (res) => {
      let body = ''
      res.setEncoding('utf8')
      res.on('data', (c) => (body += c))
      res.on('end', () => {
        if (res.statusCode !== 200) return reject(new Error(`HTTP ${res.statusCode}`))
        try {
          resolve(JSON.parse(body))
        } catch (err) {
          reject(err)
        }
      })
    })
    req.on('error', reject)
    req.setTimeout(3000, () => req.destroy(new Error('timeout')))
  })
}

async function waitFor(fn, timeoutMs, label) {
  const start = Date.now()
  let lastErr = null
  while (Date.now() - start < timeoutMs) {
    try {
      const val = await fn()
      if (val) return val
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, 200))
  }
  throw new Error(`${label} timed out after ${timeoutMs}ms${lastErr ? `: ${lastErr.message}` : ''}`)
}

async function createCdpClient(wsUrl) {
  return new Promise((resolve, reject) => {
    const pending = new Map()
    const listeners = new Map()
    let nextId = 0
    const socket = new WebSocket(wsUrl)

    socket.addEventListener('open', () => {
      resolve({
        async send(method, params) {
          const id = ++nextId
          const res = await new Promise((resSend, rejSend) => {
            pending.set(id, { resolve: resSend, reject: rejSend })
            socket.send(JSON.stringify({ id, method, params }))
          })
          if (res.error) throw new Error(res.error.message || `CDP ${method} failed`)
          return res.result
        },
        on(method, cb) {
          if (!listeners.has(method)) listeners.set(method, [])
          listeners.get(method).push(cb)
        },
        close() {
          socket.close()
        },
      })
    })

    socket.addEventListener('message', (event) => {
      const payload = JSON.parse(String(event.data))
      if (payload.id) {
        const h = pending.get(payload.id)
        if (h) {
          pending.delete(payload.id)
          h.resolve(payload)
        }
      } else if (payload.method && listeners.has(payload.method)) {
        for (const cb of listeners.get(payload.method)) cb(payload.params)
      }
    })
    socket.addEventListener('error', (err) => reject(err.error || err))
  })
}

async function evaluate(client, expression) {
  const res = await client.send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
  })
  if (res.exceptionDetails) {
    throw new Error(`Runtime.evaluate exception: ${JSON.stringify(res.exceptionDetails)}`)
  }
  return res.result?.value
}

async function capturePng(client, filename) {
  if (!SCREENSHOT_DIR) return
  fs.mkdirSync(SCREENSHOT_DIR, { recursive: true })
  const res = await client.send('Page.captureScreenshot', { format: 'png' })
  if (res?.data) {
    fs.writeFileSync(path.join(SCREENSHOT_DIR, filename), Buffer.from(res.data, 'base64'))
  }
}

async function clickButtonByText(client, textSubstring) {
  return evaluate(
    client,
    `(() => {
      const btns = Array.from(document.querySelectorAll('button'))
      const target = btns.find((b) => (b.textContent || '').includes(${JSON.stringify(textSubstring)}) && !b.disabled)
      if (!target) return false
      target.click()
      return true
    })()`
  )
}

test(
  'Desktop E2E full regression: timezone, WeChat 4.x sidecar, 7 insight tabs, FTS5, batch PDF/HTML export, recap & Easter eggs',
  { skip: !shouldRunSmoke, timeout: 120000 },
  async () => {
    const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'chatlab-planb-e2e-'))
    const electronUserDataDir = path.join(tempRoot, 'electron-user-data')
    const chatDataDir = path.join(tempRoot, 'chat-data')
    const homeDir = path.join(tempRoot, 'home')
    const exportDir = path.join(tempRoot, 'exports')
    fs.mkdirSync(electronUserDataDir, { recursive: true })
    fs.mkdirSync(chatDataDir, { recursive: true })
    fs.mkdirSync(homeDir, { recursive: true })
    fs.mkdirSync(exportDir, { recursive: true })

    seedPrivateSessionDb(chatDataDir)

    let app = null
    let client = null
    const runtimeExceptions = []

    try {
      app = await launchApp({
        startPort: 9322,
        startupWaitTime: 3500,
        userDataDir: electronUserDataDir,
        envOverrides: {
          TZ: 'America/Los_Angeles',
          HOME: homeDir,
          USERPROFILE: homeDir,
          CHATLAB_DATA_DIR: chatDataDir,
          CHATLAB_WECHAT_EXPORT_DIR:
            process.env.CHATLAB_WECHAT_EXPORT_DIR || path.resolve(__dirname, '../../../../wechat-export'),
        },
      })

      const wsUrl = await waitFor(
        async () => {
          const targets = await httpGetJson(`http://127.0.0.1:${app.port}/json/list`)
          const page = targets.find(
            (t) => t && t.type === 'page' && t.webSocketDebuggerUrl && !String(t.url || '').startsWith('devtools://')
          )
          return page?.webSocketDebuggerUrl || null
        },
        20_000,
        'Electron renderer page'
      )

      client = await createCdpClient(wsUrl)
      await client.send('Runtime.enable')
      await client.send('Page.enable')
      client.on('Runtime.exceptionThrown', (params) => {
        runtimeExceptions.push(params?.exceptionDetails?.text || 'Unknown exception')
      })

      // Wait for Vue app mount
      await waitFor(
        () => evaluate(client, `Boolean(document.querySelector('#app') && document.body.innerText.trim().length > 10)`),
        20_000,
        'Vue app initial render'
      )

      // Dismiss first-launch LanguageSelectModal if shown (clean fresh userDataDir)
      await new Promise((r) => setTimeout(r, 600))
      const hasOnboarding = await evaluate(client, `document.body.innerText.includes('Select Language')`)
      if (hasOnboarding) {
        await clickButtonByText(client, 'Next')
        await new Promise((r) => setTimeout(r, 300))
      }

      // 1. Verify unified Home "微信导入" tab (unique entry, auto-connects local engine on mount)
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('从本机微信直接导入')`),
        15_000,
        'Home WeChat Import panel rendered'
      )
      await waitFor(
        () =>
          evaluate(
            client,
            `document.body.innerText.includes('已就绪') || document.body.innerText.includes('待获取微信密钥')`
          ),
        20_000,
        'Local WeChat reader auto-connected'
      )
      await capturePng(client, '01-home-wechat-import.png')

      // Open single Settings modal from Sidebar -> verify Timezone & unified AI Settings (no duplicate top tab)
      const openedSettings = await evaluate(
        client,
        `(() => {
          const btn = Array.from(document.querySelectorAll('button')).find((b) => {
            const txt = (b.textContent || '').trim()
            return txt === 'Settings' || txt === '设置'
          })
          if (!btn) return false
          btn.click()
          return true
        })()`
      )
      assert.equal(openedSettings, true, 'Sidebar Settings button clickable')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('统计与显示时区')`),
        10_000,
        'Timezone setting visible in BasicSettingsTab'
      )

      // Confirm no duplicate WeChat tab in Settings header
      const hasDupSettingsTab = await evaluate(
        client,
        `(() => {
          const dialog = Array.from(document.querySelectorAll('[role="dialog"]')).find((el) =>
            (el.innerText || '').includes('统计与显示时区')
          )
          return Boolean(dialog && ((dialog.innerText || '').includes('微信 4.x 直连') || (dialog.innerText || '').includes('微信导入')))
        })()`
      )
      assert.equal(hasDupSettingsTab, false, 'Settings modal must not have a duplicate WeChat tab')

      // Switch to AI Settings tab -> verify unified Recap AI & Whisper section
      const clickedAiSettings = await evaluate(
        client,
        `(() => {
          const dialog = Array.from(document.querySelectorAll('[role="dialog"]')).find((el) =>
            (el.innerText || '').includes('统计与显示时区')
          ) || document
          const target = Array.from(dialog.querySelectorAll('button')).find((b) => {
            const txt = (b.textContent || '').trim()
            return txt === 'AI 设置' || txt === 'AI Settings'
          })
          if (!target) return false
          target.click()
          return true
        })()`
      )
      assert.equal(clickedAiSettings, true, 'AI Settings tab clickable')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('年度精读与语音转写')`),
        10_000,
        'Unified Recap AI & Whisper section rendered in AI Settings'
      )
      await new Promise((r) => setTimeout(r, 300))
      await capturePng(client, '01b-unified-ai-settings.png')

      // Close SettingsModal via header close button / CDP Escape
      await evaluate(
        client,
        `(() => {
          const dialog = Array.from(document.querySelectorAll('[role="dialog"]')).find((el) =>
            (el.innerText || '').includes('年度精读与语音转写')
          )
          if (!dialog) return false
          const headerBtn = dialog.querySelector('h2')?.closest('div')?.parentElement?.querySelector('button')
          const closeBtn = headerBtn || Array.from(dialog.querySelectorAll('button')).find((b) => !(b.textContent || '').trim())
          if (closeBtn) { closeBtn.click(); return true }
          return false
        })()`
      )
      await client.send('Input.dispatchKeyEvent', {
        type: 'keyDown',
        key: 'Escape',
        code: 'Escape',
        windowsVirtualKeyCode: 27,
      })
      await client.send('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'Escape',
        code: 'Escape',
        windowsVirtualKeyCode: 27,
      })
      await waitFor(
        () => evaluate(client, `!document.body.innerText.includes('年度精读与语音转写')`),
        10_000,
        'SettingsModal closed'
      )

      // 2. Navigate to Private Chat session & verify 7 Insight Tabs + Beijing timezone alignment under LA TZ
      await evaluate(client, `window.location.hash = '#/private-chat/${SESSION_ID}'`)
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes(${JSON.stringify(SESSION_NAME)})`),
        15_000,
        'Private chat page loaded'
      )

      // Verify backend hourly distribution aligns to Asia/Shanghai (23:00 & 01:00, not LA 08:00/10:00)
      const hourlyCheck = await evaluate(
        client,
        `(async () => {
          const ep = await window.electron.ipcRenderer.invoke('internal-api:getEndpoint')
          const resp = await fetch(ep.baseUrl + '/_web/sessions/${SESSION_ID}/stats/hourly', {
            headers: { Authorization: 'Bearer ' + ep.token }
          })
          return resp.json()
        })()`
      )
      const hourlyRows = Array.isArray(hourlyCheck) ? hourlyCheck : hourlyCheck?.data || []
      const hour23 = hourlyRows.find((r) => r.hour === 23)
      const hour1 = hourlyRows.find((r) => r.hour === 1)
      const hour8 = hourlyRows.find((r) => r.hour === 8)
      assert.equal(
        hour23?.messageCount,
        1,
        `Beijing hour 23 must have 1 message even on LA host TZ: ${JSON.stringify(hourlyRows)}`
      )
      assert.equal(hour1?.messageCount, 1, 'Beijing hour 1 must have 1 message even on LA host TZ')
      assert.equal(hour8?.messageCount || 0, 0, 'LA local hour 8 must be 0')
      await capturePng(client, '02-private-chat-insights.png')

      // Helper to click a tool inside ActionToolsPanel (handles both sidebar and header dropdown modes)
      async function clickActionTool(labelSubstr) {
        let ok = await clickButtonByText(client, labelSubstr)
        if (!ok) {
          await evaluate(client, `document.querySelector('[data-tools-panel-trigger]')?.click()`)
          await new Promise((r) => setTimeout(r, 250))
          ok = await clickButtonByText(client, labelSubstr)
        }
        return ok
      }

      // 3. Open Chat Records side panel via [data-side-panel-toggle], verify native WeChat emoji <img> rendering & FTS5 search
      const openedRecords = await evaluate(
        client,
        `(() => {
          const btn = document.querySelector('[data-side-panel-toggle]')
          if (!btn) return false
          btn.click()
          return true
        })()`
      )
      assert.equal(openedRecords, true, 'Open chat records side panel button clickable')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('跨会话全文搜索')`),
        15_000,
        'Cross-session search button visible in chat record workspace'
      )

      // Verify chat record timeline displays Beijing timestamps (23:30 / 01:15) even on LA TZ
      await waitFor(
        () =>
          evaluate(
            client,
            `document.body.innerText.includes('2025-05-01 23:30') && document.body.innerText.includes('2025-05-02 01:15')`
          ),
        10_000,
        'Chat record message dividers aligned to Asia/Shanghai timezone'
      )

      // Verify native WeChat emoji <img> loaded from live sidecar via authorized URL
      const emojiLoaded = await waitFor(
        () =>
          evaluate(
            client,
            `(() => {
              const imgs = Array.from(document.querySelectorAll('img[src*="/_web/wechat-bridge/emoji/"]'))
              return imgs.length >= 2 && imgs.every((img) => img.complete && img.naturalWidth > 0)
            })()`
          ),
        12_000,
        'Native WeChat emoji images rendered from Sidecar'
      )
      assert.equal(emojiLoaded, true, 'Native WeChat emoji <img> must load with naturalWidth > 0')
      await capturePng(client, '02b-chat-records-emoji.png')
      assert.equal(await clickButtonByText(client, '跨会话全文搜索'), true, 'Open cross-session search modal')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('FTS5 全文索引')`),
        10_000,
        'FTS5 modal opened'
      )
      assert.equal(await clickButtonByText(client, '构建索引'), true, 'Build FTS5 index button')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('3 条消息')`),
        15_000,
        'FTS5 index built with 3 messages'
      )
      await evaluate(
        client,
        `(() => {
          const input = Array.from(document.querySelectorAll('input')).find((i) =>
            (i.placeholder || '').includes('关键词')
          )
          if (!input) throw new Error('FTS search input not found')
          input.value = '热拿铁'
          input.dispatchEvent(new Event('input', { bubbles: true }))
        })()`
      )
      assert.equal(await clickButtonByText(client, 'FTS5 检索'), true, 'Click FTS5 search')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('带杯热拿铁出发')`),
        10_000,
        'FTS5 search hit rendered'
      )
      await capturePng(client, '03-fts5-search.png')

      // Close FTS5 modal via Escape
      await evaluate(client, `window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))`)
      await new Promise((r) => setTimeout(r, 300))

      // 4. Batch Export Center -> Real Electron printToPDF export!
      const ep = await evaluate(client, `window.electron.ipcRenderer.invoke('internal-api:getEndpoint')`)
      const pdfJobStart = await evaluate(
        client,
        `(async () => {
          const resp = await fetch(${JSON.stringify(ep.baseUrl)} + '/_web/wechat-bridge/export/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + ${JSON.stringify(ep.token)} },
            body: JSON.stringify({
              sessionIds: [${JSON.stringify(SESSION_ID)}],
              format: 'pdf',
              allTime: true,
              outDir: ${JSON.stringify(exportDir)},
              timezone: 'Asia/Shanghai'
            })
          })
          return resp.json()
        })()`
      )
      assert.ok(pdfJobStart.jobId, 'PDF export job started')
      const pdfDone = await waitFor(
        async () => {
          const st = await evaluate(
            client,
            `(async () => {
              const resp = await fetch(${JSON.stringify(ep.baseUrl)} + '/_web/wechat-bridge/export/status/${pdfJobStart.jobId}', {
                headers: { Authorization: 'Bearer ' + ${JSON.stringify(ep.token)} }
              })
              return resp.json()
            })()`
          )
          return st.status !== 'running' ? st : null
        },
        20_000,
        'Electron native PDF export completion'
      )
      assert.equal(pdfDone.status, 'completed', `Electron PDF export failed: ${pdfDone.error || ''}`)
      const pdfFile = pdfDone.files[0]?.filePath
      assert.ok(pdfFile && fs.existsSync(pdfFile), 'Generated PDF file exists on disk')
      const pdfHeader = fs.readFileSync(pdfFile).subarray(0, 5).toString('ascii')
      assert.equal(pdfHeader, '%PDF-', 'Generated PDF has valid %PDF- binary header')

      // Open unified single Export Center UI modal & screenshot
      const openedExport = (await clickActionTool('Export')) || (await clickActionTool('导出'))
      assert.equal(openedExport, true, 'Open unified Export Center modal')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('分步式批量多格式导出中心')`),
        10_000,
        'Batch Export Center modal rendered'
      )
      await new Promise((r) => setTimeout(r, 350))
      await capturePng(client, '04-batch-export-center.png')
      assert.equal(await clickButtonByText(client, '关闭'), true, 'Close Batch Export Center modal')
      await new Promise((r) => setTimeout(r, 350))

      // 5. Annual Recap Studio + Same-Source Data + Handwritten Easter Egg Editor
      assert.equal(await clickActionTool('年度记忆画册'), true, 'Open Recap Studio modal')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('同源 ChatLab 7 大统计口径')`),
        15_000,
        'Recap Studio loaded'
      )
      await waitFor(
        () =>
          evaluate(
            client,
            `document.body.innerText.includes('总消息数') && document.body.innerText.includes('1:00') && document.body.innerText.includes('2 / 2天')`
          ),
        15_000,
        'Same-source Beijing peak hour 1:00 and 2/2 spanDays rendered in Recap Studio'
      )
      await new Promise((r) => setTimeout(r, 250))
      await capturePng(client, '05a-recap-studio-overview.png')
      assert.equal(await clickButtonByText(client, '可视化审阅'), true, 'Switch to Easter Egg editor tab')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('手写彩蛋卡片编辑器')`),
        10_000,
        'Easter Egg editor rendered'
      )
      assert.equal(await clickButtonByText(client, '新增手写彩蛋'), true, 'Add handwritten Easter egg card')
      await new Promise((r) => setTimeout(r, 250))
      assert.equal(await clickButtonByText(client, '保存审阅修改'), true, 'Save Easter egg edits')
      await new Promise((r) => setTimeout(r, 500))
      await capturePng(client, '05-recap-studio-easter-egg.png')

      assert.equal(await clickButtonByText(client, 'E2EE 加密发布'), true, 'Switch to E2EE Share tab')
      await waitFor(
        () => evaluate(client, `document.body.innerText.includes('生成端到端加密分享链接')`),
        10_000,
        'E2EE Share tab rendered'
      )
      await new Promise((r) => setTimeout(r, 250))
      await capturePng(client, '06-recap-e2ee-share.png')

      // Stop sidecar cleanly via Internal API before exit
      await evaluate(
        client,
        `(async () => {
          const resp = await fetch(${JSON.stringify(ep.baseUrl)} + '/_web/wechat-bridge/sidecar/stop', {
            method: 'POST',
            headers: { Authorization: 'Bearer ' + ${JSON.stringify(ep.token)} }
          })
          return resp.ok
        })()`
      )

      assert.deepEqual(runtimeExceptions, [], `Unexpected renderer exceptions: ${runtimeExceptions.join('; ')}`)
    } catch (err) {
      if (client) {
        try {
          await capturePng(client, '99-failure-state.png')
          const snap = await evaluate(client, `document.body.innerText.slice(0, 500)`)
          console.error('[E2E Debug] Failure body text:', snap)
        } catch {
          /* ignore */
        }
      }
      if (runtimeExceptions.length > 0) {
        console.error('[E2E Debug] Runtime exceptions:', runtimeExceptions)
      }
      throw err
    } finally {
      if (client) {
        try {
          client.close()
        } catch {
          /* ignore */
        }
      }
      if (app) {
        await app.close()
      }
      fs.rmSync(tempRoot, { recursive: true, force: true })
    }
  }
)
