<script setup lang="ts">
/**
 * Annual Memory Recap Studio Modal:
 * 1) Same-source 7-Tab overview + configurable report nicknames (`selfName`/`peerName`)
 * 2) AI full chunked deep-read (`agy` CLI / ChatLab LLM) with optional `pinDates` & `customGuidance`
 * 3) Visual review editor (titles, letter, chapters, moments, quotes with auto-synced nicknames & dates,
 *    deep insights, secret envelope, and handwritten Easter-Egg cards)
 * 4) E2EE AES-256-GCM encrypted publish with all 7 player-aligned themes + link & remote-revoke manager
 */

import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useLayoutStore } from '@/stores/layout'
import { useSettingsStore } from '@/stores/settings'
import { useToast } from '@/composables/useToast'
import { formatDateTime } from '@/utils/dateFormat'
import {
  wechatBridgeApi,
  type RecapAiInsights,
  type RecapAiJob,
  type RecapEasterEgg,
  type RecapPayload,
  type RecapThemeStyle,
  type ShareRecord,
} from '@/services/wechat-bridge'

const open = defineModel<boolean>({ default: false })

const props = defineProps<{
  sessionId: string
  sessionName: string
  startTs?: number
  endTs?: number
}>()

const layoutStore = useLayoutStore()
const settingsStore = useSettingsStore()
const toast = useToast()

const activeTab = ref<'overview' | 'editor' | 'share'>('overview')
const loadingRecap = ref(false)
const recap = ref<RecapPayload | null>(null)
const cacheKey = ref('')

// Report participant nicknames (persisted per-session in localStorage, synced globally across studio & share)
const selfNameInput = ref('我')
const peerNameInput = ref('')

// AI deep-read state
const aiJob = ref<RecapAiJob | null>(null)
const aiProvider = ref<'agy_cli' | 'chatlab_llm'>('agy_cli')
const aiMainModel = ref('gemini-4-neon-high')
const aiMapModel = ref('gemini-4-hydrogen-medium')
const pinDatesInput = ref('')
const customGuidanceInput = ref('')
let aiPollTimer: ReturnType<typeof setInterval> | null = null

// Visual review & Easter egg editor draft
const draft = ref<RecapAiInsights>({
  version: 2,
  generatedAt: 0,
  provider: 'agy_cli',
  mainModel: 'gemini-4-neon-high',
  mapModel: 'gemini-4-hydrogen-medium',
  headline: '',
  summary: '',
  relationshipPersona: '',
  keywords: [],
  chapters: [],
  turningPoints: [],
  memorableQuotes: [],
  closingLetter: '',
  easterEggs: [],
  deepInsights: [],
  memoryQuiz: [],
  secretEnvelope: { title: '留给翻到这里的你', body: '', sign: '' },
})
const keywordsText = ref('')
const savingDraft = ref(false)

// Share publishing, Worker config, aligned 7 themes & link management
const shareEndpoint = ref('')
const shareAdminToken = ref('')
const hasShareAdminToken = ref(false)
const savingShareConfig = ref(false)
const shareTitle = ref('')
const shareSubtitle = ref('')
const shareTheme = ref<RecapThemeStyle>('ai_custom')
const shareTtlDays = ref<number>(30)
const sharePasscode = ref('')
const hideWords = ref(false)
const hideCatchphrases = ref(false)
const publishing = ref(false)
const latestShare = ref<ShareRecord | null>(null)
const shares = ref<ShareRecord[]>([])

const THEME_OPTIONS: Array<{ label: string; value: RecapThemeStyle }> = [
  { label: '✦ AI 专属高定（跟随本次精读色板）', value: 'ai_custom' },
  { label: '星河漫游 · 深邃宇宙 / 星轨连线', value: 'celestial' },
  { label: '落日胶片 · 暖橙暮色 / 电影光斑', value: 'sunset_film' },
  { label: '海雾微光 · 青蓝丝绸 / 流体极光', value: 'ocean_mist' },
  { label: '花信手账 · 温润暖纸 / 飘落花瓣', value: 'botanical' },
  { label: '杂志画报 · 奶油留白 / 典雅框线', value: 'editorial' },
  { label: '暖灯拍立得 · 焦糖胶片 / 萤火微尘', value: 'polaroid_warm' },
]

const effectiveSelfName = computed(() => selfNameInput.value.trim() || recap.value?.participants.self.name || '我')
const effectivePeerName = computed(
  () => peerNameInput.value.trim() || recap.value?.participants.partner.name || props.sessionName || '对方'
)

function nicknameStorageKey(sid: string) {
  return `chatlab:recap-nicknames:${sid}`
}

function loadSavedNicknames(sid: string) {
  try {
    const raw = localStorage.getItem(nicknameStorageKey(sid))
    if (raw) {
      const parsed = JSON.parse(raw) as { selfName?: string; peerName?: string }
      if (parsed.selfName) selfNameInput.value = parsed.selfName
      if (parsed.peerName) peerNameInput.value = parsed.peerName
      return true
    }
  } catch {
    /* ignore */
  }
  return false
}

function persistNicknames() {
  if (!props.sessionId) return
  try {
    localStorage.setItem(
      nicknameStorageKey(props.sessionId),
      JSON.stringify({
        selfName: selfNameInput.value.trim(),
        peerName: peerNameInput.value.trim(),
      })
    )
  } catch {
    /* ignore */
  }
}

function resolveDisplaySpeaker(rawSpeaker: string): string {
  const sp = (rawSpeaker || '').trim()
  if (!sp) return effectivePeerName.value
  const origSelf = draft.value.selfName || '我'
  const origPeer = draft.value.peerName || props.sessionName
  if (sp === '我' || sp === origSelf) return effectiveSelfName.value
  if (sp === origPeer || sp === props.sessionName) return effectivePeerName.value
  return sp
}

function openUnifiedAiSettings() {
  open.value = false
  layoutStore.openSettings('ai', 'recapAi')
}

async function handleSaveShareServiceConfig() {
  savingShareConfig.value = true
  try {
    const updated = await wechatBridgeApi.updateConfig({
      shareEndpoint: shareEndpoint.value.trim(),
      ...(shareAdminToken.value.trim() ? { shareAdminToken: shareAdminToken.value.trim() } : {}),
    })
    shareEndpoint.value = updated.shareEndpoint
    hasShareAdminToken.value = updated.hasShareAdminToken
    shareAdminToken.value = ''
    toast.success('加密分享服务配置已保存（Admin Token 已存入 macOS 钥匙串）')
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    savingShareConfig.value = false
  }
}

function syncDraftFromInsight(insight: RecapAiInsights | null, fallbackName: string) {
  if (!insight) {
    draft.value = {
      version: 2,
      generatedAt: Math.floor(Date.now() / 1000),
      provider: aiProvider.value,
      mainModel: aiMainModel.value,
      mapModel: aiMapModel.value,
      headline: `${fallbackName} · 年度记忆画册`,
      summary: '',
      relationshipPersona: '',
      keywords: [],
      chapters: [],
      turningPoints: [],
      memorableQuotes: [],
      closingLetter: '',
      easterEggs: [],
      deepInsights: [],
      memoryQuiz: [],
      secretEnvelope: { title: '留给翻到这里的你', body: '', sign: '' },
    }
    keywordsText.value = ''
    return
  }
  const cloned = JSON.parse(JSON.stringify(insight)) as RecapAiInsights
  if (!Array.isArray(cloned.deepInsights)) cloned.deepInsights = []
  if (!Array.isArray(cloned.memoryQuiz)) cloned.memoryQuiz = []
  if (!Array.isArray(cloned.chapters)) cloned.chapters = []
  if (!Array.isArray(cloned.turningPoints)) cloned.turningPoints = []
  if (!cloned.secretEnvelope) cloned.secretEnvelope = { title: '留给翻到这里的你', body: '', sign: '' }
  draft.value = cloned
  keywordsText.value = (insight.keywords ?? []).join('、')
  shareTitle.value = insight.headline || `${fallbackName} · 年度记忆画册`
  if (!shareSubtitle.value && insight.relationshipPersona) {
    shareSubtitle.value = insight.relationshipPersona
  }
}

async function loadStudio() {
  if (!props.sessionId) return
  loadingRecap.value = true
  try {
    const hadSaved = loadSavedNicknames(props.sessionId)
    if (!hadSaved) {
      selfNameInput.value = '我'
      peerNameInput.value = props.sessionName || ''
    }
    const [cfg, built, shareList] = await Promise.all([
      wechatBridgeApi.getConfig(),
      wechatBridgeApi.buildRecap({
        sessionId: props.sessionId,
        startTs: props.startTs,
        endTs: props.endTs,
        timezone: settingsStore.timezone,
        selfName: selfNameInput.value.trim() || undefined,
        peerName: peerNameInput.value.trim() || undefined,
        includeAvatars: true,
      }),
      wechatBridgeApi.listShares(),
    ])
    aiProvider.value = cfg.aiProvider
    aiMainModel.value = cfg.aiMainModel || 'gemini-4-neon-high'
    aiMapModel.value = cfg.aiMapModel || 'gemini-4-hydrogen-medium'
    shareEndpoint.value = cfg.shareEndpoint || ''
    hasShareAdminToken.value = Boolean(cfg.hasShareAdminToken)
    cacheKey.value = built.cacheKey
    recap.value = built.recap
    if (!hadSaved) {
      selfNameInput.value = built.recap.participants.self.name || '我'
      peerNameInput.value = built.recap.participants.partner.name || props.sessionName || ''
    }
    shares.value = shareList.shares ?? []
    syncDraftFromInsight(built.recap.ai, effectivePeerName.value)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    loadingRecap.value = false
  }
}

watch(
  open,
  (val) => {
    if (val) {
      activeTab.value = 'overview'
      latestShare.value = null
      void loadStudio()
    } else {
      stopAiPolling()
    }
  },
  { immediate: true }
)

watch([selfNameInput, peerNameInput], () => {
  persistNicknames()
})

async function handleStartAiDeepRead(force = false) {
  try {
    persistNicknames()
    const parsedPinDates = pinDatesInput.value
      .split(/[,，、\s]+/)
      .map((s) => s.trim())
      .filter((s) => /^\d{4}-\d{2}-\d{2}$/.test(s))
    const started = await wechatBridgeApi.startRecapAi({
      sessionId: props.sessionId,
      startTs: props.startTs,
      endTs: props.endTs,
      timezone: settingsStore.timezone,
      selfName: effectiveSelfName.value,
      peerName: effectivePeerName.value,
      provider: aiProvider.value,
      mainModel: aiMainModel.value.trim() || 'gemini-4-neon-high',
      mapModel: aiMapModel.value.trim() || 'gemini-4-hydrogen-medium',
      ...(parsedPinDates.length > 0 ? { pinDates: parsedPinDates } : {}),
      ...(customGuidanceInput.value.trim() ? { customGuidance: customGuidanceInput.value.trim() } : {}),
      force,
    })
    aiJob.value = started
    if (started.status === 'completed' && started.result) {
      syncDraftFromInsight(started.result, effectivePeerName.value)
      toast.success('已加载 AI 全量精读结果')
      return
    }
    stopAiPolling()
    aiPollTimer = setInterval(async () => {
      try {
        const cur = await wechatBridgeApi.getRecapAiStatus(started.jobId)
        aiJob.value = cur
        if (cur.status !== 'running') {
          stopAiPolling()
          if (cur.status === 'completed' && cur.result) {
            syncDraftFromInsight(cur.result, effectivePeerName.value)
            if (recap.value) recap.value.ai = cur.result
            toast.success('AI 全量分段精读完成，可前往「审阅与彩蛋」微调')
          } else if (cur.error) {
            toast.fail(cur.error)
          }
        }
      } catch {
        stopAiPolling()
      }
    }, 1200)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

async function handleCancelAi() {
  if (!aiJob.value) return
  await wechatBridgeApi.cancelRecapAi(aiJob.value.jobId)
}

function addEasterEgg() {
  const idx = draft.value.easterEggs.length + 1
  const egg: RecapEasterEgg = {
    id: `egg_${Date.now()}_${idx}`,
    title: `专属小纸条 #${idx}`,
    subtitle: '',
    dateLabel: '',
    badge: '小纸条',
    body: '',
  }
  draft.value.easterEggs.push(egg)
}

function removeEasterEgg(index: number) {
  draft.value.easterEggs.splice(index, 1)
}

function removeQuote(index: number) {
  draft.value.memorableQuotes.splice(index, 1)
}

function removeMoment(index: number) {
  draft.value.turningPoints.splice(index, 1)
}

function addDeepInsight() {
  if (!draft.value.deepInsights) draft.value.deepInsights = []
  draft.value.deepInsights.push({ title: '', story: '' })
}

function removeDeepInsight(index: number) {
  draft.value.deepInsights?.splice(index, 1)
}

async function handleSaveDraft() {
  if (!cacheKey.value) return
  savingDraft.value = true
  try {
    persistNicknames()
    const parsedKeywords = keywordsText.value
      .split(/[,，、\s]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    const normalizedQuotes = draft.value.memorableQuotes.map((q) => ({
      ...q,
      speaker: resolveDisplaySpeaker(q.speaker),
      note: '',
    }))
    const res = await wechatBridgeApi.updateRecapAi(cacheKey.value, {
      ...draft.value,
      selfName: effectiveSelfName.value,
      peerName: effectivePeerName.value,
      keywords: parsedKeywords,
      memorableQuotes: normalizedQuotes,
    })
    if (recap.value) recap.value.ai = res.insight
    toast.success('审阅修改与手写彩蛋已安全持久化')
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    savingDraft.value = false
  }
}

async function handlePublishShare() {
  if (!props.sessionId) return
  publishing.value = true
  try {
    persistNicknames()
    if (cacheKey.value) {
      await handleSaveDraft()
    }
    const res = await wechatBridgeApi.createShare({
      sessionId: props.sessionId,
      startTs: props.startTs,
      endTs: props.endTs,
      timezone: settingsStore.timezone,
      selfName: effectiveSelfName.value,
      peerName: effectivePeerName.value,
      title: shareTitle.value.trim() || draft.value.headline || `${effectivePeerName.value} · 年度记忆画册`,
      subtitle: shareSubtitle.value.trim() || draft.value.relationshipPersona || undefined,
      ttlSeconds: shareTtlDays.value > 0 ? shareTtlDays.value * 86_400 : 0,
      passcode: sharePasscode.value.trim() || undefined,
      theme: shareTheme.value,
      hideWords: hideWords.value,
      hideCatchphrases: hideCatchphrases.value,
    })
    latestShare.value = res.record
    const list = await wechatBridgeApi.listShares()
    shares.value = list.shares ?? []
    toast.success('端到端加密画册已发布！解密密钥仅在链接 #k= 中')
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    publishing.value = false
  }
}

async function copyUrl(url: string) {
  try {
    await navigator.clipboard.writeText(url)
    toast.success('已复制完整端到端加密分享链接')
  } catch {
    toast.fail('复制失败，请手动复制')
  }
}

async function handleRevokeShare(shareId: string) {
  try {
    await wechatBridgeApi.revokeShare(shareId)
    const list = await wechatBridgeApi.listShares()
    shares.value = list.shares ?? []
    toast.success(`已远程销毁短码 ${shareId}`)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

async function handlePurgeInactive() {
  const res = await wechatBridgeApi.purgeInactiveShares()
  const list = await wechatBridgeApi.listShares()
  shares.value = list.shares ?? []
  toast.success(`已清理 ${res.removed} 条失效记录`)
}

function stopAiPolling() {
  if (aiPollTimer) {
    clearInterval(aiPollTimer)
    aiPollTimer = null
  }
}

onBeforeUnmount(stopAiPolling)
</script>

<template>
  <UModal v-model:open="open" :ui="{ content: 'max-w-5xl h-[88vh]' }">
    <template #content>
      <div class="flex h-full flex-col overflow-hidden bg-white dark:bg-page-dark">
        <!-- Header -->
        <div class="flex items-center justify-between border-b border-gray-200 px-5 py-3.5 dark:border-gray-700">
          <div>
            <h2 class="flex items-center gap-2 text-base font-semibold text-gray-900 dark:text-white">
              <UIcon name="i-heroicons-sparkles" class="h-4 w-4 text-pink-500" />
              年度记忆画册 · AI 精读与端到端加密分享工作台
            </h2>
            <p class="text-xs text-gray-500">
              {{ effectiveSelfName }} 与 {{ effectivePeerName }} · 同源 ChatLab+ 7 大统计口径 · 时区
              {{ settingsStore.timezone }}
            </p>
          </div>
          <div class="flex items-center gap-2">
            <UButton size="xs" variant="ghost" :loading="loadingRecap" @click="loadStudio">刷新同源数据</UButton>
            <UButton icon="i-heroicons-x-mark" variant="ghost" size="xs" @click="open = false" />
          </div>
        </div>

        <!-- Tabs -->
        <div class="flex items-center gap-2 border-b border-gray-100 px-5 py-2 dark:border-gray-800">
          <UButton size="xs" :variant="activeTab === 'overview' ? 'solid' : 'ghost'" @click="activeTab = 'overview'">
            ① 同源数据与 AI 精读
          </UButton>
          <UButton size="xs" :variant="activeTab === 'editor' ? 'solid' : 'ghost'" @click="activeTab = 'editor'">
            ② 可视化审阅 & 手写彩蛋 ({{ draft.easterEggs.length }})
          </UButton>
          <UButton size="xs" :variant="activeTab === 'share' ? 'solid' : 'ghost'" @click="activeTab = 'share'">
            ③ E2EE 加密发布与链接管理 ({{ shares.length }})
          </UButton>
        </div>

        <!-- Content -->
        <div class="flex-1 overflow-y-auto p-5">
          <!-- Tab 1: Same-source metrics + Nicknames + AI deep-read -->
          <div v-if="activeTab === 'overview'" class="space-y-5">
            <!-- Avatars + Metrics -->
            <div
              v-if="recap"
              class="rounded-2xl border border-pink-200/70 bg-gradient-to-br from-pink-50/80 via-white to-indigo-50/60 p-5 dark:border-pink-900/40 dark:from-pink-950/20 dark:via-gray-900 dark:to-indigo-950/20"
            >
              <div class="flex flex-wrap items-center justify-between gap-4">
                <div class="flex items-center gap-3">
                  <div class="flex -space-x-2">
                    <div
                      class="flex h-12 w-12 items-center justify-center overflow-hidden rounded-full border-2 border-white bg-pink-500 text-sm font-semibold text-white shadow"
                    >
                      <img
                        v-if="recap.participants.self.avatarDataUri"
                        :src="recap.participants.self.avatarDataUri"
                        class="h-full w-full object-cover"
                      />
                      <span v-else>{{ effectiveSelfName.slice(0, 1) }}</span>
                    </div>
                    <div
                      class="flex h-12 w-12 items-center justify-center overflow-hidden rounded-full border-2 border-white bg-indigo-500 text-sm font-semibold text-white shadow"
                    >
                      <img
                        v-if="recap.participants.partner.avatarDataUri"
                        :src="recap.participants.partner.avatarDataUri"
                        class="h-full w-full object-cover"
                      />
                      <span v-else>{{ effectivePeerName.slice(0, 1) }}</span>
                    </div>
                  </div>
                  <div>
                    <h3 class="text-base font-bold text-gray-900 dark:text-white">
                      {{ draft.headline || `${effectiveSelfName} 与 ${effectivePeerName}` }}
                    </h3>
                    <p class="text-xs text-gray-500">
                      {{ recap.session.periodLabel }} · {{ effectiveSelfName }} ({{ recap.participants.self.share }}%) ↔
                      {{ effectivePeerName }} ({{ recap.participants.partner.share }}%)
                    </p>
                  </div>
                </div>
              </div>

              <!-- Configurable Report Nicknames (global across cover, quotes, AI & share) -->
              <div
                class="mt-4 grid grid-cols-1 gap-3 rounded-xl border border-white/80 bg-white/75 p-3 sm:grid-cols-2 dark:border-gray-800 dark:bg-gray-900/60"
              >
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-gray-600 dark:text-gray-400">
                    我的画册称呼（自动同步封面、原话署名与全篇统计）
                  </label>
                  <UInput v-model="selfNameInput" size="xs" class="w-full" placeholder="默认：我（可改为昵称/爱称）" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-gray-600 dark:text-gray-400">
                    {{ recap.session.chatType === 'group' ? '群聊画册名称' : '对方画册称呼' }}
                  </label>
                  <UInput
                    v-model="peerNameInput"
                    size="xs"
                    class="w-full"
                    :placeholder="`默认：${recap.session.name}`"
                  />
                </div>
              </div>

              <div class="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div class="rounded-xl bg-white/80 p-3 shadow-xs dark:bg-gray-900/60">
                  <div class="text-[11px] text-gray-500">总消息数</div>
                  <div class="mt-0.5 text-lg font-bold text-gray-900 dark:text-white">
                    {{ recap.metrics.totalMessages.toLocaleString() }}
                  </div>
                </div>
                <div class="rounded-xl bg-white/80 p-3 shadow-xs dark:bg-gray-900/60">
                  <div class="text-[11px] text-gray-500">活跃天数 / 跨度</div>
                  <div class="mt-0.5 text-lg font-bold text-gray-900 dark:text-white">
                    {{ recap.metrics.activeDays }} / {{ recap.metrics.spanDays }}天
                  </div>
                </div>
                <div class="rounded-xl bg-white/80 p-3 shadow-xs dark:bg-gray-900/60">
                  <div class="text-[11px] text-gray-500">最长连续聊天</div>
                  <div class="mt-0.5 text-lg font-bold text-gray-900 dark:text-white">
                    {{ recap.metrics.longestStreakDays }} 天
                  </div>
                </div>
                <div class="rounded-xl bg-white/80 p-3 shadow-xs dark:bg-gray-900/60">
                  <div class="text-[11px] text-gray-500">最活跃时刻 / 深夜消息</div>
                  <div class="mt-0.5 text-lg font-bold text-gray-900 dark:text-white">
                    {{ recap.metrics.peakHour ? `${recap.metrics.peakHour.hour}:00` : '-' }} ·
                    {{ recap.metrics.lateNightMessages }}条
                  </div>
                </div>
              </div>

              <div v-if="recap.charts.topWords.length" class="mt-3 flex flex-wrap gap-1.5">
                <span
                  v-for="w in recap.charts.topWords.slice(0, 14)"
                  :key="w.word"
                  class="rounded-full bg-white/90 px-2.5 py-0.5 text-[11px] text-gray-700 ring-1 ring-gray-200/80 dark:bg-gray-800 dark:text-gray-200 dark:ring-gray-700"
                >
                  {{ w.word }} · {{ w.count }}
                </span>
              </div>
            </div>

            <!-- AI Deep-Read Controls -->
            <div class="rounded-xl border border-gray-200 bg-gray-50 p-4 dark:border-gray-700 dark:bg-gray-800/40">
              <div class="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h4 class="text-sm font-semibold text-gray-900 dark:text-white">AI 年度深度精读</h4>
                  <p class="text-xs text-gray-500">按月无损精读 + 关键高光日原文核验，结果仅缓存在本机</p>
                </div>
                <div class="flex items-center gap-2">
                  <UButton
                    size="xs"
                    color="primary"
                    icon="i-heroicons-sparkles"
                    :loading="aiJob?.status === 'running'"
                    @click="handleStartAiDeepRead(false)"
                  >
                    开始精读 / 读缓存
                  </UButton>
                  <UButton
                    size="xs"
                    variant="outline"
                    :disabled="aiJob?.status === 'running'"
                    @click="handleStartAiDeepRead(true)"
                  >
                    强制重跑
                  </UButton>
                  <UButton
                    v-if="aiJob?.status === 'running'"
                    size="xs"
                    color="error"
                    variant="ghost"
                    @click="handleCancelAi"
                  >
                    取消
                  </UButton>
                </div>
              </div>

              <div
                class="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-gray-200/80 bg-white px-3 py-2 text-xs text-gray-600 dark:border-gray-700 dark:bg-gray-900/60 dark:text-gray-300"
              >
                <span>
                  当前精读配置：
                  <strong class="text-gray-900 dark:text-white">
                    {{
                      aiProvider === 'agy_cli'
                        ? `本机 agy CLI（主模型 ${aiMainModel} · 分段 ${aiMapModel}）`
                        : 'ChatLab+ 默认模型'
                    }}
                  </strong>
                </span>
                <UButton size="xs" variant="link" color="primary" @click="openUnifiedAiSettings">
                  前往「AI 设置」修改模型
                </UButton>
              </div>

              <div class="mt-2.5 space-y-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="w-36 shrink-0 text-xs text-gray-500">必含重要日期（可选）</span>
                  <UInput
                    v-model="pinDatesInput"
                    size="xs"
                    class="min-w-[200px] flex-1"
                    placeholder="例如 2026-02-14, 2026-05-20（逗号分隔，留空自动识别全年转折日）"
                  />
                </div>
                <div class="flex flex-wrap items-center gap-2">
                  <span class="w-36 shrink-0 text-xs text-gray-500">关系背景/语气交代（可选）</span>
                  <UInput
                    v-model="customGuidanceInput"
                    size="xs"
                    class="min-w-[200px] flex-1"
                    placeholder="例如：异地朋友/恋人/家人，希望语气自然克制，重点回顾某几次见面或旅行"
                  />
                </div>
              </div>

              <div v-if="aiJob" class="mt-3 rounded-lg bg-white p-3 text-xs dark:bg-gray-900">
                <div class="flex items-center justify-between">
                  <span class="font-medium">{{ aiJob.message }}</span>
                  <span class="text-pink-600">{{ aiJob.progress }}%</span>
                </div>
                <div class="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-gray-200 dark:bg-gray-700">
                  <div class="h-full bg-pink-500 transition-all" :style="{ width: `${aiJob.progress}%` }" />
                </div>
              </div>
            </div>
          </div>

          <!-- Tab 2: Visual Review & Handwritten Easter Egg Editor -->
          <div v-else-if="activeTab === 'editor'" class="space-y-4">
            <div class="flex items-center justify-between">
              <p class="text-xs text-gray-500">
                人物称呼（{{ effectiveSelfName }} /
                {{ effectivePeerName }}）与原话日期已自动锁定真源，仅需微调文案与彩蛋
              </p>
              <UButton size="xs" color="primary" :loading="savingDraft" @click="handleSaveDraft">保存审阅修改</UButton>
            </div>

            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium">画册主标题</label>
                <UInput v-model="draft.headline" size="xs" class="w-full" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium">年度副标题</label>
                <UInput v-model="draft.relationshipPersona" size="xs" class="w-full" />
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium">写给来年的信</label>
              <UTextarea v-model="draft.closingLetter" :rows="4" size="xs" class="w-full" />
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium">一路走来 · 阶段总览</label>
              <UTextarea v-model="draft.summary" :rows="2" size="xs" class="w-full" />
            </div>

            <!-- Moments / Turning Points -->
            <div v-if="draft.turningPoints.length" class="rounded-xl border border-gray-200 p-4 dark:border-gray-700">
              <h4 class="mb-2 text-xs font-semibold">心动与难忘瞬间 ({{ draft.turningPoints.length }})</h4>
              <div class="space-y-2.5">
                <div
                  v-for="(tp, idx) in draft.turningPoints"
                  :key="idx"
                  class="rounded-lg border border-gray-100 bg-gray-50/70 p-2.5 dark:border-gray-800 dark:bg-gray-900/40"
                >
                  <div class="mb-1.5 flex items-center gap-2">
                    <span
                      class="shrink-0 rounded-full bg-pink-50 px-2 py-0.5 text-[11px] font-medium text-pink-600 dark:bg-pink-950/50 dark:text-pink-300"
                    >
                      {{ tp.date || '日期' }}
                    </span>
                    <UInput v-model="tp.title" size="xs" class="flex-1" placeholder="瞬间标题" />
                    <UButton
                      size="xs"
                      color="error"
                      variant="ghost"
                      icon="i-heroicons-trash"
                      @click="removeMoment(idx)"
                    />
                  </div>
                  <UTextarea v-model="tp.description" :rows="2" size="xs" class="w-full" />
                </div>
              </div>
            </div>

            <!-- Quotes (Read-only speaker & message date, synced to global nicknames) -->
            <div class="rounded-xl border border-gray-200 p-4 dark:border-gray-700">
              <div class="mb-2 flex items-center justify-between">
                <div>
                  <h4 class="text-xs font-semibold">特别的话 · 原话摘录 ({{ draft.memorableQuotes.length }})</h4>
                  <p class="text-[11px] text-gray-400">说话人自动跟随画册称呼，日期取自真实聊天记录，无需手工填写</p>
                </div>
              </div>
              <div v-if="draft.memorableQuotes.length === 0" class="py-3 text-center text-xs text-gray-400">
                完成 AI 精读后将自动从聊天记录中提炼真实原话
              </div>
              <div class="space-y-2">
                <div
                  v-for="(q, idx) in draft.memorableQuotes"
                  :key="idx"
                  class="flex items-center gap-2 rounded-lg border border-gray-100 bg-gray-50/60 px-2.5 py-2 dark:border-gray-800 dark:bg-gray-900/40"
                >
                  <span
                    class="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-white px-2.5 py-0.5 text-[11px] font-medium text-gray-700 ring-1 ring-gray-200 dark:bg-gray-800 dark:text-gray-200 dark:ring-gray-700"
                  >
                    <span>{{ resolveDisplaySpeaker(q.speaker) }}</span>
                    <span class="text-gray-300 dark:text-gray-600">·</span>
                    <span class="tabular-nums text-gray-500">{{ q.date || '-' }}</span>
                  </span>
                  <UInput v-model="q.text" size="xs" class="flex-1" placeholder="原话摘录" />
                  <UButton
                    size="xs"
                    color="error"
                    variant="ghost"
                    icon="i-heroicons-x-mark"
                    @click="removeQuote(idx)"
                  />
                </div>
              </div>
            </div>

            <!-- Deep Insights (给来年的小小约定) -->
            <div class="rounded-xl border border-gray-200 p-4 dark:border-gray-700">
              <div class="mb-2 flex items-center justify-between">
                <h4 class="text-xs font-semibold">给来年的小小约定 ({{ draft.deepInsights?.length ?? 0 }})</h4>
                <UButton size="xs" variant="soft" icon="i-heroicons-plus" @click="addDeepInsight">添加约定</UButton>
              </div>
              <div v-if="!draft.deepInsights?.length" class="py-2 text-xs text-gray-400">
                精读完成后自动生成 4 条真诚的来年小约定，也可手动新增或修改
              </div>
              <div class="space-y-2.5">
                <div
                  v-for="(ins, idx) in draft.deepInsights ?? []"
                  :key="idx"
                  class="rounded-lg border border-gray-100 bg-gray-50/70 p-2.5 dark:border-gray-800 dark:bg-gray-900/40"
                >
                  <div class="mb-1.5 flex items-center gap-2">
                    <UInput v-model="ins.title" size="xs" class="flex-1" placeholder="温柔自然的小约定标题" />
                    <UButton
                      size="xs"
                      color="error"
                      variant="ghost"
                      icon="i-heroicons-trash"
                      @click="removeDeepInsight(idx)"
                    />
                  </div>
                  <UTextarea
                    v-model="ins.story"
                    :rows="2"
                    size="xs"
                    class="w-full"
                    placeholder="先提起过去一年真实的小细节，再自然写下明年想一起做的小约定…"
                  />
                </div>
              </div>
            </div>

            <!-- Secret Envelope (末尾彩蛋信封) -->
            <div
              v-if="draft.secretEnvelope"
              class="rounded-xl border border-amber-200/80 bg-amber-50/40 p-4 dark:border-amber-900/40 dark:bg-amber-950/10"
            >
              <h4 class="mb-2 text-xs font-semibold text-amber-800 dark:text-amber-300">✉ 末尾手写彩蛋信封</h4>
              <div class="mb-2 grid grid-cols-2 gap-2">
                <UInput v-model="draft.secretEnvelope.title" size="xs" class="w-full" placeholder="信封标题" />
                <UInput v-model="draft.secretEnvelope.sign" size="xs" class="w-full" placeholder="温柔落款" />
              </div>
              <UTextarea
                v-model="draft.secretEnvelope.body"
                :rows="3"
                size="xs"
                class="w-full"
                placeholder="写给翻到画册最后一页的对方…"
              />
            </div>

            <!-- Handwritten Easter Eggs -->
            <div
              class="rounded-xl border border-pink-200/80 bg-pink-50/40 p-4 dark:border-pink-900/40 dark:bg-pink-950/10"
            >
              <div class="mb-3 flex items-center justify-between">
                <h4 class="text-xs font-semibold text-pink-700 dark:text-pink-300">✦ 手写彩蛋卡片编辑器</h4>
                <UButton size="xs" color="primary" variant="soft" icon="i-heroicons-plus" @click="addEasterEgg">
                  新增手写彩蛋
                </UButton>
              </div>
              <div v-if="draft.easterEggs.length === 0" class="py-4 text-center text-xs text-gray-400">
                还没有彩蛋，点击右上角写一张只有我们懂的小纸条
              </div>
              <div class="space-y-3">
                <div
                  v-for="(egg, idx) in draft.easterEggs"
                  :key="egg.id"
                  class="rounded-lg border border-gray-200 bg-white p-3 dark:border-gray-700 dark:bg-gray-900"
                >
                  <div class="mb-2 flex items-center justify-between gap-2">
                    <div class="grid flex-1 grid-cols-3 gap-2">
                      <UInput v-model="egg.title" size="xs" class="w-full" placeholder="彩蛋标题" />
                      <UInput v-model="egg.dateLabel" size="xs" class="w-full" placeholder="日期（如 2026-05-20）" />
                      <UInput v-model="egg.badge" size="xs" class="w-full" placeholder="角标（如 小纸条）" />
                    </div>
                    <UButton
                      size="xs"
                      color="error"
                      variant="ghost"
                      icon="i-heroicons-trash"
                      @click="removeEasterEgg(idx)"
                    />
                  </div>
                  <UTextarea
                    v-model="egg.body"
                    :rows="2"
                    size="xs"
                    class="w-full"
                    placeholder="写下你想留给对方的专属回忆或小惊喜…"
                  />
                </div>
              </div>
            </div>
          </div>

          <!-- Tab 3: E2EE Encrypted Share & Link Management -->
          <div v-else class="space-y-5">
            <!-- Inline Worker Endpoint & Keychain Token Config -->
            <div class="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900/40">
              <div class="flex items-center justify-between">
                <div>
                  <h4 class="text-xs font-semibold text-gray-900 dark:text-white">Cloudflare Worker 加密分享服务</h4>
                  <p class="text-[11px] text-gray-500">
                    Admin Token 仅写入 macOS 钥匙串，不落明文文件；首次发布前配置一次即可
                  </p>
                </div>
                <UButton
                  size="xs"
                  variant="soft"
                  color="primary"
                  :loading="savingShareConfig"
                  @click="handleSaveShareServiceConfig"
                >
                  保存服务配置
                </UButton>
              </div>
              <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">
                    加密分享 Worker URL（HTTPS）
                  </label>
                  <UInput
                    v-model="shareEndpoint"
                    size="xs"
                    class="w-full"
                    placeholder="https://your-recap-worker.example.com"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">
                    Admin Token（{{ hasShareAdminToken ? '已存入钥匙串，留空保持不变' : '未配置' }}）
                  </label>
                  <UInput
                    v-model="shareAdminToken"
                    type="password"
                    size="xs"
                    class="w-full"
                    placeholder="输入新 Token 覆盖写入钥匙串"
                  />
                </div>
              </div>
            </div>

            <div class="rounded-xl border border-gray-200 bg-gray-50 p-4 dark:border-gray-700 dark:bg-gray-800/40">
              <h4 class="text-sm font-semibold text-gray-900 dark:text-white">生成端到端加密分享链接</h4>
              <p class="mt-0.5 text-xs text-gray-500">
                完整包含全部 7 大统计 Tab 数据，本地压缩与 AES-256-GCM 加密上传，密钥仅留在 `#k=` 片段中。
              </p>

              <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">我的画册称呼</label>
                  <UInput v-model="selfNameInput" size="xs" class="w-full" placeholder="我" />
                </div>
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">对方画册称呼</label>
                  <UInput v-model="peerNameInput" size="xs" class="w-full" :placeholder="sessionName" />
                </div>
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">分享标题</label>
                  <UInput v-model="shareTitle" size="xs" class="w-full" />
                </div>
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">副标题寄语</label>
                  <UInput
                    v-model="shareSubtitle"
                    size="xs"
                    class="w-full"
                    placeholder="把这一年细碎的温柔，折成一封发着光的信。"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">
                    初始画册美学流派（与画册内 7 套流派完全对齐）
                  </label>
                  <USelect v-model="shareTheme" size="xs" class="w-full" :items="THEME_OPTIONS" />
                </div>
                <div class="grid grid-cols-2 gap-2">
                  <div>
                    <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">有效期</label>
                    <USelect
                      v-model="shareTtlDays"
                      size="xs"
                      class="w-full"
                      :items="[
                        { label: '7 天自动销毁', value: 7 },
                        { label: '30 天自动销毁', value: 30 },
                        { label: '90 天自动销毁', value: 90 },
                        { label: '365 天', value: 365 },
                        { label: '长期有效', value: 0 },
                      ]"
                    />
                  </div>
                  <div>
                    <label class="mb-1 block text-xs text-gray-600 dark:text-gray-400">可选访问口令</label>
                    <UInput v-model="sharePasscode" size="xs" class="w-full" placeholder="留空则免密直开" />
                  </div>
                </div>
              </div>

              <div class="mt-3 flex flex-wrap items-center gap-4 text-xs text-gray-600 dark:text-gray-300">
                <label class="inline-flex cursor-pointer items-center gap-1.5">
                  <input v-model="hideWords" type="checkbox" class="rounded border-gray-300" />
                  隐藏词云与高频词
                </label>
                <label class="inline-flex cursor-pointer items-center gap-1.5">
                  <input v-model="hideCatchphrases" type="checkbox" class="rounded border-gray-300" />
                  隐藏口头禅
                </label>
              </div>

              <div class="mt-4 flex items-center gap-3">
                <UButton
                  size="xs"
                  color="primary"
                  icon="i-heroicons-lock-closed"
                  :loading="publishing"
                  @click="handlePublishShare"
                >
                  一键加密发布
                </UButton>
              </div>

              <div
                v-if="latestShare"
                class="mt-3 rounded-lg border border-emerald-300 bg-emerald-50 p-3 text-xs dark:border-emerald-800 dark:bg-emerald-950/30"
              >
                <p class="font-medium text-emerald-800 dark:text-emerald-200">
                  发布成功（短码：{{ latestShare.shareId }}）
                </p>
                <div class="mt-1.5 flex items-center gap-2">
                  <UInput :model-value="latestShare.shareUrl" readonly size="xs" class="flex-1" />
                  <UButton size="xs" color="primary" @click="copyUrl(latestShare.shareUrl)">复制链接</UButton>
                </div>
              </div>
            </div>

            <!-- Share Link History -->
            <div class="rounded-xl border border-gray-200 p-4 dark:border-gray-700">
              <div class="mb-3 flex items-center justify-between">
                <h4 class="text-sm font-semibold text-gray-900 dark:text-white">已发布加密链接管理</h4>
                <UButton size="xs" variant="ghost" @click="handlePurgeInactive">清理失效记录</UButton>
              </div>
              <div v-if="shares.length === 0" class="py-6 text-center text-xs text-gray-400">暂无发布记录</div>
              <div class="space-y-2">
                <div
                  v-for="item in shares"
                  :key="item.shareId"
                  class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-gray-100 px-3 py-2 text-xs dark:border-gray-800"
                >
                  <div class="min-w-0">
                    <p class="font-medium text-gray-800 dark:text-gray-200">
                      {{ item.title }}
                      <span
                        v-if="item.revoked"
                        class="ml-1.5 rounded bg-red-100 px-1.5 py-0.5 text-[10px] text-red-600"
                      >
                        已远程销毁
                      </span>
                    </p>
                    <p class="text-[11px] text-gray-500">
                      短码 {{ item.shareId }} · 创建于 {{ formatDateTime(item.createdAt) }}
                      <span v-if="item.expiresAt">· 过期于 {{ formatDateTime(item.expiresAt) }}</span>
                    </p>
                  </div>
                  <div class="flex items-center gap-1.5">
                    <UButton v-if="!item.revoked" size="xs" variant="soft" @click="copyUrl(item.shareUrl)">
                      复制链接
                    </UButton>
                    <UButton
                      v-if="!item.revoked"
                      size="xs"
                      color="error"
                      variant="ghost"
                      @click="handleRevokeShare(item.shareId)"
                    >
                      远程销毁
                    </UButton>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>
  </UModal>
</template>
