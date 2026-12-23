/**
 * Frontend client for WeChat 4.x Bridge, Rich Media, Whisper V2T,
 * FTS5 Full-Text Search, Multi-Format Batch Export, Same-Source Recap & E2EE Share.
 */

import { ref } from 'vue'
import { buildAuthorizedUrl, fetchWithAuth } from '@/services/utils/http'

export interface WeChatBridgeConfig {
  wechatExportDir: string
  pythonExecutable: string
  whisperModel: string
  defaultExportDir: string
  shareEndpoint: string
  aiProvider: 'agy_cli' | 'chatlab_llm'
  aiMainModel: string
  aiMapModel: string
  chatlabProviderId: string
  chatlabModelId: string
  hasShareAdminToken: boolean
  agyAvailable: boolean
  agyPath: string | null
  resolvedWeChatExportDir: string | null
  resolvedPythonPath: string | null
}

export interface WeChatSidecarStatus {
  available: boolean
  running: boolean
  port: number | null
  resolvedEngineDir: string | null
  resolvedPythonPath: string | null
  externalAppRunning: boolean
  error: string | null
  engineStatus?: {
    current_account?: string | null
    accounts?: Array<string | { wxid?: string; db_dir?: string; current?: boolean; has_key?: boolean }>
    has_key?: boolean
    has_media_key?: boolean
    db_dir?: string
    devtools_enabled?: boolean
    sip_enabled?: boolean
    [key: string]: unknown
  } | null
}

export interface RemoteWeChatSession {
  username: string
  display_name: string
  category: string
  message_count?: number
  sort_timestamp?: number
  summary?: string
  labels?: string[]
}

export interface WeChatSessionLink {
  localSessionId: string
  account: string
  talker: string
  displayName: string
  category: string
  lastSyncedTs: number
  lastSyncedAt: number
  messageCount: number
  ownerPlatformId?: string
}

export interface WeChatMediaMeta {
  platformMessageId: string
  serverId: number
  localId: number
  timestamp: number
  typeName: string
  kind: 'image' | 'sticker' | 'voice' | 'video' | 'file' | 'link' | 'other'
  md5?: string
  packedHex?: string
  duration?: number
  filename?: string
  title?: string
  url?: string
  extra?: Record<string, unknown>
}

export interface VoiceTranscriptEntry {
  text: string
  model: string
  updatedAt: number
}

export interface DirectSyncProgress {
  jobId: string
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  totalSessions: number
  completedSessions: number
  currentTalker: string
  currentName: string
  fetchedMessages: number
  importedMessages: number
  results: Array<{
    talker: string
    displayName: string
    localSessionId?: string
    newMessageCount: number
    duplicateCount?: number
    error?: string
  }>
  error?: string
}

export type BatchExportFormat = 'html' | 'md' | 'json' | 'csv' | 'txt' | 'pdf' | 'jsonl'

export interface BatchExportJob {
  jobId: string
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  format: BatchExportFormat
  outDir: string
  totalSessions: number
  completedSessions: number
  currentSessionName: string
  files: Array<{
    sessionId: string
    sessionName: string
    filePath: string
    messageCount: number
    error?: string
  }>
  error?: string
}

export interface FtsIndexStatus {
  ready: boolean
  indexedSessions: number
  indexedMessages: number
  building: boolean
  progress: number
  lastBuiltAt: number | null
  error: string | null
}

export interface FtsSearchHit {
  sessionId: string
  sessionName: string
  messageId: number
  platformMessageId: string | null
  ts: number
  type: number
  senderName: string
  senderPlatformId: string
  content: string
  snippet: string
}

export interface RecapEasterEgg {
  id: string
  title: string
  subtitle?: string
  body: string
  dateLabel?: string
  badge?: string
}

export type RecapThemeStyle =
  | 'ai_custom'
  | 'celestial'
  | 'sunset_film'
  | 'ocean_mist'
  | 'botanical'
  | 'editorial'
  | 'polaroid_warm'

export interface RecapAiInsights {
  version: number
  generatedAt: number
  provider: string
  mainModel: string
  mapModel: string
  selfName?: string
  peerName?: string
  headline: string
  summary: string
  relationshipPersona: string
  keywords: string[]
  chapters: Array<{ title: string; period: string; summary: string; highlightQuote?: string }>
  turningPoints: Array<{ date: string; title: string; description: string }>
  memorableQuotes: Array<{ speaker: string; date: string; text: string; note?: string }>
  closingLetter: string
  easterEggs: RecapEasterEgg[]
  dataStories?: {
    busiest_day_story?: string
    top_day_notes?: Record<string, string>
    season_notes?: Record<string, string>
    latest_night_note?: string
    max_burst_note?: string
    milestone_notes?: Record<string, string>
  }
  deepInsights?: Array<{ title: string; story: string }>
  memoryQuiz?: Array<{ date: string; question: string; options: string[]; answerIndex: number; revealNote: string }>
  secretEnvelope?: { title: string; body: string; sign: string } | null
  aiDesign?: Record<string, unknown> | null
  chunkCount?: number
  editedAt?: number
}

export interface RecapAiJob {
  jobId: string
  sessionId: string
  cacheKey: string
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  stage: string
  progress: number
  totalChunks: number
  completedChunks: number
  message: string
  result?: RecapAiInsights
  error?: string
}

export interface RecapPayload {
  schemaVersion: number
  generatedAt: number
  timezone: string
  session: {
    sessionId: string
    name: string
    chatType: 'private' | 'group'
    platform: string
    periodStartTs: number
    periodEndTs: number
    periodLabel: string
  }
  participants: {
    self: { name: string; platformId: string; avatarDataUri: string | null; messageCount: number; share: number }
    partner: { name: string; platformId: string; avatarDataUri: string | null; messageCount: number; share: number }
    members: Array<{
      name: string
      platformId: string
      avatarDataUri: string | null
      messageCount: number
      share: number
    }>
  }
  metrics: {
    totalMessages: number
    activeDays: number
    spanDays: number
    avgMessagesPerActiveDay: number
    textCount: number
    avgTextLength: number
    maxTextLength: number
    longestStreakDays: number
    longestStreakRange: string
    peakDay: { date: string; count: number } | null
    peakHour: { hour: number; count: number } | null
    peakMonth: { month: string; count: number } | null
    lateNightMessages: number
    longestSilenceDays: number
    avgResponseSecondsSelf: number | null
    avgResponseSecondsPartner: number | null
    initiateRatioSelf: number | null
  }
  charts: {
    hourly: Array<{ hour: number; messageCount: number }>
    weekday: Array<{ weekday: number; messageCount: number }>
    heatmap: Array<[number, number, number]>
    monthly: Array<{ month: string; messageCount: number; activeDays: number }>
    daily: Array<{ date: string; messageCount: number }>
    messageTypes: Array<{ type: number; label: string; count: number }>
    topWords: Array<{ word: string; count: number }>
  }
  ai: RecapAiInsights | null
}

export interface ShareRecord {
  shareId: string
  sessionId: string
  sessionName: string
  title: string
  endpoint: string
  shareUrl: string
  createdAt: number
  expiresAt: number
  ttlSeconds: number
  revoked: boolean
  revokedAt?: number
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetchWithAuth(url, init)
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    const err = (data as { error?: string })?.error || `HTTP ${resp.status}`
    throw new Error(err)
  }
  return data as T
}

// ==================== Reactive Emoji & Session Media Caches ====================

const emojiTokens = ref<Record<string, string>>({})
const emojiCodes = ref<Record<string, string>>({})
let emojiLoaded = false
let emojiLoadPromise: Promise<Record<string, string>> | null = null

export async function ensureWeChatEmojiMap(force = false): Promise<Record<string, string>> {
  if (emojiLoaded && !force) return emojiTokens.value
  if (emojiLoadPromise && !force) return emojiLoadPromise
  emojiLoadPromise = (async () => {
    try {
      const res = await requestJson<{
        available?: boolean
        tokens?: Record<string, string>
        codes?: Record<string, string>
      }>('/_web/wechat-bridge/emoji/map')
      if (res.available && res.tokens && Object.keys(res.tokens).length > 0) {
        emojiTokens.value = res.tokens
        emojiCodes.value = res.codes ?? {}
        emojiLoaded = true
      }
    } catch {
      /* sidecar may not be running yet; allow retry later */
    } finally {
      emojiLoadPromise = null
    }
    return emojiTokens.value
  })()
  return emojiLoadPromise
}

export function renderWeChatEmojiHtml(escapedHtml: string): string {
  const map = emojiTokens.value
  if (!escapedHtml || Object.keys(map).length === 0) return escapedHtml
  return escapedHtml.replace(/\[([^[\]]{1,16})\]/g, (full, inner: string) => {
    const bare = inner.trim()
    const fname = map[bare.toLowerCase()] || map[bare] || map[full] || map[full.toLowerCase()]
    if (!fname) return full
    const src = buildAuthorizedUrl(`/_web/wechat-bridge/emoji/${encodeURIComponent(fname)}`)
    return `<img src="${src}" alt="${full}" title="${full}" class="inline-block h-[1.25em] w-[1.25em] align-[-0.2em] mx-[1px] select-none" loading="lazy" />`
  })
}

export function resolveBridgeAssetUrl(url?: string | null): string | null {
  if (!url) return null
  if (url.startsWith('/_web/wechat-bridge/')) {
    return buildAuthorizedUrl(url)
  }
  return url
}

export function buildBridgeMediaUrl(params: { sessionId: string; platformMessageId: string; kind?: string }): string {
  const qs = new URLSearchParams({
    sessionId: params.sessionId,
    platformMessageId: params.platformMessageId,
  })
  if (params.kind) qs.set('kind', params.kind)
  return buildAuthorizedUrl(`/_web/wechat-bridge/media?${qs.toString()}`)
}

const sessionBridgeCache = new Map<
  string,
  {
    link: WeChatSessionLink | null
    mediaMap: Record<string, WeChatMediaMeta>
    transcripts: Record<string, VoiceTranscriptEntry>
  }
>()
const sessionBridgeVersion = ref(0)

export async function loadSessionBridgeContext(sessionId: string, force = false) {
  if (!sessionId) return null
  if (!force && sessionBridgeCache.has(sessionId)) {
    return sessionBridgeCache.get(sessionId)!
  }
  try {
    const res = await requestJson<{
      link: WeChatSessionLink | null
      mediaMap: Record<string, WeChatMediaMeta>
      transcripts: Record<string, VoiceTranscriptEntry>
    }>(`/_web/wechat-bridge/links/${encodeURIComponent(sessionId)}`)
    sessionBridgeCache.set(sessionId, res)
    sessionBridgeVersion.value++
    return res
  } catch {
    return null
  }
}

export function getCachedSessionMediaMeta(
  sessionId: string,
  platformMessageId?: string | null
): WeChatMediaMeta | null {
  void sessionBridgeVersion.value
  if (!sessionId || !platformMessageId) return null
  return sessionBridgeCache.get(sessionId)?.mediaMap?.[platformMessageId] ?? null
}

export function getCachedVoiceTranscript(
  sessionId: string,
  platformMessageId?: string | null
): VoiceTranscriptEntry | null {
  void sessionBridgeVersion.value
  if (!sessionId || !platformMessageId) return null
  return sessionBridgeCache.get(sessionId)?.transcripts?.[platformMessageId] ?? null
}

export function isSessionLinkedToWeChat(sessionId: string): boolean {
  void sessionBridgeVersion.value
  return Boolean(sessionBridgeCache.get(sessionId)?.link)
}

// ==================== API Client ====================

export const wechatBridgeApi = {
  getConfig: () => requestJson<WeChatBridgeConfig>('/_web/wechat-bridge/config'),
  updateConfig: (patch: Partial<WeChatBridgeConfig> & { shareAdminToken?: string }) =>
    requestJson<WeChatBridgeConfig>('/_web/wechat-bridge/config', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  getStatus: (probe = false) =>
    requestJson<WeChatSidecarStatus>(`/_web/wechat-bridge/status${probe ? '?probe=1' : ''}`),
  startSidecar: () => requestJson<WeChatSidecarStatus>('/_web/wechat-bridge/sidecar/start', { method: 'POST' }),
  stopSidecar: () => requestJson<{ ok: boolean }>('/_web/wechat-bridge/sidecar/stop', { method: 'POST' }),

  // Accounts & Keys
  switchAccount: (wxid: string) =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ wxid }),
    }),
  importKey: (payload: { key: string; wxid?: string; db_dir?: string }) =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/import-key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  verifyAccount: (wxid?: string) =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(wxid ? { wxid } : {}),
    }),
  autoMediaKey: () =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/auto-media-key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }),
  importMediaKey: (payload: { aes_key?: string; xor_key?: string }) =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/import-media-key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  startAutoCapture: (mode = 'auto') =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/auto-capture/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode }),
    }),
  getAutoCaptureStatus: () => requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/auto-capture/status'),
  cancelAutoCapture: () =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/accounts/auto-capture/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }),
  clearSidecarCache: () =>
    requestJson<Record<string, unknown>>('/_web/wechat-bridge/cache/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }),

  // Sessions & Direct Sync
  listRemoteSessions: (params?: { category?: string; q?: string; counts?: boolean }) => {
    const qs = new URLSearchParams()
    if (params?.category) qs.set('category', params.category)
    if (params?.q) qs.set('q', params.q)
    qs.set('counts', params?.counts === false ? '0' : '1')
    return requestJson<{ sessions: RemoteWeChatSession[]; links: WeChatSessionLink[] }>(
      `/_web/wechat-bridge/remote-sessions?${qs.toString()}`
    )
  },
  listLinks: () => requestJson<{ links: WeChatSessionLink[] }>('/_web/wechat-bridge/links'),
  startDirectSync: (
    sessions: Array<{ talker: string; displayName?: string; category?: string; mode?: 'incremental' | 'full' }>
  ) =>
    requestJson<DirectSyncProgress>('/_web/wechat-bridge/sync/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sessions }),
    }),
  getDirectSyncStatus: (jobId: string) =>
    requestJson<DirectSyncProgress>(`/_web/wechat-bridge/sync/status/${encodeURIComponent(jobId)}`),
  cancelDirectSync: (jobId: string) =>
    requestJson<{ ok: boolean }>(`/_web/wechat-bridge/sync/cancel/${encodeURIComponent(jobId)}`, { method: 'POST' }),

  // Voice Whisper
  transcribeVoice: async (params: {
    sessionId: string
    platformMessageId: string
    messageId?: number
    writeBackToDb?: boolean
    force?: boolean
  }) => {
    const res = await requestJson<{ cached: boolean; entry: VoiceTranscriptEntry; writtenBack: boolean }>(
      '/_web/wechat-bridge/voice/transcribe',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(params),
      }
    )
    const entry = sessionBridgeCache.get(params.sessionId)
    if (entry) {
      entry.transcripts[params.platformMessageId] = res.entry
      sessionBridgeVersion.value++
    }
    return res
  },

  // FTS5
  getFtsStatus: () => requestJson<FtsIndexStatus>('/_web/wechat-bridge/fts/status'),
  buildFtsIndex: (sessionIds?: string[]) =>
    requestJson<FtsIndexStatus>('/_web/wechat-bridge/fts/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(sessionIds ? { sessionIds } : {}),
    }),
  clearFtsIndex: () => requestJson<{ ok: boolean }>('/_web/wechat-bridge/fts/clear', { method: 'POST' }),
  searchFts: (params: {
    q: string
    sessionId?: string
    sender?: string
    type?: number
    startTs?: number
    endTs?: number
    limit?: number
    offset?: number
  }) => {
    const qs = new URLSearchParams()
    qs.set('q', params.q)
    if (params.sessionId) qs.set('sessionId', params.sessionId)
    if (params.sender) qs.set('sender', params.sender)
    if (params.type !== undefined) qs.set('type', String(params.type))
    if (params.startTs !== undefined) qs.set('startTs', String(params.startTs))
    if (params.endTs !== undefined) qs.set('endTs', String(params.endTs))
    if (params.limit !== undefined) qs.set('limit', String(params.limit))
    if (params.offset !== undefined) qs.set('offset', String(params.offset))
    return requestJson<{ total: number; hits: FtsSearchHit[]; tookMs: number }>(
      `/_web/wechat-bridge/fts/search?${qs.toString()}`
    )
  },

  // Batch Export
  startBatchExport: (payload: {
    sessionIds: string[]
    format: BatchExportFormat
    startTs?: number
    endTs?: number
    allTime?: boolean
    outDir?: string
    timezone?: string
  }) =>
    requestJson<BatchExportJob>('/_web/wechat-bridge/export/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  getBatchExportStatus: (jobId: string) =>
    requestJson<BatchExportJob>(`/_web/wechat-bridge/export/status/${encodeURIComponent(jobId)}`),
  cancelBatchExport: (jobId: string) =>
    requestJson<{ ok: boolean }>(`/_web/wechat-bridge/export/cancel/${encodeURIComponent(jobId)}`, { method: 'POST' }),
  openLocalPath: (targetPath: string) =>
    requestJson<{ ok: boolean }>('/_web/wechat-bridge/open-path', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: targetPath }),
    }),

  // Recap & AI & Share
  buildRecap: (payload: {
    sessionId: string
    startTs?: number
    endTs?: number
    timezone?: string
    selfName?: string
    peerName?: string
    includeAvatars?: boolean
  }) =>
    requestJson<{ cacheKey: string; recap: RecapPayload }>('/_web/wechat-bridge/recap/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  startRecapAi: (payload: {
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
  }) =>
    requestJson<RecapAiJob>('/_web/wechat-bridge/recap/ai/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  getRecapAiStatus: (jobId: string) =>
    requestJson<RecapAiJob>(`/_web/wechat-bridge/recap/ai/status/${encodeURIComponent(jobId)}`),
  cancelRecapAi: (jobId: string) =>
    requestJson<{ ok: boolean }>(`/_web/wechat-bridge/recap/ai/cancel/${encodeURIComponent(jobId)}`, {
      method: 'POST',
    }),
  updateRecapAi: (cacheKey: string, patch: Partial<RecapAiInsights>) =>
    requestJson<{ ok: boolean; insight: RecapAiInsights }>('/_web/wechat-bridge/recap/ai/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cacheKey, patch }),
    }),
  createShare: (payload: {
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
    theme?: RecapThemeStyle
    hideWords?: boolean
    hideCatchphrases?: boolean
    endpoint?: string
  }) =>
    requestJson<{ ok: boolean; record: ShareRecord }>('/_web/wechat-bridge/recap/share/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  listShares: () => requestJson<{ shares: ShareRecord[] }>('/_web/wechat-bridge/recap/share/list'),
  revokeShare: (shareId: string) =>
    requestJson<{ ok: boolean; shareId: string }>('/_web/wechat-bridge/recap/share/revoke', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ shareId }),
    }),
  deleteShareRecord: (shareId: string) =>
    requestJson<{ ok: boolean; removed: boolean }>('/_web/wechat-bridge/recap/share/delete-record', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ shareId }),
    }),
  purgeInactiveShares: () =>
    requestJson<{ ok: boolean; removed: number }>('/_web/wechat-bridge/recap/share/purge-inactive', {
      method: 'POST',
    }),
}
