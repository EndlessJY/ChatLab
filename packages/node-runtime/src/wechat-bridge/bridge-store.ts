/**
 * Private local persistence for the WeChat bridge (0700 dirs, 0600 files).
 *
 * Keeps all WeChat-specific link metadata, media maps, voice transcripts,
 * AI deep-read drafts, and share records outside ChatLab's core SQLite schema
 * (preserving schema_version = 10 and minimizing upstream merge conflicts).
 */

import * as fs from 'node:fs'
import * as path from 'node:path'
import * as os from 'node:os'
import { execFileSync } from 'node:child_process'
import type {
  RecapAiInsights,
  ShareRecord,
  VoiceTranscriptEntry,
  WeChatBridgeConfig,
  WeChatMediaMeta,
  WeChatSessionLink,
} from './types'

const KEYCHAIN_SERVICE_SHARE_TOKEN = 'com.chatlab.wechat-bridge.share-admin-token'
const KEYCHAIN_ACCOUNT_DEFAULT = 'default'

export const DEFAULT_BRIDGE_CONFIG: WeChatBridgeConfig = {
  wechatExportDir: '',
  pythonExecutable: '',
  whisperModel: 'mlx-community/whisper-large-v3-turbo',
  defaultExportDir: '',
  shareEndpoint: '',
  aiProvider: 'agy_cli',
  aiMainModel: 'gemini-4-neon-high',
  aiMapModel: 'gemini-4-hydrogen-medium',
  chatlabProviderId: '',
  chatlabModelId: '',
}

function ensurePrivateDir(dirPath: string): void {
  fs.mkdirSync(dirPath, { recursive: true, mode: 0o700 })
  try {
    fs.chmodSync(dirPath, 0o700)
  } catch {
    /* best effort on non-POSIX filesystems */
  }
}

function writeSecureJson(filePath: string, data: unknown): void {
  ensurePrivateDir(path.dirname(filePath))
  const tmpPath = `${filePath}.${process.pid}.${Date.now()}.tmp`
  const payload = JSON.stringify(data, null, 2)
  fs.writeFileSync(tmpPath, payload, { encoding: 'utf8', mode: 0o600 })
  try {
    fs.chmodSync(tmpPath, 0o600)
  } catch {
    /* ignore */
  }
  fs.renameSync(tmpPath, filePath)
}

function readJsonSafe<T>(filePath: string, fallback: T): T {
  try {
    if (!fs.existsSync(filePath)) return fallback
    const raw = fs.readFileSync(filePath, 'utf8')
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}

function sanitizeKeySegment(value: string): string {
  return value.replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 120) || 'default'
}

export class WeChatBridgeStore {
  private readonly rootDir: string
  private readonly configFile: string
  private readonly linksFile: string
  private readonly transcriptsFile: string
  private readonly sharesFile: string
  private readonly mediaMapDir: string
  private readonly aiInsightsDir: string
  private readonly tokenFallbackFile: string

  constructor(systemDir: string) {
    this.rootDir = path.join(systemDir, 'wechat-bridge')
    this.configFile = path.join(this.rootDir, 'config.json')
    this.linksFile = path.join(this.rootDir, 'session-links.json')
    this.transcriptsFile = path.join(this.rootDir, 'voice-transcripts.json')
    this.sharesFile = path.join(this.rootDir, 'shares.json')
    this.mediaMapDir = path.join(this.rootDir, 'media-map')
    this.aiInsightsDir = path.join(this.rootDir, 'ai-insights')
    this.tokenFallbackFile = path.join(this.rootDir, '.share-token')
  }

  getRootDir(): string {
    ensurePrivateDir(this.rootDir)
    return this.rootDir
  }

  // ==================== Config ====================

  getConfig(): WeChatBridgeConfig {
    const stored = readJsonSafe<Partial<WeChatBridgeConfig>>(this.configFile, {})
    return {
      ...DEFAULT_BRIDGE_CONFIG,
      ...stored,
    }
  }

  updateConfig(patch: Partial<WeChatBridgeConfig>): WeChatBridgeConfig {
    const next: WeChatBridgeConfig = {
      ...this.getConfig(),
      ...patch,
    }
    writeSecureJson(this.configFile, next)
    return next
  }

  // ==================== Share Admin Token (macOS Keychain preferred) ====================

  getShareAdminToken(): string | null {
    if (process.platform === 'darwin') {
      try {
        const out = execFileSync(
          '/usr/bin/security',
          ['find-generic-password', '-s', KEYCHAIN_SERVICE_SHARE_TOKEN, '-a', KEYCHAIN_ACCOUNT_DEFAULT, '-w'],
          { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }
        ).trim()
        if (out) return out
      } catch {
        const legacyService = process.env.CHATLAB_LEGACY_SHARE_KEYCHAIN_SERVICE?.trim()
        if (legacyService) {
          try {
            const legacy = execFileSync(
              '/usr/bin/security',
              ['find-generic-password', '-s', legacyService, '-a', KEYCHAIN_ACCOUNT_DEFAULT, '-w'],
              { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }
            ).trim()
            if (legacy) return legacy
          } catch {
            /* ignore */
          }
        }
      }
    }

    try {
      if (fs.existsSync(this.tokenFallbackFile)) {
        const val = fs.readFileSync(this.tokenFallbackFile, 'utf8').trim()
        return val || null
      }
    } catch {
      /* ignore */
    }
    return null
  }

  setShareAdminToken(token: string): void {
    const clean = token.trim()
    if (!clean) {
      this.clearShareAdminToken()
      return
    }
    if (process.platform === 'darwin') {
      try {
        // Use stdin via `security -i` so the token never appears in process argv.
        const escaped = clean.replace(/\\/g, '\\\\').replace(/"/g, '\\"')
        const cmd = `add-generic-password -U -s "${KEYCHAIN_SERVICE_SHARE_TOKEN}" -a "${KEYCHAIN_ACCOUNT_DEFAULT}" -w "${escaped}"\n`
        execFileSync('/usr/bin/security', ['-i'], {
          input: cmd,
          encoding: 'utf8',
          stdio: ['pipe', 'ignore', 'ignore'],
        })
        try {
          fs.unlinkSync(this.tokenFallbackFile)
        } catch {
          /* ignore */
        }
        return
      } catch {
        /* fallback to 0600 file */
      }
    }
    ensurePrivateDir(this.rootDir)
    fs.writeFileSync(this.tokenFallbackFile, clean, { encoding: 'utf8', mode: 0o600 })
  }

  clearShareAdminToken(): void {
    if (process.platform === 'darwin') {
      try {
        execFileSync(
          '/usr/bin/security',
          ['delete-generic-password', '-s', KEYCHAIN_SERVICE_SHARE_TOKEN, '-a', KEYCHAIN_ACCOUNT_DEFAULT],
          { stdio: 'ignore' }
        )
      } catch {
        /* ignore */
      }
    }
    try {
      fs.unlinkSync(this.tokenFallbackFile)
    } catch {
      /* ignore */
    }
  }

  // ==================== Session Links ====================

  listSessionLinks(): WeChatSessionLink[] {
    const map = readJsonSafe<Record<string, WeChatSessionLink>>(this.linksFile, {})
    return Object.values(map).sort((a, b) => b.lastSyncedAt - a.lastSyncedAt)
  }

  getSessionLink(localSessionId: string): WeChatSessionLink | null {
    const map = readJsonSafe<Record<string, WeChatSessionLink>>(this.linksFile, {})
    return map[localSessionId] ?? null
  }

  findSessionLinkByTalker(talker: string, account?: string): WeChatSessionLink | null {
    const map = readJsonSafe<Record<string, WeChatSessionLink>>(this.linksFile, {})
    for (const item of Object.values(map)) {
      if (item.talker === talker && (!account || !item.account || item.account === account)) {
        return item
      }
    }
    return null
  }

  upsertSessionLink(link: WeChatSessionLink): void {
    const map = readJsonSafe<Record<string, WeChatSessionLink>>(this.linksFile, {})
    map[link.localSessionId] = link
    writeSecureJson(this.linksFile, map)
  }

  deleteSessionLink(localSessionId: string): void {
    const map = readJsonSafe<Record<string, WeChatSessionLink>>(this.linksFile, {})
    if (map[localSessionId]) {
      delete map[localSessionId]
      writeSecureJson(this.linksFile, map)
    }
  }

  // ==================== Media Metadata Index ====================

  private getMediaMapPath(localSessionId: string): string {
    return path.join(this.mediaMapDir, `${sanitizeKeySegment(localSessionId)}.json`)
  }

  getSessionMediaMap(localSessionId: string): Record<string, WeChatMediaMeta> {
    return readJsonSafe<Record<string, WeChatMediaMeta>>(this.getMediaMapPath(localSessionId), {})
  }

  mergeSessionMediaMap(localSessionId: string, entries: Record<string, WeChatMediaMeta>): void {
    if (Object.keys(entries).length === 0) return
    const existing = this.getSessionMediaMap(localSessionId)
    const merged = { ...existing, ...entries }
    writeSecureJson(this.getMediaMapPath(localSessionId), merged)
  }

  // ==================== Voice Transcripts ====================

  getTranscriptMap(localSessionId: string): Record<string, VoiceTranscriptEntry> {
    const all = readJsonSafe<Record<string, Record<string, VoiceTranscriptEntry>>>(this.transcriptsFile, {})
    return all[localSessionId] ?? {}
  }

  getTranscript(localSessionId: string, platformMessageId: string): VoiceTranscriptEntry | null {
    return this.getTranscriptMap(localSessionId)[platformMessageId] ?? null
  }

  saveTranscript(localSessionId: string, platformMessageId: string, entry: VoiceTranscriptEntry): void {
    const all = readJsonSafe<Record<string, Record<string, VoiceTranscriptEntry>>>(this.transcriptsFile, {})
    if (!all[localSessionId]) all[localSessionId] = {}
    all[localSessionId][platformMessageId] = entry
    writeSecureJson(this.transcriptsFile, all)
  }

  // ==================== AI Deep-Read Insights ====================

  private getAiInsightPath(cacheKey: string): string {
    return path.join(this.aiInsightsDir, `${sanitizeKeySegment(cacheKey)}.json`)
  }

  getAiInsight(cacheKey: string): RecapAiInsights | null {
    return readJsonSafe<RecapAiInsights | null>(this.getAiInsightPath(cacheKey), null)
  }

  saveAiInsight(cacheKey: string, insight: RecapAiInsights): void {
    writeSecureJson(this.getAiInsightPath(cacheKey), insight)
  }

  // ==================== Share Records ====================

  listShares(): ShareRecord[] {
    const list = readJsonSafe<ShareRecord[]>(this.sharesFile, [])
    return list.sort((a, b) => b.createdAt - a.createdAt)
  }

  addShareRecord(record: ShareRecord): void {
    const list = this.listShares().filter((item) => item.shareId !== record.shareId)
    list.unshift(record)
    writeSecureJson(this.sharesFile, list)
  }

  markShareRevoked(shareId: string): boolean {
    const list = this.listShares()
    let updated = false
    for (const item of list) {
      if (item.shareId === shareId) {
        item.revoked = true
        item.revokedAt = Math.floor(Date.now() / 1000)
        updated = true
      }
    }
    if (updated) writeSecureJson(this.sharesFile, list)
    return updated
  }

  removeShareRecord(shareId: string): boolean {
    const list = this.listShares()
    const next = list.filter((item) => item.shareId !== shareId)
    if (next.length === list.length) return false
    writeSecureJson(this.sharesFile, next)
    return true
  }

  purgeInactiveShares(): number {
    const now = Math.floor(Date.now() / 1000)
    const list = this.listShares()
    const active = list.filter((item) => !item.revoked && (item.expiresAt === 0 || item.expiresAt > now))
    const removed = list.length - active.length
    if (removed > 0) writeSecureJson(this.sharesFile, active)
    return removed
  }
}

export function resolveDefaultExportDir(configured: string): string {
  const trimmed = configured.trim()
  if (trimmed) {
    return trimmed.startsWith('~') ? path.join(os.homedir(), trimmed.slice(1)) : trimmed
  }
  return path.join(os.homedir(), 'Desktop', 'ChatLabExports')
}
