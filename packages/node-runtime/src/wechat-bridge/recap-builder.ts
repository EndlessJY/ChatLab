/**
 * Same-source Recap Payload builder (100% parity with ChatLab's 7 insight tabs).
 *
 * Computes all Overview / Relationship / Journey / Types / Time / Topics / Language metrics
 * directly from ChatLab's SQLite database under the configured timezone (`Asia/Shanghai` default)
 * so every single tab's data is accurately represented in the shareable annual recap album.
 */

import {
  formatZonedDate,
  getActiveTimezone,
  getDailyActivity,
  getJourneyStats,
  getMemberActivity,
  getMessageTypeStats,
  getSessionMeta,
  getTextStats,
  getTimeDistribution,
  getTimeRange,
  messageTypeToString,
  normalizeTimezone,
  setActiveTimezone,
  zonedDayNumber,
} from '@openchatlab/core'
import { MessageType, type TimeFilter } from '@openchatlab/shared-types'
import { createJiebaNlpProvider } from '../jieba-nlp-provider'
import type { DatabaseManager } from '../database-manager'
import type { WeChatBridgeStore } from './bridge-store'
import type { WeChatSidecarManager } from './sidecar-manager'
import type { WeChatAvatarResolver } from './avatar-resolver'
import type { RecapAiInsights, RecapPayload } from './types'

export interface BuildRecapOptions {
  sessionId: string
  startTs?: number
  endTs?: number
  timezone?: string
  selfName?: string
  peerName?: string
  aiInsights?: RecapAiInsights | null
  includeAvatars?: boolean
}

const CONVERSATION_GAP_4H = 4 * 3600
const CONVERSATION_GAP_30M = 1800
const RE_EMOJI_TOKEN = /\[([A-Za-z0-9!！\-\u4e00-\u9fff ]{1,18})\]/g
const RE_URL = /https?:\/\/([^\s/]+)/gi
const RE_LAUGH = /哈哈+|嘿嘿+|呵呵+|笑死|2333+|hhh+/gi
const RE_GOOD_MORNING = /(早安|早上好|早呀|早啊|早哦|醒啦|起床啦|起床了)/
const RE_GOOD_NIGHT = /(晚安|好梦|睡啦|睡觉啦|睡觉了|早点睡|快睡吧|先睡啦|先睡了)/
const ZH_MODALS = new Set('吧呢吗嘛啊呀啦哦噢哈哇哟呗咧咯喽哒捏噻嘞喔耶滴'.split(''))
const ZH_ADVERBS = new Set([
  '很',
  '非常',
  '特别',
  '超级',
  '太',
  '真',
  '真的',
  '挺',
  '蛮',
  '最',
  '更',
  '比较',
  '稍微',
  '有点',
  '大概',
  '可能',
  '应该',
  '肯定',
  '一定',
  '必须',
  '居然',
  '竟然',
  '简直',
  '果然',
  '其实',
  '确实',
  '本来',
  '原来',
  '刚刚',
  '已经',
  '正在',
  '马上',
  '立刻',
  '赶紧',
  '一直',
  '总是',
  '经常',
  '还是',
  '就是',
  '只是',
  '只有',
  '不仅',
])
const ZH_ADJS = new Set([
  '好',
  '坏',
  '大',
  '小',
  '多',
  '少',
  '高',
  '矮',
  '长',
  '短',
  '快',
  '慢',
  '早',
  '晚',
  '新',
  '旧',
  '冷',
  '热',
  '暖',
  '累',
  '困',
  '饿',
  '忙',
  '贵',
  '便宜',
  '美',
  '帅',
  '漂亮',
  '好看',
  '可爱',
  '开心',
  '高兴',
  '快乐',
  '难过',
  '伤心',
  '生气',
  '委屈',
  '舒服',
  '难受',
  '好吃',
  '有趣',
  '好玩',
  '无聊',
  '重要',
  '简单',
  '容易',
  '麻烦',
  '方便',
  '安全',
  '干净',
  '安静',
  '棒',
  '厉害',
  '优秀',
  '完美',
  '不错',
  '挺好',
  '幸福',
  '温暖',
  '温柔',
  '聪明',
  '满意',
  '激动',
  '感动',
  '轻松',
  '辛苦',
])
const ZH_VERBS = new Set([
  '吃',
  '喝',
  '睡',
  '玩',
  '看',
  '听',
  '说',
  '讲',
  '聊',
  '问',
  '回',
  '发',
  '收',
  '买',
  '给',
  '拿',
  '带',
  '放',
  '找',
  '等',
  '来',
  '去',
  '走',
  '跑',
  '坐',
  '做',
  '写',
  '拍',
  '笑',
  '哭',
  '想',
  '觉得',
  '知道',
  '明白',
  '记得',
  '希望',
  '喜欢',
  '爱',
  '想要',
  '准备',
  '开始',
  '结束',
  '继续',
  '完成',
  '帮忙',
  '照顾',
  '支持',
  '相信',
  '谢谢',
  '加油',
  '学习',
  '工作',
  '上班',
  '下班',
  '加班',
  '开会',
  '休息',
  '回家',
  '吃饭',
  '睡觉',
  '起床',
  '洗澡',
  '散步',
  '运动',
  '开车',
  '旅游',
  '聚餐',
  '聊天',
  '视频',
  '语音',
  '做饭',
  '收拾',
  '整理',
  '检查',
  '测试',
  '安排',
  '计划',
  '决定',
  '陪',
])
const BAD_BOUNDARY_CHARS = new Set('了的得地着过呢吗嘛吧啊呀哦噢啦哈哇哟呗咧咯喽哒捏'.split(''))
const KEEP_REDUPLICATED = new Set(['宝宝', '抱抱', '亲亲', '贴贴', '乖乖', '慢慢', '岁岁', '年年', '多多'])
const EXTRA_CHAT_STOPWORDS = new Set([
  '一个',
  '两个',
  '几个',
  '这个',
  '那个',
  '这些',
  '那些',
  '这种',
  '那种',
  '比较',
  '会儿',
  '不想',
  '告诉',
  '时候',
  '时间',
  '地方',
  '东西',
  '事情',
  '问题',
  '方面',
  '意思',
  '情况',
  '样子',
  '办法',
  '机会',
  '结果',
  '嗯嗯',
  '嗯呐',
  '嗯呢',
  '好的',
  '好的呢',
  '好的啦',
  '好的呀',
  '好哒',
  '好滴',
  '好嘞',
  '好吧',
  '行吧',
  '哈哈',
  '哈哈哈',
  '哈哈哈哈',
  '哈哈哈哈哈',
  '嘿嘿',
  '嘿嘿嘿',
  '呵呵',
  '就是',
  '只是',
  '只有',
  '只要',
  '而且',
  '并且',
  '或者',
  '以及',
  '其实',
  '确实',
  '本来',
  '原来',
  '一下',
  '一会儿',
  '一会',
  '一点',
  '有点',
  '有些',
  '一起',
  '一直',
  '一样',
  '一般',
  '一定',
  '一边',
  '已经',
  '正在',
  '刚刚',
  '刚才',
  '马上',
  '立刻',
  '突然',
  '总是',
  '经常',
  '平时',
  '偶尔',
  '有时候',
  '今天',
  '明天',
  '昨天',
  '前天',
  '后天',
  '今年',
  '明年',
  '去年',
  '现在',
  '以后',
  '以前',
  '之前',
  '之后',
  '早上',
  '上午',
  '中午',
  '下午',
  '晚上',
  '今晚',
  '明早',
  '昨晚',
  '白天',
  '每天',
  '天天',
  '真的',
  '真是',
  '不是',
  '是不是',
  '是不',
  '还有',
  '不会',
  '不能',
  '不要',
  '不用',
  '不行',
  '不好',
  '不错',
  '出来',
  '起来',
  '过去',
  '过来',
  '上去',
  '下去',
  '进来',
  '进去',
  '开始',
  '结束',
  '完成',
  '好好',
  '慢慢',
  '快点',
  '早点',
  '晚点',
  '太好了',
  '没什么',
  '没关系',
  '没事',
  '不用谢',
  '差不多',
  '什么',
  '怎么',
  '怎样',
  '为什么',
  '为啥',
  '干嘛',
  '干啥',
  '哪里',
  '哪儿',
  '哪个',
  '哪些',
  '多少',
  '可以',
  '可能',
  '应该',
  '必须',
  '需要',
  '想要',
  '觉得',
  '感觉',
  '知道',
  '明白',
  '以为',
  '发现',
  '看看',
  '这里',
  '那里',
  '这边',
  '那边',
  '这样',
  '那样',
  '这么',
  '那么',
  '还是',
  '但是',
  '可是',
  '不过',
  '因为',
  '所以',
  '然后',
  '接着',
  '如果',
  '要是',
  '虽然',
  '即使',
  '我们',
  '你们',
  '他们',
  '咱们',
  '自己',
  '大家',
  '别人',
  '人家',
  '没有',
  '好像',
  '大概',
  '应该',
  '直接',
  '完全',
  '特别',
  '非常',
  '超级',
  '还是',
  '的话',
  'the',
  'and',
  'for',
  'that',
  'this',
  'with',
  'you',
  'are',
  'not',
  'have',
  'from',
  'but',
  'was',
  'were',
  'can',
  'will',
  'just',
  'like',
  'what',
  'when',
  'http',
  'https',
  'okk',
  'ok',
  'yes',
  'no',
  'ta',
  'xx',
  'ssw0rd',
  'password',
])

const FRIENDLY_DOMAIN_MAP: Array<[string, string, string]> = [
  ['amap.com', '📍', '高德地图 · 一起去过的地方'],
  ['map.baidu.com', '📍', '百度地图 · 标记的去处'],
  ['map.qq.com', '📍', '腾讯地图 · 标记的去处'],
  ['mp.weixin.qq.com', '📖', '公众号好文'],
  ['music.163.com', '🎵', '网易云音乐 · 一起听的歌'],
  ['y.qq.com', '🎵', 'QQ 音乐 · 一起听的歌'],
  ['bilibili.com', '📺', 'B站视频'],
  ['b23.tv', '📺', 'B站视频'],
  ['xiaohongshu.com', '📕', '小红书种草笔记'],
  ['xhslink.com', '📕', '小红书种草笔记'],
  ['dianping.com', '🍜', '大众点评 · 美食探店'],
  ['meituan.com', '🍜', '美团 · 美食与生活'],
  ['douyin.com', '🎬', '抖音日常'],
  ['taobao.com', '🛍', '淘宝好物'],
  ['tb.cn', '🛍', '淘宝好物'],
  ['tmall.com', '🛍', '天猫好物'],
  ['jd.com', '🛍', '京东好物'],
  ['pinduoduo.com', '🛍', '拼多多好物'],
  ['zhihu.com', '💡', '知乎长文'],
  ['weibo.com', '📰', '微博日常'],
  ['douban.com', '🎞', '豆瓣书影音'],
  ['github.com', '💻', 'GitHub 项目'],
  ['xiaoyuzhoufm.com', '🎙', '小宇宙播客'],
  ['youtube.com', '▶️', 'YouTube 视频'],
  ['youtu.be', '▶️', 'YouTube 视频'],
]

function detectImageMime(buf: Buffer): string {
  if (buf.length >= 4 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) return 'image/png'
  if (buf.length >= 3 && buf[0] === 0x47 && buf[1] === 0x49 && buf[2] === 0x46) return 'image/gif'
  if (
    buf.length >= 12 &&
    buf.subarray(0, 4).toString('ascii') === 'RIFF' &&
    buf.subarray(8, 12).toString('ascii') === 'WEBP'
  ) {
    return 'image/webp'
  }
  return 'image/jpeg'
}

function typeLabelZh(type: number): string {
  const map: Record<number, string> = {
    [MessageType.TEXT]: '文本',
    [MessageType.IMAGE]: '图片',
    [MessageType.VOICE]: '语音',
    [MessageType.VIDEO]: '视频',
    [MessageType.FILE]: '文件',
    [MessageType.EMOJI]: '表情',
    [MessageType.LINK]: '链接',
    [MessageType.LOCATION]: '位置',
    [MessageType.RED_PACKET]: '红包',
    [MessageType.TRANSFER]: '转账',
    [MessageType.POKE]: '拍一拍',
    [MessageType.CALL]: '音视频通话',
    [MessageType.SHARE]: '分享',
    [MessageType.REPLY]: '引用回复',
    [MessageType.FORWARD]: '合并转发',
    [MessageType.CONTACT]: '名片',
    [MessageType.SYSTEM]: '系统消息',
    [MessageType.RECALL]: '撤回',
  }
  return map[type] ?? messageTypeToString(type)
}

/**
 * Strip embedded quoted reference suffix (`「sender: quoted text」`) from REPLY messages
 * so reply messages are never double-counted or misattributed.
 */
export function stripReplyQuoteSuffix(content: string): string {
  const idx = content.indexOf('「')
  if (idx > 0 && content.includes('」', idx)) {
    return content.slice(0, idx).trim()
  }
  return content.trim()
}

function computeScopeLabel(
  startTs: number,
  endTs: number,
  fullRange: { start: number; end: number } | null,
  tz: string,
  hasExplicitFilter: boolean
): string {
  if (!startTs || !endTs || endTs < startTs) return '全量时光'
  const startDate = formatZonedDate(startTs, tz)
  const endDate = formatZonedDate(endTs, tz)
  const sy = startDate.slice(0, 4)
  const ey = endDate.slice(0, 4)
  if (sy === ey && startDate.endsWith('-01-01') && (endDate.endsWith('-12-31') || !hasExplicitFilter)) {
    return `${sy} 年度`
  }
  const spanDays = Math.max(1, zonedDayNumber(endTs, tz) - zonedDayNumber(startTs, tz) + 1)
  if (!hasExplicitFilter && fullRange && startTs <= fullRange.start + 86400 && endTs >= fullRange.end - 86400) {
    if (spanDays >= 330 && spanDays <= 380) return '一周年时光'
    return '全量时光'
  }
  if (spanDays >= 350 && spanDays <= 380) return '近一年时光'
  if (spanDays >= 710 && spanDays <= 750) return '近两年时光'
  if (spanDays >= 1800 && spanDays <= 1850) return '近五年时光'
  if (sy === ey) return `${sy} 时光`
  return '精选时光'
}

function computeLongestStreak(sortedDates: string[]): { days: number; range: string } {
  if (sortedDates.length === 0) return { days: 0, range: '-' }
  let best = 1
  let cur = 1
  let bestStart = sortedDates[0]
  let bestEnd = sortedDates[0]
  let curStart = sortedDates[0]

  for (let i = 1; i < sortedDates.length; i++) {
    const prevMs = Date.parse(`${sortedDates[i - 1]}T00:00:00Z`)
    const curMs = Date.parse(`${sortedDates[i]}T00:00:00Z`)
    const diff = Math.round((curMs - prevMs) / 86_400_000)
    if (diff === 1) {
      cur++
      if (cur > best) {
        best = cur
        bestStart = curStart
        bestEnd = sortedDates[i]
      }
    } else if (diff > 1) {
      cur = 1
      curStart = sortedDates[i]
    }
  }

  const fmt = (d: string) => `${d.slice(5, 7)}/${d.slice(8, 10)}`
  return { days: best, range: `${fmt(bestStart)} - ${fmt(bestEnd)}` }
}

function buildFriendlySharePlaces(
  topDomains: Array<{ domain: string; count: number }>
): Array<{ icon: string; label: string; count: number }> {
  const grouped = new Map<string, { icon: string; label: string; count: number }>()
  for (const item of topDomains) {
    const dom = item.domain.toLowerCase()
    for (const [suffix, icon, label] of FRIENDLY_DOMAIN_MAP) {
      if (dom === suffix || dom.endsWith(`.${suffix}`)) {
        const key = `${icon}|${label}`
        const cur = grouped.get(key)
        if (cur) cur.count += item.count
        else grouped.set(key, { icon, label, count: item.count })
        break
      }
    }
  }
  return [...grouped.values()].sort((a, b) => b.count - a.count).slice(0, 4)
}

function derivePosStyle(p: Record<string, number>): [string, string] {
  const tot = Math.max(
    1,
    Object.values(p).reduce((a, b) => a + b, 0)
  )
  if ((p.verb ?? 0) / tot >= 0.34) return ['行动派', '动词占比高，爱聊做什么、去哪儿']
  if ((p.noun ?? 0) / tot >= 0.44) return ['叙事派', '名词丰富，爱分享生活里的大小事']
  if ((p.modal ?? 0) / tot >= 0.34) return ['亲和派', '语气词柔软，说话带着暖意']
  if ((p.adj ?? 0) / tot >= 0.22) return ['细腻派', '爱描绘感受与心情细节']
  return ['均衡派', '叙事、情绪与互动自然均衡']
}

function derivePunctLabel(pc: Map<string, number>, totalT: number): string {
  const noP = pc.get('无标点') ?? 0
  if (totalT > 0 && noP / totalT >= 0.58) return '意识流型'
  if ((pc.get('！') ?? 0) > (pc.get('？') ?? 0) && (pc.get('！') ?? 0) >= Math.max(3, totalT * 0.08)) {
    return '热忱直率型'
  }
  if ((pc.get('～') ?? 0) >= Math.max(3, totalT * 0.04)) return '温柔拖尾型'
  if ((pc.get('？') ?? 0) >= Math.max(3, totalT * 0.1)) return '好奇倾听型'
  if ((pc.get('…') ?? 0) >= Math.max(3, totalT * 0.05)) return '留白轻语型'
  return '规范克制型'
}

function packPunctDist(pc: Map<string, number>): Array<{ name: string; count: number }> {
  const order = ['无标点', '？', '！', '～', '…', '。', '，']
  return order.filter((k) => (pc.get(k) ?? 0) > 0).map((name) => ({ name, count: pc.get(name) ?? 0 }))
}

function pctile(sorted: number[], q: number): number {
  if (sorted.length === 0) return 0
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.round((sorted.length - 1) * q)))
  return sorted[idx]
}

export async function fetchAvatarDataUri(
  sidecar: WeChatSidecarManager,
  platformId: string,
  avatars?: WeChatAvatarResolver
): Promise<string | null> {
  if (!platformId) return null
  try {
    if (avatars) {
      const resolved = await avatars.resolve(platformId)
      if (!resolved || resolved.body.length < 32 || resolved.body.length > 180_000) return null
      const mime = resolved.contentType.startsWith('image/') ? resolved.contentType : detectImageMime(resolved.body)
      return `data:${mime};base64,${resolved.body.toString('base64')}`
    }
    const resp = await sidecar.requestRaw('GET', `/api/avatar/${encodeURIComponent(platformId)}`, {
      timeoutMs: 8000,
    })
    if (resp.status !== 200 || resp.body.length < 32 || resp.body.length > 180_000) return null
    const mime = detectImageMime(resp.body)
    return `data:${mime};base64,${resp.body.toString('base64')}`
  } catch {
    return null
  }
}

async function fetchEmojiSprites(
  sidecar: WeChatSidecarManager,
  emojiNames: string[]
): Promise<{ sprites: Record<string, string>; validSet: Set<string> }> {
  const sprites: Record<string, string> = {}
  const validSet = new Set<string>()
  if (emojiNames.length === 0) return { sprites, validSet }
  try {
    const mapResp = (await sidecar.requestJson('GET', '/api/wechat-emoji/map', { timeoutMs: 4000 })) as {
      available?: boolean
      tokens?: Record<string, string>
    }
    if (!mapResp?.available || !mapResp.tokens) return { sprites, validSet }
    const tokens = mapResp.tokens
    for (const k of Object.keys(tokens)) {
      validSet.add(k.replace(/^\[|\]$/g, '').toLowerCase())
    }
    const resolveFile = (name: string): string | undefined => {
      const bare = name.replace(/^\[|\]$/g, '').trim()
      if (!bare) return undefined
      return tokens[bare] || tokens[bare.toLowerCase()] || tokens[`[${bare}]`] || tokens[`[${bare.toLowerCase()}]`]
    }
    const seen = new Set<string>()
    const picked: string[] = []
    for (const rawName of emojiNames) {
      const bare = rawName.replace(/^\[|\]$/g, '').trim()
      if (!bare) continue
      const low = bare.toLowerCase()
      if (seen.has(low) || !resolveFile(bare)) continue
      seen.add(low)
      picked.push(bare)
      if (picked.length >= 16) break
    }
    // Fetch sprites sequentially in small batches so single-threaded Python Sidecar never drops sockets
    for (const name of picked) {
      const file = resolveFile(name)
      if (!file) continue
      try {
        const resp = await sidecar.requestRaw('GET', `/api/wechat-emoji/${encodeURIComponent(file)}`, {
          timeoutMs: 8000,
        })
        if (resp.status === 200 && resp.body.length > 32 && resp.body.length <= 64_000) {
          const mime = resp.headers['content-type']?.startsWith('image/')
            ? resp.headers['content-type'].split(';')[0]
            : detectImageMime(resp.body)
          sprites[name.toLowerCase()] = `data:${mime};base64,${resp.body.toString('base64')}`
        }
      } catch {
        /* ignore single sprite miss */
      }
    }
  } catch {
    /* sidecar offline or emoji map unavailable */
  }
  return { sprites, validSet }
}

export async function buildSameSourceRecap(
  dbManager: DatabaseManager,
  store: WeChatBridgeStore,
  sidecar: WeChatSidecarManager,
  options: BuildRecapOptions,
  avatars?: WeChatAvatarResolver
): Promise<RecapPayload> {
  const prevTz = getActiveTimezone()
  const tz = normalizeTimezone(options.timezone || (prevTz && prevTz !== 'system' ? prevTz : 'Asia/Shanghai'))
  setActiveTimezone(tz)

  try {
    const db = dbManager.openReadonly(options.sessionId)
    if (!db) {
      throw new Error(`Session database not found: ${options.sessionId}`)
    }
    const meta = getSessionMeta(db)
    if (!meta) {
      throw new Error(`Session metadata not found: ${options.sessionId}`)
    }

    const filter: TimeFilter | undefined =
      options.startTs !== undefined || options.endTs !== undefined
        ? {
            ...(options.startTs !== undefined ? { startTs: options.startTs } : {}),
            ...(options.endTs !== undefined ? { endTs: options.endTs } : {}),
          }
        : undefined

    const fullRange = getTimeRange(db)
    const memberActivity = getMemberActivity(db, filter)
    const timeDist = getTimeDistribution(db, filter)
    const dailyActivity = getDailyActivity(db, filter)
    const messageTypes = getMessageTypeStats(db, filter)
    const textStats = getTextStats(db, filter)
    const journey = getJourneyStats(db, filter)

    const totalMessages = memberActivity.reduce((sum, item) => sum + item.messageCount, 0)
    const periodStartTs = options.startTs ?? journey.range?.firstMessageTs ?? fullRange?.start ?? 0
    const periodEndTs = options.endTs ?? journey.range?.lastMessageTs ?? fullRange?.end ?? 0
    const activeDays = dailyActivity.length
    const spanDays =
      periodStartTs > 0 && periodEndTs >= periodStartTs
        ? Math.max(activeDays, zonedDayNumber(periodEndTs, tz) - zonedDayNumber(periodStartTs, tz) + 1)
        : 0

    // Resolve self & partner members
    const link = store.getSessionLink(options.sessionId)
    const ownerPlatformId = meta.ownerId || link?.ownerPlatformId || ''
    const selfMember =
      memberActivity.find((m) => ownerPlatformId && m.platformId === ownerPlatformId) ??
      memberActivity.find((m) => m.name === '我') ??
      memberActivity[0]
    const partnerMember =
      memberActivity.find((m) => m.platformId !== selfMember?.platformId) ?? memberActivity[1] ?? memberActivity[0]

    const displaySelfName = options.selfName?.trim() || selfMember?.name || '我'
    const displayPartnerName = options.peerName?.trim() || partnerMember?.name || meta.name

    // Fetch real WeChat avatars via thread-safe resolver
    const avatarCache = new Map<string, string | null>()
    const topMembers = memberActivity.slice(0, 10)
    if (options.includeAvatars !== false) {
      const candidateIds = new Set<string>()
      if (selfMember?.platformId) candidateIds.add(selfMember.platformId)
      if (partnerMember?.platformId) candidateIds.add(partnerMember.platformId)
      for (const m of topMembers.slice(0, 6)) {
        if (m.platformId) candidateIds.add(m.platformId)
      }
      await Promise.all(
        [...candidateIds].map(async (pid) => {
          avatarCache.set(pid, await fetchAvatarDataUri(sidecar, pid, avatars))
        })
      )
    }

    // Conversation-wide streak (100% parity with ChatLab Overview card)
    const convStreak = computeLongestStreak(dailyActivity.map((d) => d.date))

    // Complete 7-Tab single-pass calculation directly from ChatLab SQLite
    const computed = computeAllSevenTabsMetrics(db, filter, tz, {
      selfMemberId: selfMember?.memberId ?? -1,
      selfPlatformId: selfMember?.platformId || ownerPlatformId || '',
      displaySelfName,
      displayPartnerName,
      isGroup: meta.type === 'group',
      dailyActivity,
      messageTypes,
      totalMessages,
    })

    // Fetch compact inline WeChat emoji sprites via sidecar (top emojis + inline catchphrase emojis)
    const candidateEmojiNames: string[] = computed.topEmojis.map((e) => e.name)
    for (const item of [...computed.catchphrasesSelf, ...computed.catchphrasesOther, ...computed.catchphrasesAll]) {
      RE_EMOJI_TOKEN.lastIndex = 0
      let m: RegExpExecArray | null
      while ((m = RE_EMOJI_TOKEN.exec(item.text)) !== null) {
        if (m[1]) candidateEmojiNames.push(m[1].trim())
      }
    }
    const { sprites: emojiSprites, validSet: validEmojiSet } = await fetchEmojiSprites(sidecar, candidateEmojiNames)
    const filteredTopEmojis =
      validEmojiSet.size > 0
        ? computed.topEmojis.filter((e) => validEmojiSet.has(e.name.toLowerCase())).slice(0, 8)
        : computed.topEmojis.slice(0, 8)

    const periodLabel =
      periodStartTs > 0 && periodEndTs > 0
        ? `${formatZonedDate(periodStartTs, tz)} ~ ${formatZonedDate(periodEndTs, tz)}`
        : '全部时间'
    const scopeLabel = computeScopeLabel(periodStartTs, periodEndTs, fullRange, tz, Boolean(filter))

    // Peak stats
    let peakDay: { date: string; count: number } | null = null
    for (const d of dailyActivity) {
      if (!peakDay || d.messageCount > peakDay.count) {
        peakDay = { date: d.date, count: d.messageCount }
      }
    }
    let peakHour: { hour: number; count: number } | null = null
    for (let h = 0; h < 24; h++) {
      const cnt = computed.hourlyCounts[h] ?? 0
      if (!peakHour || cnt > peakHour.count) {
        peakHour = { hour: h, count: cnt }
      }
    }

    const toShare = (count: number) => (totalMessages > 0 ? Math.round((count / totalMessages) * 1000) / 10 : 0)

    return {
      schemaVersion: 3,
      generatedAt: Math.floor(Date.now() / 1000),
      timezone: tz,
      session: {
        sessionId: options.sessionId,
        name: meta.name,
        chatType: meta.type === 'group' ? 'group' : 'private',
        platform: meta.platform,
        periodStartTs,
        periodEndTs,
        periodLabel,
        scopeLabel,
      },
      participants: {
        self: {
          name: displaySelfName,
          platformId: selfMember?.platformId || ownerPlatformId || 'self',
          avatarDataUri: selfMember ? (avatarCache.get(selfMember.platformId) ?? null) : null,
          messageCount: computed.sentCount || selfMember?.messageCount || 0,
          share: toShare(computed.sentCount || selfMember?.messageCount || 0),
        },
        partner: {
          name: displayPartnerName,
          platformId: partnerMember?.platformId || link?.talker || 'partner',
          avatarDataUri: partnerMember ? (avatarCache.get(partnerMember.platformId) ?? null) : null,
          messageCount: computed.receivedCount || partnerMember?.messageCount || 0,
          share: toShare(computed.receivedCount || partnerMember?.messageCount || 0),
        },
        members: topMembers.map((m) => ({
          name: m.platformId === selfMember?.platformId ? displaySelfName : m.name,
          platformId: m.platformId,
          avatarDataUri: avatarCache.get(m.platformId) ?? null,
          messageCount: m.messageCount,
          share: toShare(m.messageCount),
        })),
      },
      metrics: {
        totalMessages,
        activeDays,
        spanDays,
        avgMessagesPerActiveDay: activeDays > 0 ? Math.round((totalMessages / activeDays) * 10) / 10 : 0,
        textCount: textStats.textCount,
        avgTextLength: textStats.avgLength,
        maxTextLength: computed.longestMessageChars || textStats.maxLength,
        longestStreakDays: convStreak.days,
        longestStreakRange: convStreak.range,
        peakDay,
        peakHour,
        peakMonth: journey.peakMonth ? { month: journey.peakMonth.month, count: journey.peakMonth.messageCount } : null,
        lateNightMessages: computed.lateNightCount,
        longestSilenceDays: Math.round((computed.longestSilenceHours / 24) * 10) / 10,
        avgResponseSecondsSelf: computed.avgReplySelf,
        avgResponseSecondsPartner: computed.avgReplyOther,
        initiateRatioSelf:
          computed.initiatorSelf + computed.initiatorOther > 0
            ? Math.round((computed.initiatorSelf / (computed.initiatorSelf + computed.initiatorOther)) * 1000) / 10
            : null,
        totalChars: computed.totalChars,
        sentChars: computed.sentChars,
        receivedChars: computed.receivedChars,
        avgLenSelf: computed.avgLenSelf,
        avgLenOther: computed.avgLenOther,
        workdayCount: computed.workdayCount,
        weekendCount: computed.weekendCount,
        weekendRatio: computed.weekendRatio,
        morningCount: computed.morningCount,
        afternoonCount: computed.afternoonCount,
        eveningCount: computed.eveningCount,
        lateNightRatio: computed.lateNightRatio,
        initiatorSelf: computed.initiatorSelf,
        initiatorOther: computed.initiatorOther,
        avgReplySeconds: computed.avgReplySeconds,
        medianReplySeconds: computed.medianReplySeconds,
        replyP90Seconds: computed.replyP90Seconds,
        fastReplyRate: computed.fastReplyRate,
        syncScore: computed.syncScore,
        replyBuckets: computed.replyBuckets,
        laughSelf: computed.laughSelf,
        laughOther: computed.laughOther,
        goodMorningCount: computed.goodMorningCount,
        goodNightCount: computed.goodNightCount,
        earliestMornDate: computed.earliestMornDate,
        earliestMornTime: computed.earliestMornTime,
        latestNightDate: computed.latestNightDate,
        latestNightTime: computed.latestNightTime,
        maxBurstCount: computed.maxBurstCount,
        maxBurstDate: computed.maxBurstDate,
        maxBurstWho: computed.maxBurstWho,
        maxBurstStart: computed.maxBurstStart,
        maxBurstEnd: computed.maxBurstEnd,
        maxBurstMinutes: computed.maxBurstMinutes,
        longestMessageDate: computed.longestMessageDate,
        longestSilenceHours: computed.longestSilenceHours,
        busiestWeekday: computed.busiestWeekday,
        topDays: computed.topDays,
        seasons: computed.seasons,
        milestones: computed.milestones,
        typeCounts: computed.typeCounts,
        mediaSummary: computed.mediaSummary,
        topDomains: computed.topDomains,
        sharePlaces: computed.sharePlaces,
        topFileExts: computed.topFileExts,
      },
      charts: {
        hourly: computed.hourlyCounts.map((messageCount, hour) => ({ hour, messageCount })),
        hourlySelf: computed.hourlySelf,
        hourlyOther: computed.hourlyOther,
        weekday: computed.weekdayCounts.map((messageCount, i) => ({ weekday: i + 1, messageCount })),
        heatmap: timeDist.heatmap,
        monthly: journey.months.map((m) => ({
          month: m.month,
          messageCount: m.messageCount,
          activeDays: m.activeDays,
        })),
        monthlySelf: computed.monthlySelf,
        monthlyOther: computed.monthlyOther,
        daily: dailyActivity,
        messageTypes: messageTypes.map((mt) => ({
          type: mt.type,
          label: typeLabelZh(mt.type),
          count: mt.count,
        })),
        topWords: computed.topWords,
        topWordsSelf: computed.topWordsSelf,
        topWordsOther: computed.topWordsOther,
        sharedWords: computed.sharedWords,
      },
      extended: {
        topEmojis: filteredTopEmojis,
        emojiSprites,
        posSelf: computed.posSelf,
        posOther: computed.posOther,
        posAll: computed.posAll,
        topModals: computed.topModals,
        catchphrasesSelf: computed.catchphrasesSelf,
        catchphrasesOther: computed.catchphrasesOther,
        catchphrasesAll: computed.catchphrasesAll,
        hotRepeats: computed.hotRepeats,
        persona: { punct_style: computed.punctStyle },
        topSenders: computed.topSenders,
        memberProfiles: computed.memberProfiles,
        relationExt: computed.relationExt,
        journeyExt: computed.journeyExt,
        textDepth: computed.textDepth,
        timeExt: computed.timeExt,
        topicExt: computed.topicExt,
        langExt: computed.langExt,
      },
      ai: options.aiInsights ?? null,
    }
  } finally {
    setActiveTimezone(prevTz)
  }
}

interface SevenTabCtx {
  selfMemberId: number
  selfPlatformId: string
  displaySelfName: string
  displayPartnerName: string
  isGroup: boolean
  dailyActivity: Array<{ date: string; messageCount: number }>
  messageTypes: Array<{ type: number; count: number }>
  totalMessages: number
}

function computeAllSevenTabsMetrics(
  db: NonNullable<ReturnType<DatabaseManager['openReadonly']>>,
  filter: TimeFilter | undefined,
  tz: string,
  ctx: SevenTabCtx
) {
  const conds: string[] = ["COALESCE(m.account_name, '') != '系统消息'", 'msg.ts > 0']
  const params: unknown[] = []
  if (filter?.startTs !== undefined) {
    conds.push('msg.ts >= ?')
    params.push(filter.startTs)
  }
  if (filter?.endTs !== undefined) {
    conds.push('msg.ts <= ?')
    params.push(filter.endTs)
  }

  const rows = db
    .prepare(
      `SELECT msg.ts, msg.type, msg.content, msg.sender_id,
              m.platform_id as sender_platform_id,
              COALESCE(m.group_nickname, m.account_name, m.platform_id) as sender_name
       FROM message msg
       JOIN member m ON msg.sender_id = m.id
       WHERE ${conds.join(' AND ')}
       ORDER BY msg.ts ASC, msg.id ASC`
    )
    .all(...params) as Array<{
    ts: number
    type: number
    content: string | null
    sender_id: number
    sender_platform_id: string
    sender_name: string
  }>

  const validRows = rows.filter((r) => r.type !== MessageType.SYSTEM)

  // Fast zoned calendar formatter (caches date string per epoch day bucket? Intl parts is fast enough for 70k rows ~250ms)
  const partsFmt = new Intl.DateTimeFormat('en-CA', {
    ...(tz !== 'system' ? { timeZone: tz } : {}),
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    weekday: 'short',
    hour12: false,
  })
  const wkMap: Record<string, number> = { Mon: 0, Tue: 1, Wed: 2, Thu: 3, Fri: 4, Sat: 5, Sun: 6 }
  const parseZoned = (ts: number) => {
    const parts = partsFmt.formatToParts(new Date(ts * 1000))
    let y = '1970'
    let mo = '01'
    let d = '01'
    let hr = 0
    let mn = 0
    let wd = 0
    for (const p of parts) {
      if (p.type === 'year') y = p.value
      else if (p.type === 'month') mo = p.value
      else if (p.type === 'day') d = p.value
      else if (p.type === 'hour') hr = Number(p.value) % 24
      else if (p.type === 'minute') mn = Number(p.value)
      else if (p.type === 'weekday') wd = wkMap[p.value] ?? 0
    }
    return {
      year: Number(y),
      ym: `${y}-${mo}`,
      date: `${y}-${mo}-${d}`,
      hm: `${String(hr).padStart(2, '0')}:${String(mn).padStart(2, '0')}`,
      hour: hr,
      minute: mn,
      weekday: wd, // Mon=0..Sun=6
    }
  }

  let sentCount = 0
  let receivedCount = 0
  let sentChars = 0
  let receivedChars = 0
  let sentTextCnt = 0
  let receivedTextCnt = 0
  let lateNightCount = 0
  let morningCount = 0
  let afternoonCount = 0
  let eveningCount = 0
  let weekendCount = 0
  let initiatorSelf = 0
  let initiatorOther = 0
  let laughSelf = 0
  let laughOther = 0
  let goodMorningCount = 0
  let goodNightCount = 0
  let longestMessageChars = 0
  let longestMessageDate = ''
  let earliestMornScore = 9999
  let earliestMornDate = ''
  let earliestMornTime = ''
  let latestNightScore = -1
  let latestNightDate = ''
  let latestNightTime = ''
  let maxBurstCount = 0
  let maxBurstIsSelf = true
  let maxBurstDate = ''
  let maxBurstStart = ''
  let maxBurstEnd = ''
  let maxBurstMinutes = 0
  let curBurstCount = 0
  let curBurstIsSelf: boolean | null = null
  let curBurstStartTs = 0
  let curBurstLastTs = 0

  const hourlyCounts = new Array<number>(24).fill(0)
  const hourlySelf = new Array<number>(24).fill(0)
  const hourlyOther = new Array<number>(24).fill(0)
  const weekdayCounts = new Array<number>(7).fill(0)
  const weekdayHourMatrix: number[][] = Array.from({ length: 7 }, () => new Array<number>(24).fill(0))
  const monthlyCounts = new Map<string, number>()
  const monthlySelf = new Map<string, number>()
  const monthlyOther = new Map<string, number>()
  const replyBuckets: Record<string, number> = {
    '<1分钟': 0,
    '1-5分钟': 0,
    '5-30分钟': 0,
    '30-180分钟': 0,
    '>3小时': 0,
  }
  const replyDeltas: number[] = []

  // 30-min conversation & journey tracking
  let totalConvs = 0
  let convInitSelf = 0
  let convInitOther = 0
  let enderSelf = 0
  let enderOther = 0
  let iceSelf = 0
  let iceOther = 0
  let followupSelf = 0
  let followupOther = 0
  const replySelfList: number[] = []
  const replyOtherList: number[] = []
  const mConvs = new Map<string, number>()
  const mInitSelf = new Map<string, number>()
  const mReopens = new Map<string, number>()
  const mReplies = new Map<string, number[]>()
  const mDays = new Map<string, Set<string>>()
  const yCounts = new Map<number, number>()
  const yDays = new Map<number, Set<string>>()
  const yMonths = new Map<number, Set<string>>()
  const yMonthCounts = new Map<number, Map<string, number>>()

  let longestChatSec = 0
  let longestChatCnt = 0
  let longestChatDate = ''
  let longestSilSec = 0
  let silStartDate = ''
  let silEndDate = ''
  let silBreaker = ''

  // Type / text depth / domain / file ext / emoji / language / catchphrases
  const typeCountsMap = new Map<string, number>()
  const textLens: number[] = []
  const lenHist25 = new Array<number>(25).fill(0)
  const lenBucketsMap: Record<string, number> = {
    '1-5': 0,
    '6-10': 0,
    '11-15': 0,
    '16-20': 0,
    '21-30': 0,
    '31-50': 0,
    '51-100': 0,
    '100+': 0,
  }
  let shortCount = 0
  let essayCount = 0

  const posSelf: Record<string, number> = { noun: 0, verb: 0, adj: 0, adverb: 0, modal: 0 }
  const posOther: Record<string, number> = { noun: 0, verb: 0, adj: 0, adverb: 0, modal: 0 }
  const posAll: Record<string, number> = { noun: 0, verb: 0, adj: 0, adverb: 0, modal: 0 }
  const modalsAll = new Map<string, number>()
  const modalsSelf = new Map<string, number>()
  const modalsOther = new Map<string, number>()
  const punctSelf = new Map<string, number>()
  const punctOther = new Map<string, number>()
  let punctQ = 0
  let punctEx = 0
  let punctTilde = 0
  let punctEll = 0
  let textSelfTotal = 0
  let textOtherTotal = 0

  const cpSelf = new Map<string, number>()
  const cpOther = new Map<string, number>()
  const cpAll = new Map<string, number>()
  const repeatCounter = new Map<string, number>()
  const emojiCounter = new Map<string, number>()
  const domainCounter = new Map<string, number>()
  const extCounter = new Map<string, number>()

  // Group member profiling
  const senderCounter = new Map<
    string,
    { name: string; count: number; chars: number; textCnt: number; night: number; days: Set<string> }
  >()

  const milestoneTargets = new Set([1, 100, 500, 1000, 5000, 10000, 20000, 50000, 100000])
  const milestones: Array<{ count: number; date: string; type: string }> = []

  // Full 100% jieba segmentation (Rust @node-rs/jieba processes 70k rows in <1s)
  const nlp = createJiebaNlpProvider()
  const wordAll = new Map<string, number>()
  const wordSelf = new Map<string, number>()
  const wordOther = new Map<string, number>()
  let tokAllCnt = 0
  let tokSelfCnt = 0
  let tokOtherCnt = 0
  const tokAllSet = new Set<string>()
  const tokSelfSet = new Set<string>()
  const tokOtherSet = new Set<string>()

  const inc = (m: Map<string, number>, k: string, by = 1) => m.set(k, (m.get(k) ?? 0) + by)

  let prev4hTs = 0
  let prev4hIsSelf: boolean | null = null
  let prev30Ts = 0
  let prev30IsSelf = false
  let curConvStartTs = 0
  let curConvCnt = 0

  for (let i = 0; i < validRows.length; i++) {
    const r = validRows[i]
    const isSelf =
      r.sender_id === ctx.selfMemberId || (Boolean(ctx.selfPlatformId) && r.sender_platform_id === ctx.selfPlatformId)
    const z = parseZoned(r.ts)
    const tLabel = typeLabelZh(r.type)

    inc(typeCountsMap, tLabel)
    hourlyCounts[z.hour]++
    weekdayCounts[z.weekday]++
    weekdayHourMatrix[z.weekday][z.hour]++
    inc(monthlyCounts, z.ym)
    if (z.weekday >= 5) weekendCount++
    if (z.hour < 6) lateNightCount++
    else if (z.hour < 12) morningCount++
    else if (z.hour < 18) afternoonCount++
    else eveningCount++

    if (isSelf) {
      sentCount++
      hourlySelf[z.hour]++
      inc(monthlySelf, z.ym)
    } else {
      receivedCount++
      hourlyOther[z.hour]++
      inc(monthlyOther, z.ym)
    }

    if (milestoneTargets.has(i + 1)) {
      milestones.push({ count: i + 1, date: z.date, type: tLabel })
    }

    // Track year/month active days
    let md = mDays.get(z.ym)
    if (!md) {
      md = new Set()
      mDays.set(z.ym, md)
    }
    md.add(z.date)
    yCounts.set(z.year, (yCounts.get(z.year) ?? 0) + 1)
    let yd = yDays.get(z.year)
    if (!yd) {
      yd = new Set()
      yDays.set(z.year, yd)
    }
    yd.add(z.date)
    let ymSet = yMonths.get(z.year)
    if (!ymSet) {
      ymSet = new Set()
      yMonths.set(z.year, ymSet)
    }
    ymSet.add(z.ym)
    let ymc = yMonthCounts.get(z.year)
    if (!ymc) {
      ymc = new Map()
      yMonthCounts.set(z.year, ymc)
    }
    inc(ymc, z.ym)

    // Group sender profile
    if (ctx.isGroup && r.type !== MessageType.RECALL && r.type !== MessageType.POKE) {
      const sk = r.sender_platform_id || r.sender_name || 'unknown'
      let sp = senderCounter.get(sk)
      if (!sp) {
        sp = {
          name: isSelf ? ctx.displaySelfName : r.sender_name,
          count: 0,
          chars: 0,
          textCnt: 0,
          night: 0,
          days: new Set(),
        }
        senderCounter.set(sk, sp)
      }
      sp.count++
      sp.days.add(z.date)
      if (z.hour < 6) sp.night++
    }

    // 4-hour conversation initiation & reply buckets (matching analytics.py)
    if (prev4hIsSelf === null || r.ts - prev4hTs >= CONVERSATION_GAP_4H) {
      if (isSelf) initiatorSelf++
      else initiatorOther++
    } else if (prev4hIsSelf !== isSelf) {
      const delta = r.ts - prev4hTs
      if (delta > 0 && delta <= 12 * 3600) {
        replyDeltas.push(delta)
        if (delta < 60) replyBuckets['<1分钟']++
        else if (delta < 300) replyBuckets['1-5分钟']++
        else if (delta < 1800) replyBuckets['5-30分钟']++
        else if (delta < 10800) replyBuckets['30-180分钟']++
        else replyBuckets['>3小时']++
      }
    }
    prev4hTs = r.ts
    prev4hIsSelf = isSelf

    // 30-min session segmentation (matching ChatLab Relationship & Journey tabs)
    if (i === 0) {
      totalConvs = 1
      curConvStartTs = r.ts
      curConvCnt = 1
      inc(mConvs, z.ym)
      if (isSelf) {
        convInitSelf++
        inc(mInitSelf, z.ym)
      } else {
        convInitOther++
      }
    } else {
      const gap = r.ts - prev30Ts
      if (gap >= CONVERSATION_GAP_30M) {
        if (prev30IsSelf) enderSelf++
        else enderOther++
        const dur = Math.max(0, prev30Ts - curConvStartTs)
        if (dur > longestChatSec || (dur === longestChatSec && curConvCnt > longestChatCnt)) {
          longestChatSec = dur
          longestChatCnt = curConvCnt
          longestChatDate = parseZoned(curConvStartTs).date
        }
        if (gap > longestSilSec) {
          longestSilSec = gap
          silStartDate = parseZoned(prev30Ts).date
          silEndDate = z.date
          silBreaker = isSelf ? ctx.displaySelfName : ctx.displayPartnerName
        }
        if (gap >= 86_400) {
          if (isSelf) iceSelf++
          else iceOther++
          inc(mReopens, z.ym)
        }
        totalConvs++
        inc(mConvs, z.ym)
        if (isSelf) {
          convInitSelf++
          inc(mInitSelf, z.ym)
        } else {
          convInitOther++
        }
        curConvStartTs = r.ts
        curConvCnt = 1
      } else {
        curConvCnt++
        if (isSelf !== prev30IsSelf) {
          if (gap > 0 && gap <= 6 * 3600) {
            if (isSelf) replySelfList.push(gap)
            else replyOtherList.push(gap)
            let arr = mReplies.get(z.ym)
            if (!arr) {
              arr = []
              mReplies.set(z.ym, arr)
            }
            arr.push(gap)
          }
        } else if (gap >= 15 && gap <= 300) {
          if (isSelf) followupSelf++
          else followupOther++
        }
      }
    }
    prev30Ts = r.ts
    prev30IsSelf = isSelf

    // Earliest morning (05:00-08:59), latest night (00:00-04:59), and 5-min burst
    if (r.type !== MessageType.RECALL && r.type !== MessageType.POKE) {
      if (z.hour >= 0 && z.hour < 5) {
        const sc = z.hour * 60 + z.minute
        if (sc > latestNightScore) {
          latestNightScore = sc
          latestNightDate = z.date
          latestNightTime = z.hm
        }
      } else if (z.hour >= 5 && z.hour < 9) {
        const sc = z.hour * 60 + z.minute
        if (sc < earliestMornScore) {
          earliestMornScore = sc
          earliestMornDate = z.date
          earliestMornTime = z.hm
        }
      }

      const bGap = r.ts - curBurstLastTs
      if (curBurstIsSelf === isSelf && bGap >= 0 && bGap <= 300) {
        curBurstCount++
      } else {
        curBurstIsSelf = isSelf
        curBurstCount = 1
        curBurstStartTs = r.ts
      }
      curBurstLastTs = r.ts
      if (curBurstCount > maxBurstCount) {
        maxBurstCount = curBurstCount
        maxBurstIsSelf = isSelf
        const sz = parseZoned(curBurstStartTs)
        maxBurstDate = sz.date
        maxBurstStart = sz.hm
        maxBurstEnd = z.hm
        maxBurstMinutes = Math.max(1, Math.round((r.ts - curBurstStartTs) / 60))
      }
    }

    const rawContent = (r.content || '').trim()
    // Extract domains from links / text URLs
    if (
      (r.type === MessageType.LINK || r.type === MessageType.SHARE || r.type === MessageType.TEXT) &&
      rawContent.includes('http')
    ) {
      RE_URL.lastIndex = 0
      let um: RegExpExecArray | null
      while ((um = RE_URL.exec(rawContent)) !== null) {
        const host = um[1]
          .toLowerCase()
          .replace(/^www\./, '')
          .replace(/:\d+$/, '')
        if (host && host.includes('.')) inc(domainCounter, host)
      }
    }
    if (r.type === MessageType.FILE && rawContent) {
      const mExt = rawContent.match(/\.([A-Za-z0-9]{1,8})(?:\b|$)/)
      if (mExt) inc(extCounter, mExt[1].toLowerCase())
    }

    // Exact text char counting (type === TEXT ONLY for 100% parity with ChatLab Overview & analytics.py -> 68.6万 / 38.1本)
    if (r.type === MessageType.TEXT && rawContent) {
      const clen = rawContent.length
      if (isSelf) {
        sentChars += clen
        sentTextCnt++
      } else {
        receivedChars += clen
        receivedTextCnt++
      }
      if (clen > longestMessageChars) {
        longestMessageChars = clen
        longestMessageDate = z.date
      }
      if (ctx.isGroup) {
        const sp = senderCounter.get(r.sender_platform_id || r.sender_name || 'unknown')
        if (sp) {
          sp.chars += clen
          sp.textCnt++
        }
      }
    }

    // Text depth, greetings, laugh, catchphrases, POS, punct, modals, emojis, words (TEXT + stripped REPLY)
    if (r.type === MessageType.TEXT || r.type === MessageType.REPLY) {
      const txt = r.type === MessageType.REPLY ? stripReplyQuoteSuffix(rawContent) : rawContent
      if (!txt) continue

      const clen = txt.length
      textLens.push(clen)
      if (clen >= 1 && clen <= 25) lenHist25[clen - 1]++
      if (clen <= 5) {
        shortCount++
        lenBucketsMap['1-5']++
      } else if (clen <= 10) lenBucketsMap['6-10']++
      else if (clen <= 15) lenBucketsMap['11-15']++
      else if (clen <= 20) lenBucketsMap['16-20']++
      else if (clen <= 30) lenBucketsMap['21-30']++
      else if (clen <= 50) lenBucketsMap['31-50']++
      else if (clen <= 100) lenBucketsMap['51-100']++
      else lenBucketsMap['100+']++
      if (clen >= 30) essayCount++

      // Laugh & greetings
      const laughs = txt.match(RE_LAUGH)?.length ?? 0
      if (laughs > 0) {
        if (isSelf) laughSelf += laughs
        else laughOther += laughs
      }
      if (RE_GOOD_MORNING.test(txt)) goodMorningCount++
      if (RE_GOOD_NIGHT.test(txt)) goodNightCount++

      // Catchphrases & repeats
      if (txt.length >= 2 && txt.length <= 24 && !txt.startsWith('[')) {
        inc(repeatCounter, txt)
        inc(isSelf ? cpSelf : cpOther, txt)
        inc(cpAll, txt)
      }

      // Emojis
      RE_EMOJI_TOKEN.lastIndex = 0
      let em: RegExpExecArray | null
      while ((em = RE_EMOJI_TOKEN.exec(txt)) !== null) {
        const bare = em[1].trim()
        if (bare) inc(emojiCounter, bare)
      }

      // Punctuation
      const pMap = isSelf ? punctSelf : punctOther
      if (isSelf) textSelfTotal++
      else textOtherTotal++
      let hasP = false
      const countCh = (re: RegExp) => txt.match(re)?.length ?? 0
      const cq = countCh(/[?？]/g)
      const ce = countCh(/[!！]/g)
      const ct = countCh(/[~～]/g)
      const cl = countCh(/(…|\.\.\.)/g)
      const cd = countCh(/。/g)
      const cc = countCh(/[,，]/g)
      if (cq) {
        inc(pMap, '？', cq)
        punctQ += cq
        hasP = true
      }
      if (ce) {
        inc(pMap, '！', ce)
        punctEx += ce
        hasP = true
      }
      if (ct) {
        inc(pMap, '～', ct)
        punctTilde += ct
        hasP = true
      }
      if (cl) {
        inc(pMap, '…', cl)
        punctEll += cl
        hasP = true
      }
      if (cd) {
        inc(pMap, '。', cd)
        hasP = true
      }
      if (cc) {
        inc(pMap, '，', cc)
        hasP = true
      }
      if (!hasP) inc(pMap, '无标点')

      // Modals & 5-dim POS
      const cleaned = txt.replace(RE_EMOJI_TOKEN, ' ').replace(/https?:\/\/\S+/g, ' ')
      const posBucket = isSelf ? posSelf : posOther
      const mMap = isSelf ? modalsSelf : modalsOther
      for (const ch of cleaned) {
        if (ZH_MODALS.has(ch)) {
          posBucket.modal++
          posAll.modal++
          inc(modalsAll, ch)
          inc(mMap, ch)
        }
      }
      const zhSegs = cleaned.match(/[\u4e00-\u9fff]{2,4}/g)
      if (zhSegs) {
        for (const tok of zhSegs) {
          let kind: 'adverb' | 'adj' | 'verb' | 'noun' = 'noun'
          if (ZH_ADVERBS.has(tok) || '很太最更挺蛮超特非就也还都又才刚总常'.includes(tok[0])) kind = 'adverb'
          else if (
            ZH_ADJS.has(tok) ||
            (tok.length === 2 && tok[0] === tok[1]) ||
            '的心地然'.includes(tok[tok.length - 1])
          )
            kind = 'adj'
          else if (ZH_VERBS.has(tok) || '吃喝睡看听说写做买发收打去来走跑坐玩想找等给带拿放帮陪聊问回'.includes(tok[0]))
            kind = 'verb'
          posBucket[kind]++
          posAll[kind]++
        }
      }

      // Jieba tokenization for word cloud & vocabulary richness (100% coverage)
      if (cleaned.trim().length >= 2) {
        try {
          const tagged = nlp.tag(cleaned.trim())
          for (const item of tagged) {
            const w = item.word.trim()
            if (w.length < 2 || /^\d+$/.test(w)) continue
            const wl = w.toLowerCase()
            if (nlp.isStopword(w, 'zh-CN') || EXTRA_CHAT_STOPWORDS.has(w) || EXTRA_CHAT_STOPWORDS.has(wl)) continue
            if (/^[\u4e00-\u9fff]{2,6}$/.test(w)) {
              if (
                w[0] !== w[w.length - 1] &&
                (BAD_BOUNDARY_CHARS.has(w[0]) || BAD_BOUNDARY_CHARS.has(w[w.length - 1]))
              ) {
                continue
              }
              if (new Set(w).size === 1 && !KEEP_REDUPLICATED.has(w)) continue
              inc(wordAll, w)
              inc(isSelf ? wordSelf : wordOther, w)
              tokAllCnt++
              tokAllSet.add(w)
              if (isSelf) {
                tokSelfCnt++
                tokSelfSet.add(w)
              } else {
                tokOtherCnt++
                tokOtherSet.add(w)
              }
            } else if (/^[A-Za-z][A-Za-z0-9_]{1,18}$/.test(w) && !/\d/.test(w)) {
              inc(wordAll, wl)
              inc(isSelf ? wordSelf : wordOther, wl)
              tokAllCnt++
              tokAllSet.add(wl)
              if (isSelf) {
                tokSelfCnt++
                tokSelfSet.add(wl)
              } else {
                tokOtherCnt++
                tokOtherSet.add(wl)
              }
            }
          }
        } catch {
          /* ignore single-line jieba error */
        }
      }
    }
  }

  // Finalize last 30-min session
  if (validRows.length > 0) {
    if (prev30IsSelf) enderSelf++
    else enderOther++
    const lastDur = Math.max(0, prev30Ts - curConvStartTs)
    if (lastDur > longestChatSec || (lastDur === longestChatSec && curConvCnt > longestChatCnt)) {
      longestChatSec = lastDur
      longestChatCnt = curConvCnt
      longestChatDate = parseZoned(curConvStartTs).date
    }
  }

  const total = Math.max(1, validRows.length)
  const totalChars = sentChars + receivedChars
  const workdayCount = Math.max(0, validRows.length - weekendCount)
  const weekendRatio = Math.round((weekendCount / total) * 1000) / 10
  const lateNightRatio = Math.round((lateNightCount / total) * 1000) / 10
  const avgLenSelf = sentTextCnt > 0 ? Math.round((sentChars / sentTextCnt) * 10) / 10 : 0
  const avgLenOther = receivedTextCnt > 0 ? Math.round((receivedChars / receivedTextCnt) * 10) / 10 : 0

  let busiestWeekday = 0
  for (let w = 1; w < 7; w++) {
    if (weekdayCounts[w] > weekdayCounts[busiestWeekday]) busiestWeekday = w
  }

  // Reply latency stats
  let avgReplySeconds: number | null = null
  let medianReplySeconds: number | null = null
  let replyP90Seconds: number | null = null
  let fastReplyRate = 0
  if (replyDeltas.length > 0) {
    avgReplySeconds = Math.round((replyDeltas.reduce((a, b) => a + b, 0) / replyDeltas.length) * 10) / 10
    const sorted = [...replyDeltas].sort((a, b) => a - b)
    const mid = Math.floor(sorted.length / 2)
    medianReplySeconds = sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2
    replyP90Seconds = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.9))]
    fastReplyRate = Math.round((replyBuckets['<1分钟'] / replyDeltas.length) * 1000) / 10
  }

  // Sync score (0-100): fast reply + 24h overlap + shared words jaccard
  const hsSum = hourlySelf.reduce((a, b) => a + b, 0) || 1
  const hoSum = hourlyOther.reduce((a, b) => a + b, 0) || 1
  let hourOverlap = 0
  for (let h = 0; h < 24; h++) {
    hourOverlap += Math.min(hourlySelf[h] / hsSum, hourlyOther[h] / hoSum)
  }
  const topWordsArr = [...wordAll.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 40)
    .map(([word, count]) => ({ word, count }))
  const topWordsSelfArr = [...wordSelf.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 12)
    .map(([word, count]) => ({ word, count }))
  const topWordsOtherArr = [...wordOther.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 12)
    .map(([word, count]) => ({ word, count }))

  const wsSet = new Set(
    [...wordSelf.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 40)
      .map(([w]) => w)
  )
  const woSet = new Set(
    [...wordOther.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 40)
      .map(([w]) => w)
  )
  const sharedWords = [...wsSet]
    .filter((w) => woSet.has(w))
    .map((word) => ({
      word,
      self_count: wordSelf.get(word) ?? 0,
      other_count: wordOther.get(word) ?? 0,
      count: (wordSelf.get(word) ?? 0) + (wordOther.get(word) ?? 0),
    }))
    .sort((a, b) => b.count - a.count)
    .slice(0, 20)
  const unionSize = new Set([...wsSet, ...woSet]).size
  const wordJacc = unionSize > 0 ? sharedWords.length / unionSize : 0
  const replyScore = replyDeltas.length > 0 ? Math.min(1, fastReplyRate / 70) : 0.4
  const syncScore = Math.max(
    0,
    Math.min(100, Math.round((replyScore * 0.4 + hourOverlap * 0.35 + Math.min(1, wordJacc * 2.5) * 0.25) * 100))
  )

  // Top days & seasons
  const topDays = [...ctx.dailyActivity]
    .sort((a, b) => b.messageCount - a.messageCount)
    .slice(0, 10)
    .map((d) => ({ date: d.date, count: d.messageCount }))

  const seasonMonthMap: Record<string, Map<string, number>> = {
    春: new Map(),
    夏: new Map(),
    秋: new Map(),
    冬: new Map(),
  }
  const seasonTotals: Record<string, number> = { 春: 0, 夏: 0, 秋: 0, 冬: 0 }
  for (const d of ctx.dailyActivity) {
    const mNum = Number(d.date.slice(5, 7))
    const ym = d.date.slice(0, 7)
    const sn = mNum >= 3 && mNum <= 5 ? '春' : mNum >= 6 && mNum <= 8 ? '夏' : mNum >= 9 && mNum <= 11 ? '秋' : '冬'
    seasonTotals[sn] += d.messageCount
    inc(seasonMonthMap[sn], ym, d.messageCount)
  }
  const seasons = (['春', '夏', '秋', '冬'] as const).map((name) => {
    let peakMonth = ''
    let peakVal = -1
    for (const [ym, cnt] of seasonMonthMap[name]) {
      if (cnt > peakVal) {
        peakVal = cnt
        peakMonth = ym
      }
    }
    return { name, count: seasonTotals[name], peak_month: peakMonth }
  })

  // Media summary (Chinese keys matching recap_player.html!)
  const typeCounts: Record<string, number> = {}
  for (const [k, v] of [...typeCountsMap.entries()].sort((a, b) => b[1] - a[1])) {
    typeCounts[k] = v
  }
  const mediaSummary: Record<string, number> = {
    图片: typeCountsMap.get('图片') ?? 0,
    语音: typeCountsMap.get('语音') ?? 0,
    视频: typeCountsMap.get('视频') ?? 0,
    表情: typeCountsMap.get('表情') ?? 0,
    文件: typeCountsMap.get('文件') ?? 0,
    链接: (typeCountsMap.get('链接') ?? 0) + (typeCountsMap.get('分享') ?? 0),
    红包: typeCountsMap.get('红包') ?? 0,
    转账: typeCountsMap.get('转账') ?? 0,
    通话: typeCountsMap.get('音视频通话') ?? 0,
  }

  const topDomains = [...domainCounter.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 10)
    .map(([domain, count]) => ({ domain, count }))
  const sharePlaces = buildFriendlySharePlaces(topDomains)
  const topFileExts = [...extCounter.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 10)
    .map(([ext, count]) => ({ ext, count }))

  // Relation Ext
  const allYms = [...mConvs.keys()].sort()
  const monthlyTrajectory = allYms.slice(-12).map((ym) => {
    const convs = mConvs.get(ym) ?? 0
    const rList = mReplies.get(ym) ?? []
    return {
      ym,
      convs,
      self_init_pct: Math.round(((mInitSelf.get(ym) ?? 0) / Math.max(1, convs)) * 1000) / 10,
      reopens: mReopens.get(ym) ?? 0,
      avg_reply_sec: rList.length > 0 ? Math.round((rList.reduce((a, b) => a + b, 0) / rList.length) * 10) / 10 : null,
    }
  })
  const peakConvMonth = monthlyTrajectory.reduce<(typeof monthlyTrajectory)[0] | null>(
    (best, cur) => (!best || cur.convs > best.convs ? cur : best),
    null
  )
  const peakReopenMonth = monthlyTrajectory.reduce<(typeof monthlyTrajectory)[0] | null>(
    (best, cur) => (!best || cur.reopens > best.reopens ? cur : best),
    null
  )
  const fastestReplyMonth = monthlyTrajectory
    .filter((x) => x.avg_reply_sec !== null)
    .reduce<
      (typeof monthlyTrajectory)[0] | null
    >((best, cur) => (!best || (cur.avg_reply_sec ?? 9e9) < (best.avg_reply_sec ?? 9e9) ? cur : best), null)
  const avgReplySelf =
    replySelfList.length > 0
      ? Math.round((replySelfList.reduce((a, b) => a + b, 0) / replySelfList.length) * 10) / 10
      : null
  const avgReplyOther =
    replyOtherList.length > 0
      ? Math.round((replyOtherList.reduce((a, b) => a + b, 0) / replyOtherList.length) * 10) / 10
      : null

  const relationExt = {
    total_conversations: totalConvs,
    conv_init_self: convInitSelf,
    conv_init_other: convInitOther,
    conv_init_self_pct: Math.round((convInitSelf / Math.max(1, totalConvs)) * 100),
    ender_self: enderSelf,
    ender_other: enderOther,
    icebreaker_self: iceSelf,
    icebreaker_other: iceOther,
    avg_reply_self: avgReplySelf,
    avg_reply_other: avgReplyOther,
    followup_self: followupSelf,
    followup_other: followupOther,
    monthly_trajectory: monthlyTrajectory,
    peak_conv_month: peakConvMonth,
    peak_reopen_month: peakReopenMonth,
    fastest_reply_month: fastestReplyMonth,
  }

  // Journey Ext
  let spanMonths = 1
  if (validRows.length > 0) {
    const fz = parseZoned(validRows[0].ts)
    const lz = parseZoned(validRows[validRows.length - 1].ts)
    const fm = Number(fz.ym.slice(5, 7))
    const lm = Number(lz.ym.slice(5, 7))
    spanMonths = Math.max(1, (lz.year - fz.year) * 12 + (lm - fm) + 1)
  }
  const busiestMEntry = [...monthlyCounts.entries()].sort((a, b) => b[1] - a[1])[0] ?? ['', 0]
  const yearlySummary = [...yCounts.keys()]
    .sort((a, b) => a - b)
    .map((yr) => {
      const ymc = yMonthCounts.get(yr) ?? new Map<string, number>()
      const pm = [...ymc.entries()].sort((a, b) => b[1] - a[1])[0] ?? ['', 0]
      return {
        year: yr,
        count: yCounts.get(yr) ?? 0,
        active_days: yDays.get(yr)?.size ?? 0,
        active_months: yMonths.get(yr)?.size ?? 0,
        peak_month: pm[0],
        peak_count: pm[1],
      }
    })
  const longestSilenceHours = Math.round((longestSilSec / 3600) * 10) / 10
  const journeyExt = {
    span_months: spanMonths,
    active_months: mDays.size,
    busiest_month: busiestMEntry[0],
    busiest_month_count: busiestMEntry[1],
    busiest_month_days: mDays.get(busiestMEntry[0])?.size ?? 0,
    longest_chat_minutes: longestChatCnt >= 2 ? Math.max(1, Math.round(longestChatSec / 60)) : 0,
    longest_chat_count: longestChatCnt,
    longest_chat_date: longestChatDate,
    longest_silence_hours: longestSilenceHours,
    silence_start_date: silStartDate,
    silence_end_date: silEndDate,
    silence_breaker: silBreaker,
    yearly_summary: yearlySummary,
  }

  // Text Depth
  textLens.sort((a, b) => a - b)
  const nTxt = textLens.length
  const avgTxtLen = nTxt > 0 ? Math.round((textLens.reduce((a, b) => a + b, 0) / nTxt) * 10) / 10 : 0
  const nonTextCnt = Math.max(0, validRows.length - (typeCountsMap.get('文本') ?? 0))
  const mediaRichness = Math.round((nonTextCnt / total) * 100)
  const textDepth = {
    text_count: nTxt,
    avg_len: avgTxtLen,
    median_len: pctile(textLens, 0.5),
    longest_len: textLens[nTxt - 1] ?? 0,
    p25: pctile(textLens, 0.25),
    p50: pctile(textLens, 0.5),
    p75: pctile(textLens, 0.75),
    p90: pctile(textLens, 0.9),
    short_count: shortCount,
    short_ratio: Math.round((shortCount / Math.max(1, nTxt)) * 100),
    essay_count: essayCount,
    media_richness: mediaRichness,
    len_hist_25: lenHist25,
    len_buckets: Object.entries(lenBucketsMap),
  }

  // Time Ext
  const topHours = hourlyCounts
    .map((cnt, h) => ({ h, cnt }))
    .filter((x) => x.cnt > 0)
    .sort((a, b) => b.cnt - a.cnt)
    .slice(0, 3)
    .map((x) => `${String(x.h).padStart(2, '0')}:00`)
  const timeExt = {
    top_hours: topHours,
    weekday_hour_matrix: weekdayHourMatrix,
  }

  // Topic & Language Ext
  const [chatStyleAll, chatStyleDesc] = derivePosStyle(posAll)
  const [styleSelf] = derivePosStyle(posSelf)
  const [styleOther] = derivePosStyle(posOther)
  const [exprStyle, exprStyleDesc] =
    avgTxtLen <= 14
      ? ['简洁口语', '用词简短，轻松随意']
      : avgTxtLen <= 28
        ? ['娓娓道来', '习惯把事情讲得清清楚楚']
        : ['走心长谈', '常常一写就是一大段真心话']

  const topicExt = {
    analyzed_text_count: nTxt,
    unique_words: tokAllSet.size,
    total_word_tokens: tokAllCnt,
    vocab_richness_pct: Math.round((tokAllSet.size / Math.max(1, tokAllCnt)) * 1000) / 10,
    chat_style: chatStyleAll,
    chat_style_desc: chatStyleDesc,
    expr_style: exprStyle,
    expr_style_desc: exprStyleDesc,
  }

  let sharedCpCount = 0
  for (const [k, c] of cpSelf) {
    if (c >= 2 && (cpOther.get(k) ?? 0) >= 2) sharedCpCount++
  }

  const langExt = {
    vocab_depth_self: Math.round((tokSelfSet.size / Math.max(1, tokSelfCnt)) * 10000) / 100,
    vocab_depth_other: Math.round((tokOtherSet.size / Math.max(1, tokOtherCnt)) * 10000) / 100,
    style_self: styleSelf,
    style_other: styleOther,
    punct_label_self: derivePunctLabel(punctSelf, textSelfTotal),
    punct_label_other: derivePunctLabel(punctOther, textOtherTotal),
    punct_dist_self: packPunctDist(punctSelf),
    punct_dist_other: packPunctDist(punctOther),
    modals_self: [...modalsSelf.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 6)
      .map(([word, count]) => ({ word, count })),
    modals_other: [...modalsOther.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 6)
      .map(([word, count]) => ({ word, count })),
    modals_style_self: modalsSelf.size >= 7 ? '多元风格' : '沉稳内敛',
    modals_style_other: modalsOther.size >= 7 ? '多元风格' : '沉稳内敛',
    shared_catchphrases_count: sharedCpCount,
  }

  const totalTextForPunct = Math.max(1, textSelfTotal + textOtherTotal)
  const punctStyle =
    punctEx > punctQ && punctEx > Math.max(3, totalTextForPunct * 0.06)
      ? '热忱直率 · 藏不住欣喜'
      : punctTilde > Math.max(3, totalTextForPunct * 0.03)
        ? '软软拖尾 · 满是温柔偏爱'
        : punctQ > Math.max(3, totalTextForPunct * 0.08)
          ? '认真倾听 · 爱问彼此小事'
          : punctEll > Math.max(3, totalTextForPunct * 0.05)
            ? '留白轻语 · 沉默也觉安心'
            : '松弛自然 · 想到什么就说什么'

  const topEmojis = [...emojiCounter.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 24)
    .map(([name, count]) => ({ emoji: `[${name}]`, name, count }))

  const topModals = [...modalsAll.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([word, count]) => ({ word, count }))

  const catchphrasesSelf = [...cpSelf.entries()]
    .filter(([, c]) => c >= 2)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([text, count]) => ({ text, count, shared: (cpOther.get(text) ?? 0) >= 2 }))
  const catchphrasesOther = [...cpOther.entries()]
    .filter(([, c]) => c >= 2)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([text, count]) => ({ text, count, shared: (cpSelf.get(text) ?? 0) >= 2 }))
  const catchphrasesAll = [...cpAll.entries()]
    .filter(([, c]) => c >= 2)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .map(([text, count]) => ({ text, count }))
  const hotRepeats = [...repeatCounter.entries()]
    .filter(([, c]) => c >= 3)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 10)
    .map(([text, count]) => ({ text, count }))

  // Group top senders & member profiles (never expose raw wxid)
  const sortedSenders = [...senderCounter.entries()].sort((a, b) => b[1].count - a[1].count)
  const safeName = (raw: string, idx: number) => {
    const s = raw.trim()
    return !s || s.startsWith('wxid_') ? `群友 #${idx}` : s
  }
  const topSenders = ctx.isGroup
    ? sortedSenders.slice(0, 8).map(([, v], idx) => ({ name: safeName(v.name, idx + 1), count: v.count }))
    : []
  const memberProfiles = ctx.isGroup
    ? sortedSenders.slice(0, 10).map(([, v], idx) => {
        const st = computeLongestStreak([...v.days].sort())
        return {
          name: safeName(v.name, idx + 1),
          count: v.count,
          ratio: Math.round((v.count / total) * 1000) / 10,
          chars: v.chars,
          avg_len: v.textCnt > 0 ? Math.round((v.chars / v.textCnt) * 10) / 10 : 0,
          night_count: v.night,
          streak_days: st.days,
        }
      })
    : []

  return {
    sentCount,
    receivedCount,
    totalChars,
    sentChars,
    receivedChars,
    avgLenSelf,
    avgLenOther,
    workdayCount,
    weekendCount,
    weekendRatio,
    morningCount,
    afternoonCount,
    eveningCount,
    lateNightCount,
    lateNightRatio,
    initiatorSelf,
    initiatorOther,
    avgReplySeconds,
    medianReplySeconds,
    replyP90Seconds,
    fastReplyRate,
    syncScore,
    replyBuckets,
    avgReplySelf,
    avgReplyOther,
    laughSelf,
    laughOther,
    goodMorningCount,
    goodNightCount,
    earliestMornDate,
    earliestMornTime,
    latestNightDate,
    latestNightTime,
    maxBurstCount,
    maxBurstDate,
    maxBurstWho: maxBurstIsSelf ? ctx.displaySelfName : ctx.displayPartnerName,
    maxBurstStart,
    maxBurstEnd,
    maxBurstMinutes,
    longestMessageChars,
    longestMessageDate,
    longestSilenceHours,
    busiestWeekday,
    topDays,
    seasons,
    milestones,
    typeCounts,
    mediaSummary,
    topDomains,
    sharePlaces,
    topFileExts,
    hourlyCounts,
    hourlySelf,
    hourlyOther,
    weekdayCounts,
    monthlySelf: Object.fromEntries([...monthlySelf.entries()].sort()),
    monthlyOther: Object.fromEntries([...monthlyOther.entries()].sort()),
    topWords: topWordsArr,
    topWordsSelf: topWordsSelfArr,
    topWordsOther: topWordsOtherArr,
    sharedWords,
    topEmojis,
    posSelf,
    posOther,
    posAll,
    topModals,
    catchphrasesSelf,
    catchphrasesOther,
    catchphrasesAll,
    hotRepeats,
    punctStyle,
    topSenders,
    memberProfiles,
    relationExt,
    journeyExt,
    textDepth,
    timeExt,
    topicExt,
    langExt,
  }
}
