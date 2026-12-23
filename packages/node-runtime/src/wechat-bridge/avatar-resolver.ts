/**
 * Thread-safe, zero-race WeChat avatar resolver for ChatLab+.
 *
 * Resolution order:
 * 1. Disk cache inside `<systemDir>/cache/wechat-avatars/` (0ms hit)
 * 2. Direct read-only SQLite lookup in decrypted `*_head_image.db` (avoids Python sidecar's
 *    concurrent `_avatars_loaded` race condition; covers local friends & `@chatroom` groups)
 * 3. Direct read-only SQLite lookup in decrypted `*_contact.db` (`small_head_url` / `big_head_url`)
 *    followed by server-side fetch & disk caching (covers 99%+ of friends, groupmates & remaining groups)
 * 4. Serialized Sidecar `/api/avatar/<wxid>` fallback if decrypted DBs are not locally mounted
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import * as os from 'node:os'
import { createHash } from 'node:crypto'
import Database from 'better-sqlite3'
import type { WeChatSidecarManager } from './sidecar-manager'

export interface ResolvedAvatar {
  body: Buffer
  contentType: string
}

function detectImageContentType(buf: Buffer): string {
  if (buf.length >= 4 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) {
    return 'image/png'
  }
  if (buf.length >= 3 && buf[0] === 0x47 && buf[1] === 0x49 && buf[2] === 0x46) {
    return 'image/gif'
  }
  if (
    buf.length >= 12 &&
    buf[0] === 0x52 &&
    buf[1] === 0x49 &&
    buf[2] === 0x46 &&
    buf[3] === 0x46 &&
    buf[8] === 0x57 &&
    buf[9] === 0x45 &&
    buf[10] === 0x42 &&
    buf[11] === 0x50
  ) {
    return 'image/webp'
  }
  return 'image/jpeg'
}

function findNewestDecryptedDb(roots: string[], suffix: string): string | null {
  let bestPath: string | null = null
  let bestMtime = -1

  const scan = (dir: string, depth: number) => {
    if (depth > 3 || !fs.existsSync(dir)) return
    let entries: fs.Dirent[]
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true })
    } catch {
      return
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name)
      if (entry.isDirectory()) {
        scan(full, depth + 1)
      } else if (entry.isFile() && entry.name.endsWith(suffix)) {
        try {
          const stat = fs.statSync(full)
          if (stat.size > 0 && stat.mtimeMs > bestMtime) {
            bestMtime = stat.mtimeMs
            bestPath = full
          }
        } catch {
          /* ignore */
        }
      }
    }
  }

  for (const root of roots) {
    scan(root, 0)
  }
  return bestPath
}

export class WeChatAvatarResolver {
  private readonly avatarCacheDir: string
  private readonly engineCacheDirs: string[]
  private readonly sidecar: WeChatSidecarManager
  private readonly nativeBinding?: string

  private headImageMap: Map<string, Buffer> | null = null
  private headImageLoadedMtime = -1
  private headImagePath: string | null = null

  private contactUrlMap: Map<string, string> | null = null
  private contactLoadedMtime = -1
  private contactPath: string | null = null

  private warmupPromise: Promise<void> | null = null
  private warmedUpAt = 0
  private readonly inflight = new Map<string, Promise<ResolvedAvatar | null>>()
  private readonly negativeCache = new Map<string, number>()

  constructor(options: { systemDir: string; sidecar: WeChatSidecarManager; nativeBinding?: string }) {
    this.avatarCacheDir = path.join(options.systemDir, 'cache', 'wechat-avatars')
    this.engineCacheDirs = [
      path.join(options.systemDir, 'cache', 'wechat-engine', 'cache'),
      path.join(os.homedir(), '.config', 'wechat-export', 'cache'),
    ]
    this.sidecar = options.sidecar
    this.nativeBinding = options.nativeBinding
  }

  private openReadonlyDb(dbPath: string): Database.Database {
    const opts: Database.Options = { readonly: true, fileMustExist: true }
    if (this.nativeBinding) opts.nativeBinding = this.nativeBinding
    return new Database(dbPath, opts)
  }

  private readDiskCache(hash: string): ResolvedAvatar | null {
    try {
      const binPath = path.join(this.avatarCacheDir, `${hash}.bin`)
      if (!fs.existsSync(binPath)) return null
      const body = fs.readFileSync(binPath)
      if (!body.length) return null
      const ctypePath = path.join(this.avatarCacheDir, `${hash}.ctype`)
      const contentType = fs.existsSync(ctypePath)
        ? fs.readFileSync(ctypePath, 'utf8').trim()
        : detectImageContentType(body)
      return { body, contentType: contentType || 'image/jpeg' }
    } catch {
      return null
    }
  }

  private writeDiskCache(hash: string, body: Buffer, contentType: string): void {
    try {
      fs.mkdirSync(this.avatarCacheDir, { recursive: true, mode: 0o700 })
      fs.writeFileSync(path.join(this.avatarCacheDir, `${hash}.bin`), body)
      fs.writeFileSync(path.join(this.avatarCacheDir, `${hash}.ctype`), contentType, 'utf8')
    } catch {
      /* best effort disk cache */
    }
  }

  private async ensureDecryptedDbsReady(): Promise<void> {
    const hasHead = Boolean(findNewestDecryptedDb(this.engineCacheDirs, '_head_image.db'))
    const hasContact = Boolean(findNewestDecryptedDb(this.engineCacheDirs, '_contact.db'))
    if (hasHead && hasContact) return

    if (Date.now() - this.warmedUpAt < 15_000) return
    if (this.warmupPromise) {
      await this.warmupPromise
      return
    }

    this.warmupPromise = (async () => {
      try {
        // Trigger serialized decryption of contact.db and head_image.db in the sidecar once
        await this.sidecar.requestRaw('GET', '/api/avatar/__warmup__', { timeoutMs: 25_000 }).catch(() => {})
        await this.sidecar
          .requestJson('GET', '/api/sessions', { query: { counts: 0 }, timeoutMs: 25_000 })
          .catch(() => {})
      } finally {
        this.warmedUpAt = Date.now()
        this.warmupPromise = null
      }
    })()

    await this.warmupPromise
  }

  private getHeadImageMap(): Map<string, Buffer> {
    const dbPath = findNewestDecryptedDb(this.engineCacheDirs, '_head_image.db')
    if (!dbPath) return this.headImageMap ?? new Map()

    let mtime = 0
    try {
      mtime = fs.statSync(dbPath).mtimeMs
    } catch {
      return this.headImageMap ?? new Map()
    }

    if (this.headImageMap && this.headImagePath === dbPath && this.headImageLoadedMtime === mtime) {
      return this.headImageMap
    }

    const map = new Map<string, Buffer>()
    let db: Database.Database | null = null
    try {
      db = this.openReadonlyDb(dbPath)
      const rows = db
        .prepare('SELECT username, image_buffer FROM head_image WHERE image_buffer IS NOT NULL')
        .all() as Array<{ username?: string; image_buffer?: Buffer | Uint8Array }>
      for (const row of rows) {
        const uname = typeof row.username === 'string' ? row.username.trim() : ''
        if (uname && row.image_buffer && row.image_buffer.length > 0) {
          map.set(uname, Buffer.isBuffer(row.image_buffer) ? row.image_buffer : Buffer.from(row.image_buffer))
        }
      }
      this.headImageMap = map
      this.headImagePath = dbPath
      this.headImageLoadedMtime = mtime
      return map
    } catch {
      return this.headImageMap ?? new Map()
    } finally {
      try {
        db?.close()
      } catch {
        /* ignore */
      }
    }
  }

  private getContactUrlMap(): Map<string, string> {
    const dbPath = findNewestDecryptedDb(this.engineCacheDirs, '_contact.db')
    if (!dbPath) return this.contactUrlMap ?? new Map()

    let mtime = 0
    try {
      mtime = fs.statSync(dbPath).mtimeMs
    } catch {
      return this.contactUrlMap ?? new Map()
    }

    if (this.contactUrlMap && this.contactPath === dbPath && this.contactLoadedMtime === mtime) {
      return this.contactUrlMap
    }

    const map = new Map<string, string>()
    let db: Database.Database | null = null
    try {
      db = this.openReadonlyDb(dbPath)
      const cols = (db.prepare('PRAGMA table_info(contact)').all() as Array<{ name: string }>).map((c) => c.name)
      const hasSmall = cols.includes('small_head_url')
      const hasBig = cols.includes('big_head_url')
      if (!hasSmall && !hasBig) return map
      const expr =
        hasSmall && hasBig
          ? "COALESCE(NULLIF(small_head_url, ''), NULLIF(big_head_url, ''))"
          : hasSmall
            ? "NULLIF(small_head_url, '')"
            : "NULLIF(big_head_url, '')"

      const rows = db.prepare(`SELECT username, ${expr} AS url FROM contact`).all() as Array<{
        username?: string
        url?: string | null
      }>
      for (const row of rows) {
        const uname = typeof row.username === 'string' ? row.username.trim() : ''
        const url = typeof row.url === 'string' ? row.url.trim() : ''
        if (uname && /^https?:\/\//i.test(url)) {
          map.set(uname, url)
        }
      }
      this.contactUrlMap = map
      this.contactPath = dbPath
      this.contactLoadedMtime = mtime
      return map
    } catch {
      return this.contactUrlMap ?? new Map()
    } finally {
      try {
        db?.close()
      } catch {
        /* ignore */
      }
    }
  }

  async resolve(rawWxid: string): Promise<ResolvedAvatar | null> {
    const wxid = rawWxid.trim()
    if (!wxid) return null

    const hash = createHash('sha256').update(wxid).digest('hex').slice(0, 32)
    const diskHit = this.readDiskCache(hash)
    if (diskHit) return diskHit

    const negTs = this.negativeCache.get(wxid)
    if (negTs && Date.now() - negTs < 60_000) {
      return null
    }

    const pending = this.inflight.get(wxid)
    if (pending) return pending

    const task = this.resolveUncached(wxid, hash).finally(() => {
      this.inflight.delete(wxid)
    })
    this.inflight.set(wxid, task)
    return task
  }

  private async resolveUncached(wxid: string, hash: string): Promise<ResolvedAvatar | null> {
    await this.ensureDecryptedDbsReady()

    // Tier 1: Direct read from decrypted head_image.db (0.1ms, race-free)
    // Also supports WeChat 4.x `_xxxx` account folder suffix fallback
    const candidates = [wxid]
    const stripped = wxid.replace(/_[0-9a-fA-F]{4}$/, '')
    if (stripped && stripped !== wxid) candidates.push(stripped)

    const headMap = this.getHeadImageMap()
    for (const key of candidates) {
      const headBuf = headMap.get(key)
      if (headBuf && headBuf.length > 0) {
        const contentType = detectImageContentType(headBuf)
        this.writeDiskCache(hash, headBuf, contentType)
        return { body: headBuf, contentType }
      }
    }

    // Tier 2: Remote avatar URL from decrypted contact.db (covers 99%+ of contacts, groupmates & remaining groups)
    const urlMap = this.getContactUrlMap()
    const remoteUrl = candidates.map((k) => urlMap.get(k)).find(Boolean)
    if (remoteUrl) {
      const controller = new AbortController()
      const timer = setTimeout(() => controller.abort(), 8000)
      try {
        const res = await fetch(remoteUrl, {
          signal: controller.signal,
          headers: { 'User-Agent': 'MicroMessenger Client' },
        })
        if (res.ok) {
          const headerCtype = res.headers.get('content-type') || ''
          const buf = Buffer.from(await res.arrayBuffer())
          if (buf.length > 0 && buf.length < 5 * 1024 * 1024) {
            const contentType = headerCtype.startsWith('image/') ? headerCtype : detectImageContentType(buf)
            this.writeDiskCache(hash, buf, contentType)
            return { body: buf, contentType }
          }
        }
      } catch {
        // Transient network error: do NOT poison negative cache
        return null
      } finally {
        clearTimeout(timer)
      }
    }

    // Tier 3: Fallback to sidecar HTTP only if local decrypted head_image.db wasn't available
    if (headMap.size === 0) {
      try {
        const resp = await this.sidecar.requestRaw('GET', `/api/avatar/${encodeURIComponent(wxid)}`, {
          timeoutMs: 15_000,
        })
        if (resp.status === 200 && resp.body.length > 0) {
          const contentType = resp.headers['content-type'] || detectImageContentType(resp.body)
          this.writeDiskCache(hash, resp.body, contentType)
          return { body: resp.body, contentType }
        }
      } catch {
        return null
      }
    }

    // Only cache negative miss when both decrypted DBs were genuinely loaded
    if (headMap.size > 0 && urlMap.size > 0) {
      this.negativeCache.set(wxid, Date.now())
    }
    return null
  }
}
