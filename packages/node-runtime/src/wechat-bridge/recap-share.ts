/**
 * End-to-end encrypted recap share publisher (AES-256-GCM + zlib + optional passcode PBKDF2).
 *
 * Strictly byte-compatible with the 0ms-streaming Cloudflare Worker player envelope format:
 *   { v: 2, z: 1, locked, salt, iter, iv, ct, theme }
 * Encryption key lives ONLY inside the URL `#k=<base64url>` fragment and is never sent to
 * the cloud Worker. Endpoint & Admin Token are configured locally per user (zero hardcoded
 * personal domains or secrets in the public repository).
 */

import * as crypto from 'node:crypto'
import * as zlib from 'node:zlib'
import type { WeChatBridgeStore } from './bridge-store'
import type { RecapPayload, RecapThemeStyle, ShareRecord } from './types'

export interface EncryptedRecapEnvelope {
  v: 2
  z: 1
  locked: boolean
  salt: string
  iter: number
  iv: string
  ct: string
  theme: 'nebula' | 'film'
}

const LIGHT_STYLES = new Set<string>(['botanical', 'editorial', 'polaroid_warm', 'film'])

function resolveEnvelopeTheme(style?: string): 'nebula' | 'film' {
  return style && LIGHT_STYLES.has(style) ? 'film' : 'nebula'
}

function b64uEncode(buf: Buffer): string {
  return buf.toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

function b64uDecode(str: string): Buffer {
  const padded = str.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (str.length % 4)) % 4)
  return Buffer.from(padded, 'base64')
}

export function encryptRecapPayload(
  payload: Record<string, unknown>,
  options?: { passcode?: string; theme?: 'nebula' | 'film' }
): { envelope: EncryptedRecapEnvelope; urlKey: string } {
  const rawJson = Buffer.from(JSON.stringify(payload), 'utf8')
  const compressed = zlib.deflateSync(rawJson, { level: 9 })
  const urlKey = crypto.randomBytes(32)
  const iv = crypto.randomBytes(12)
  const cleanCode = (options?.passcode ?? '').trim()

  let aesKey: Buffer
  let locked = false
  let saltB64 = ''
  let iter = 0

  if (cleanCode) {
    const salt = crypto.randomBytes(16)
    iter = 60_000
    const keyMaterial = Buffer.concat([urlKey, Buffer.from(`:${cleanCode}`, 'utf8')])
    aesKey = crypto.pbkdf2Sync(keyMaterial, salt, iter, 32, 'sha256')
    locked = true
    saltB64 = b64uEncode(salt)
  } else {
    aesKey = urlKey
  }

  const cipher = crypto.createCipheriv('aes-256-gcm', aesKey, iv)
  const encrypted = Buffer.concat([cipher.update(compressed), cipher.final()])
  const authTag = cipher.getAuthTag()
  // Web Crypto / Python AESGCM expects ciphertext || 16-byte tag concatenated
  const combined = Buffer.concat([encrypted, authTag])

  return {
    envelope: {
      v: 2,
      z: 1,
      locked,
      salt: saltB64,
      iter,
      iv: b64uEncode(iv),
      ct: b64uEncode(combined),
      theme: options?.theme === 'film' ? 'film' : 'nebula',
    },
    urlKey: b64uEncode(urlKey),
  }
}

export function decryptRecapEnvelope(
  envelope: EncryptedRecapEnvelope,
  urlKeyB64u: string,
  passcode = ''
): Record<string, unknown> {
  const urlKey = b64uDecode(urlKeyB64u)
  let aesKey: Buffer
  if (envelope.locked) {
    const salt = b64uDecode(envelope.salt)
    const iter = envelope.iter || 60_000
    const keyMaterial = Buffer.concat([urlKey, Buffer.from(`:${passcode.trim()}`, 'utf8')])
    aesKey = crypto.pbkdf2Sync(keyMaterial, salt, iter, 32, 'sha256')
  } else {
    aesKey = urlKey
  }

  const iv = b64uDecode(envelope.iv)
  const combined = b64uDecode(envelope.ct)
  const authTag = combined.subarray(combined.length - 16)
  const ciphertext = combined.subarray(0, combined.length - 16)

  const decipher = crypto.createDecipheriv('aes-256-gcm', aesKey, iv)
  decipher.setAuthTag(authTag)
  const decrypted = Buffer.concat([decipher.update(ciphertext), decipher.final()])
  const plain = envelope.z === 1 ? zlib.inflateSync(decrypted) : decrypted
  return JSON.parse(plain.toString('utf8')) as Record<string, unknown>
}

export interface WirePayloadOptions {
  subtitle?: string
  styleKey?: RecapThemeStyle | 'nebula' | 'film'
  hideWords?: boolean
  hideCatchphrases?: boolean
}

function mapQuoteSpeaker(
  speaker: string,
  selfName: string,
  peerName: string,
  origSelf?: string,
  origPeer?: string,
  sessionName?: string
): string {
  const sp = (speaker || '').trim()
  if (!sp) return peerName
  if (sp === '我' || (origSelf && sp === origSelf)) return selfName
  if ((origPeer && sp === origPeer) || (sessionName && sp === sessionName)) return peerName
  return sp
}

/**
 * Convert ChatLab's canonical same-source RecapPayload into the Worker player's full 7-Tab wire shape
 * (100% parity with Overview / Relationship / Journey / Types / Time / Topics / Language tabs).
 */
export function buildPlayerWirePayload(
  recap: RecapPayload,
  optsOrSubtitle?: string | WirePayloadOptions
): Record<string, unknown> {
  const opts: WirePayloadOptions =
    typeof optsOrSubtitle === 'string' ? { subtitle: optsOrSubtitle } : (optsOrSubtitle ?? {})

  const selfName = recap.participants.self.name || '我'
  const peerName = recap.participants.partner.name || recap.session.name
  const hourlyCounts = Array.from({ length: 24 }, (_, h) => recap.charts.hourly[h]?.messageCount ?? 0)
  const weekdayCounts = Array.from({ length: 7 }, (_, d) => recap.charts.weekday[d]?.messageCount ?? 0)
  const monthlyCounts: Record<string, number> = {}
  for (const m of recap.charts.monthly) {
    monthlyCounts[m.month] = m.messageCount
  }
  const dailyHeatmap: Record<string, number> = {}
  for (const d of recap.charts.daily.slice(-365)) {
    dailyHeatmap[d.date] = d.messageCount
  }

  const ai = recap.ai
  const playerAiInsights = ai
    ? {
        ...ai,
        theme_title: ai.headline,
        theme_tagline: ai.relationshipPersona || opts.subtitle?.trim() || '',
        editorial_letter: ai.closingLetter || ai.summary || '',
        data_stories: ai.dataStories ?? {},
        special_quotes: (ai.memorableQuotes ?? []).map((q) => ({
          date: q.date,
          speaker: mapQuoteSpeaker(q.speaker, selfName, peerName, ai.selfName, ai.peerName, recap.session.name),
          quote: q.text,
        })),
        special_moments: (ai.turningPoints ?? []).map((tp) => ({
          date: tp.date,
          title: tp.title,
          scene: tp.description,
          vibe: '回忆',
        })),
        relationship_evolution: {
          summary: ai.summary,
          phases: (ai.chapters ?? []).map((c) => ({
            period: c.period ? `${c.period} · ${c.title}` : c.title,
            desc: c.summary,
            quote: c.highlightQuote || '',
          })),
        },
        deep_insights: ai.deepInsights ?? [],
        memory_quiz: (ai.memoryQuiz ?? []).map((q) => ({
          date: q.date,
          question: q.question,
          options: q.options,
          answer_index: q.answerIndex,
          reveal_note: q.revealNote,
        })),
        secret_envelope: ai.secretEnvelope?.body?.trim()
          ? ai.secretEnvelope
          : ai.easterEggs?.length
            ? {
                title: ai.easterEggs[0].title,
                body: ai.easterEggs[0].body,
                sign: ai.easterEggs[0].subtitle || '一直在你身边的我',
              }
            : null,
        ai_design: ai.aiDesign ?? null,
      }
    : null

  const m = recap.metrics
  const ext = recap.extended
  const hideWords = Boolean(opts.hideWords)
  const hideCatchphrases = Boolean(opts.hideCatchphrases)
  const styleKey = opts.styleKey || 'ai_custom'
  const themeBase = resolveEnvelopeTheme(styleKey)

  return {
    v: 3,
    theme: themeBase,
    style_key: styleKey,
    category: recap.session.chatType === 'group' ? 'group' : 'friend',
    scope_label: recap.session.scopeLabel || '精选时光',
    peer_name: peerName,
    self_name: selfName,
    display_name: peerName,
    self_avatar: recap.participants.self.avatarDataUri || '',
    peer_avatar: recap.participants.partner.avatarDataUri || '',
    subtitle: opts.subtitle?.trim() || ai?.relationshipPersona || '把寻常日子慢慢聊暖的这一年',
    timezone: recap.timezone,
    hide_words: hideWords,
    hide_catchphrases: hideCatchphrases,

    // Overview Tab
    total_messages: m.totalMessages,
    total_chars: m.totalChars ?? Math.round(m.textCount * m.avgTextLength),
    span_days: m.spanDays,
    active_days: m.activeDays,
    active_rate: m.spanDays > 0 ? Math.min(100, Math.round((m.activeDays / m.spanDays) * 1000) / 10) : 0,
    daily_avg: m.spanDays > 0 ? Math.round((m.totalMessages / m.spanDays) * 10) / 10 : 0,
    daily_avg_active: m.avgMessagesPerActiveDay,
    first_ts: recap.session.periodStartTs,
    last_ts: recap.session.periodEndTs,
    longest_streak_days: m.longestStreakDays,
    streak_range: m.longestStreakRange,
    daily_heatmap: dailyHeatmap,
    seasons: m.seasons ?? [],

    // Relationship Tab
    sent_count: recap.participants.self.messageCount,
    received_count: recap.participants.partner.messageCount,
    sent_chars: m.sentChars ?? 0,
    received_chars: m.receivedChars ?? 0,
    avg_len_self: m.avgLenSelf ?? 0,
    avg_len_other: m.avgLenOther ?? 0,
    initiator_self: m.initiatorSelf ?? 0,
    initiator_other: m.initiatorOther ?? 0,
    avg_reply_seconds: m.avgReplySeconds ?? m.avgResponseSecondsSelf ?? m.avgResponseSecondsPartner ?? null,
    median_reply_seconds: m.medianReplySeconds ?? null,
    reply_p90_seconds: m.replyP90Seconds ?? null,
    fast_reply_rate: m.fastReplyRate ?? 0,
    sync_score: m.syncScore ?? 0,
    reply_buckets: m.replyBuckets ?? {},
    laugh_self: m.laughSelf ?? 0,
    laugh_other: m.laughOther ?? 0,
    max_burst_count: m.maxBurstCount ?? 0,
    max_burst_date: m.maxBurstDate ?? '',
    max_burst_who: m.maxBurstWho ?? '',
    max_burst_start: m.maxBurstStart ?? '',
    max_burst_end: m.maxBurstEnd ?? '',
    max_burst_minutes: m.maxBurstMinutes ?? 0,
    top_senders: ext?.topSenders ?? [],
    member_profiles: ext?.memberProfiles ?? [],
    relation_ext: ext?.relationExt ?? {},

    // Journey Tab
    busiest_day: m.peakDay?.date ?? '',
    busiest_day_count: m.peakDay?.count ?? 0,
    top_days: (m.topDays ?? []).slice(0, 5),
    milestones: (m.milestones ?? []).slice(0, 6),
    longest_message_chars: m.maxTextLength,
    longest_message_date: m.longestMessageDate ?? '',
    longest_silence_hours: m.longestSilenceHours ?? Math.round(m.longestSilenceDays * 24 * 10) / 10,
    monthly_counts: monthlyCounts,
    monthly_self: recap.charts.monthlySelf ?? {},
    monthly_other: recap.charts.monthlyOther ?? {},
    journey_ext: ext?.journeyExt ?? {},

    // Types Tab
    type_counts: m.typeCounts ?? {},
    media_summary: m.mediaSummary ?? {},
    top_domains: (m.topDomains ?? []).slice(0, 6),
    share_places: m.sharePlaces ?? [],
    top_file_exts: (m.topFileExts ?? []).slice(0, 6),
    text_depth: ext?.textDepth ?? {},

    // Time Tab
    busiest_hour: m.peakHour?.hour ?? 0,
    busiest_weekday: m.busiestWeekday ?? 0,
    hourly_counts: hourlyCounts,
    hourly_self: recap.charts.hourlySelf ?? [],
    hourly_other: recap.charts.hourlyOther ?? [],
    weekday_counts: weekdayCounts,
    workday_count: m.workdayCount ?? 0,
    weekend_count: m.weekendCount ?? 0,
    weekend_ratio: m.weekendRatio ?? 0,
    morning_count: m.morningCount ?? 0,
    afternoon_count: m.afternoonCount ?? 0,
    evening_count: m.eveningCount ?? 0,
    late_night_count: m.lateNightMessages,
    late_night_ratio: m.lateNightRatio ?? 0,
    good_morning_count: m.goodMorningCount ?? 0,
    good_night_count: m.goodNightCount ?? 0,
    earliest_morn_date: m.earliestMornDate ?? '',
    earliest_morn_time: m.earliestMornTime ?? '',
    latest_night_date: m.latestNightDate ?? '',
    latest_night_time: m.latestNightTime ?? '',
    time_ext: ext?.timeExt ?? {},

    // Topics Tab
    top_words: hideWords ? [] : recap.charts.topWords.slice(0, 26),
    top_words_self: hideWords ? [] : (recap.charts.topWordsSelf ?? []).slice(0, 8),
    top_words_other: hideWords ? [] : (recap.charts.topWordsOther ?? []).slice(0, 8),
    shared_words: hideWords ? [] : (recap.charts.sharedWords ?? []).slice(0, 16),
    topic_ext: ext?.topicExt ?? {},

    // Language Preference Tab
    top_emojis: ext?.topEmojis ?? [],
    emoji_sprites: ext?.emojiSprites ?? {},
    pos_self: ext?.posSelf ?? {},
    pos_other: ext?.posOther ?? {},
    pos_all: ext?.posAll ?? {},
    top_modals: ext?.topModals ?? [],
    catchphrases_self: hideCatchphrases ? [] : (ext?.catchphrasesSelf ?? []),
    catchphrases_other: hideCatchphrases ? [] : (ext?.catchphrasesOther ?? []),
    catchphrases_all: hideCatchphrases ? [] : (ext?.catchphrasesAll ?? []),
    hot_repeats: hideCatchphrases ? [] : (ext?.hotRepeats ?? []).slice(0, 6),
    persona: ext?.persona ?? {},
    lang_ext: ext?.langExt ?? {},

    // AI insights & Easter eggs
    ai_insights: playerAiInsights,
    easter_eggs: ai?.easterEggs ?? [],
  }
}

export interface PublishShareParams {
  recap: RecapPayload
  title?: string
  subtitle?: string
  ttlSeconds?: number
  passcode?: string
  theme?: RecapThemeStyle | 'nebula' | 'film'
  hideWords?: boolean
  hideCatchphrases?: boolean
  endpoint?: string
}

export class WeChatRecapShareService {
  private readonly store: WeChatBridgeStore

  constructor(store: WeChatBridgeStore) {
    this.store = store
  }

  async publishShare(params: PublishShareParams): Promise<ShareRecord> {
    const cfg = this.store.getConfig()
    const endpoint = (params.endpoint || cfg.shareEndpoint || '').trim().replace(/\/+$/, '')
    if (!endpoint || !endpoint.startsWith('https://')) {
      throw new Error('请先在设置中配置 HTTPS 加密分享服务地址（例如你的 Cloudflare Worker 域名）')
    }
    const adminToken = this.store.getShareAdminToken()
    if (!adminToken) {
      throw new Error('尚未配置分享服务 Admin Token（保存在本机钥匙串中）')
    }

    const wirePayload = buildPlayerWirePayload(params.recap, {
      subtitle: params.subtitle,
      styleKey: params.theme ?? 'ai_custom',
      hideWords: params.hideWords,
      hideCatchphrases: params.hideCatchphrases,
    })
    const { envelope, urlKey } = encryptRecapPayload(wirePayload, {
      passcode: params.passcode,
      theme: resolveEnvelopeTheme(params.theme),
    })

    const ttlSeconds = Math.max(0, Math.min(365 * 86_400, Math.floor(params.ttlSeconds ?? 30 * 86_400)))
    const resp = await fetch(`${endpoint}/api/share`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${adminToken}`,
      },
      body: JSON.stringify({
        envelope,
        ttl_seconds: ttlSeconds,
      }),
    })

    const data = (await resp.json().catch(() => ({}))) as {
      id?: string
      expires_at?: number
      ttl_seconds?: number
      error?: string
    }
    if (!resp.ok || !data.id) {
      throw new Error(data.error || `Share Worker returned HTTP ${resp.status}`)
    }

    const shareUrl = `${endpoint}/s/${data.id}#k=${urlKey}`
    const record: ShareRecord = {
      shareId: data.id,
      sessionId: params.recap.session.sessionId,
      sessionName: params.recap.session.name,
      title: params.title?.trim() || params.recap.ai?.headline || `${params.recap.session.name} · 年度记忆画册`,
      endpoint,
      shareUrl,
      createdAt: Math.floor(Date.now() / 1000),
      expiresAt: data.expires_at ?? (ttlSeconds > 0 ? Math.floor(Date.now() / 1000) + ttlSeconds : 0),
      ttlSeconds: data.ttl_seconds ?? ttlSeconds,
      revoked: false,
    }
    this.store.addShareRecord(record)
    return record
  }

  async revokeShare(shareId: string): Promise<{ ok: boolean; shareId: string }> {
    const cleanId = shareId.trim()
    if (!cleanId) throw new Error('Invalid shareId')
    const rec = this.store.listShares().find((item) => item.shareId === cleanId)
    const endpoint = (rec?.endpoint || this.store.getConfig().shareEndpoint || '').trim().replace(/\/+$/, '')
    const adminToken = this.store.getShareAdminToken()
    if (!endpoint || !adminToken) {
      throw new Error('缺少分享服务地址或 Admin Token，无法执行远程销毁')
    }

    const resp = await fetch(`${endpoint}/api/share/${encodeURIComponent(cleanId)}`, {
      method: 'DELETE',
      headers: {
        Authorization: `Bearer ${adminToken}`,
      },
    })
    if (!resp.ok && resp.status !== 404) {
      const text = await resp.text().catch(() => '')
      throw new Error(`Remote revoke failed (HTTP ${resp.status}): ${text.slice(0, 120)}`)
    }
    this.store.markShareRevoked(cleanId)
    return { ok: true, shareId: cleanId }
  }
}
