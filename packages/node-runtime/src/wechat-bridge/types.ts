/**
 * WeChat 4.x Bridge shared types (Sidecar, Direct Sync, Rich Media, Batch Export, Recap & Share).
 */

export interface WeChatBridgeConfig {
  /** Path to local wechat-export repo or Python runtime directory (optional; auto-discovered if empty). */
  wechatExportDir: string
  /** Path to Python executable (optional; defaults to <wechatExportDir>/.venv/bin/python3). */
  pythonExecutable: string
  /** Default Whisper model for on-demand voice transcription. */
  whisperModel: string
  /** Default output directory for batch exports (empty => ~/Desktop/ChatLabExports). */
  defaultExportDir: string
  /** Share Cloudflare Worker base URL (user-configured locally; never hardcoded in public repo). */
  shareEndpoint: string
  /** AI deep-read provider: 'agy_cli' | 'chatlab_llm'. */
  aiProvider: 'agy_cli' | 'chatlab_llm'
  /** Main model for Reduce/synthesis stage (e.g. 'gemini-4-neon-high'). */
  aiMainModel: string
  /** Map model for chunked reading stage (e.g. 'gemini-4-hydrogen-medium'). */
  aiMapModel: string
  /** Optional ChatLab LLM provider ID when aiProvider === 'chatlab_llm'. */
  chatlabProviderId: string
  /** Optional ChatLab LLM model ID when aiProvider === 'chatlab_llm'. */
  chatlabModelId: string
}

export interface WeChatBridgePublicConfig extends WeChatBridgeConfig {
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
  engineStatus?: Record<string, unknown> | null
}

export interface WeChatSessionLink {
  localSessionId: string
  account: string
  talker: string
  displayName: string
  category: 'friend' | 'group' | 'following' | string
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

export interface DirectSyncSessionRequest {
  talker: string
  displayName?: string
  category?: string
  mode?: 'incremental' | 'full'
  startTime?: number
  endTime?: number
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

export interface BatchExportRequest {
  sessionIds: string[]
  format: BatchExportFormat
  startTs?: number
  endTs?: number
  allTime?: boolean
  outDir?: string
  includeMediaThumbnails?: boolean
  timezone?: string
}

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
  createdAt: number
  finishedAt?: number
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

export interface RecapDataStories {
  busiest_day_story?: string
  top_day_notes?: Record<string, string>
  season_notes?: Record<string, string>
  latest_night_note?: string
  max_burst_note?: string
  milestone_notes?: Record<string, string>
}

export interface RecapDeepInsight {
  title: string
  story: string
}

export interface RecapMemoryQuizItem {
  date: string
  question: string
  options: string[]
  answerIndex: number
  revealNote: string
}

export interface RecapSecretEnvelope {
  title: string
  body: string
  sign: string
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
  chapters: Array<{
    title: string
    period: string
    summary: string
    highlightQuote?: string
  }>
  turningPoints: Array<{
    date: string
    title: string
    description: string
  }>
  memorableQuotes: Array<{
    speaker: string
    date: string
    text: string
    note?: string
  }>
  closingLetter: string
  easterEggs: RecapEasterEgg[]
  dataStories?: RecapDataStories
  deepInsights?: RecapDeepInsight[]
  memoryQuiz?: RecapMemoryQuizItem[]
  secretEnvelope?: RecapSecretEnvelope | null
  aiDesign?: Record<string, unknown> | null
  chunkCount?: number
  editedAt?: number
}

export interface RecapAiJob {
  jobId: string
  sessionId: string
  cacheKey: string
  status: 'running' | 'completed' | 'failed' | 'cancelled'
  stage: 'preparing' | 'mapping' | 'reducing' | 'done' | 'error'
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
    scopeLabel?: string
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
  /** Directly sourced from ChatLab core/query (exact parity with the 7 insight tabs). */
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
    totalChars?: number
    sentChars?: number
    receivedChars?: number
    avgLenSelf?: number
    avgLenOther?: number
    workdayCount?: number
    weekendCount?: number
    weekendRatio?: number
    morningCount?: number
    afternoonCount?: number
    eveningCount?: number
    lateNightRatio?: number
    initiatorSelf?: number
    initiatorOther?: number
    avgReplySeconds?: number | null
    medianReplySeconds?: number | null
    replyP90Seconds?: number | null
    fastReplyRate?: number
    syncScore?: number
    replyBuckets?: Record<string, number>
    laughSelf?: number
    laughOther?: number
    goodMorningCount?: number
    goodNightCount?: number
    earliestMornDate?: string
    earliestMornTime?: string
    latestNightDate?: string
    latestNightTime?: string
    maxBurstCount?: number
    maxBurstDate?: string
    maxBurstWho?: string
    maxBurstStart?: string
    maxBurstEnd?: string
    maxBurstMinutes?: number
    longestMessageDate?: string
    longestSilenceHours?: number
    busiestWeekday?: number
    topDays?: Array<{ date: string; count: number }>
    seasons?: Array<{ name: string; count: number; peak_month: string }>
    milestones?: Array<{ count: number; date: string; type?: string }>
    typeCounts?: Record<string, number>
    mediaSummary?: Record<string, number>
    topDomains?: Array<{ domain: string; count: number }>
    sharePlaces?: Array<{ icon: string; label: string; count: number }>
    topFileExts?: Array<{ ext: string; count: number }>
  }
  charts: {
    hourly: Array<{ hour: number; messageCount: number }>
    hourlySelf?: number[]
    hourlyOther?: number[]
    weekday: Array<{ weekday: number; messageCount: number }>
    heatmap: Array<[number, number, number]>
    monthly: Array<{ month: string; messageCount: number; activeDays: number }>
    monthlySelf?: Record<string, number>
    monthlyOther?: Record<string, number>
    daily: Array<{ date: string; messageCount: number }>
    messageTypes: Array<{ type: number; label: string; count: number }>
    topWords: Array<{ word: string; count: number }>
    topWordsSelf?: Array<{ word: string; count: number }>
    topWordsOther?: Array<{ word: string; count: number }>
    sharedWords?: Array<{ word: string; count: number; self_count: number; other_count: number }>
  }
  /** Complete 7-Tab extended analytics matching ChatLab's Overview/Relationship/Journey/Types/Time/Topics/Language tabs. */
  extended?: {
    topEmojis: Array<{ emoji: string; name: string; count: number }>
    emojiSprites: Record<string, string>
    posSelf: Record<string, number>
    posOther: Record<string, number>
    posAll: Record<string, number>
    topModals: Array<{ word: string; count: number }>
    catchphrasesSelf: Array<{ text: string; count: number; shared?: boolean }>
    catchphrasesOther: Array<{ text: string; count: number; shared?: boolean }>
    catchphrasesAll: Array<{ text: string; count: number }>
    hotRepeats: Array<{ text: string; count: number }>
    persona: { punct_style: string }
    topSenders: Array<{ name: string; count: number }>
    memberProfiles: Array<{
      name: string
      count: number
      ratio: number
      chars: number
      avg_len: number
      night_count: number
      streak_days: number
    }>
    relationExt: Record<string, unknown>
    journeyExt: Record<string, unknown>
    textDepth: Record<string, unknown>
    timeExt: Record<string, unknown>
    topicExt: Record<string, unknown>
    langExt: Record<string, unknown>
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
