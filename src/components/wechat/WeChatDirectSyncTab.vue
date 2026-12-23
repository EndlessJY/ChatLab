<script lang="ts">
import type {
  WeChatBridgeConfig,
  WeChatSidecarStatus,
  RemoteWeChatSession,
  WeChatSessionLink,
} from '@/services/wechat-bridge'

// Module-level session cache so switching Home tabs or navigating routes never flashes a full reload
interface WeChatTabCache {
  status: WeChatSidecarStatus | null
  config: WeChatBridgeConfig | null
  remoteSessions: RemoteWeChatSession[]
  sessionLinks: WeChatSessionLink[]
  loadedOnce: boolean
}

const wechatTabCache: WeChatTabCache = {
  status: null,
  config: null,
  remoteSessions: [],
  sessionLinks: [],
  loadedOnce: false,
}
</script>

<script setup lang="ts">
/**
 * Clean native-style WeChat Direct Import panel inside ChatLab+'s "New Analysis" view.
 *
 * - Auto-connects local macOS WeChat decryption reader on mount (cached across tab/route switches)
 * - Filters out internal `__wxe_*` keychain config entries from account selector
 * - Properly tracks `{ running, done, stage, error }` from `/api/accounts/auto-capture/status`
 * - Keeps Key Management & Advanced Diagnostics inside clean modals so the main card stays airy
 */

import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useToast } from '@/composables/useToast'
import { useSessionStore } from '@/stores/session'
import { wechatBridgeApi, type DirectSyncProgress } from '@/services/wechat-bridge'

const toast = useToast()
const sessionStore = useSessionStore()

const loadingStatus = ref(false)
const connecting = ref(false)
const status = ref<WeChatSidecarStatus | null>(wechatTabCache.status)
const config = ref<WeChatBridgeConfig | null>(wechatTabCache.config)

const showKeyModal = ref(false)
const showAdvancedModal = ref(false)
const cfgWechatExportDir = ref(wechatTabCache.config?.wechatExportDir || '')
const savingConfig = ref(false)
const verifyReport = ref('')

// Key import & auto capture
const manualKeyInput = ref('')
const importingKey = ref(false)
const capturingKey = ref(false)
const captureStage = ref('')
const captureError = ref('')
let captureTimer: ReturnType<typeof setInterval> | null = null

// Remote sessions & incremental import
const loadingSessions = ref(false)
const remoteSessions = ref<RemoteWeChatSession[]>(wechatTabCache.remoteSessions)
const sessionLinks = ref<WeChatSessionLink[]>(wechatTabCache.sessionLinks)
const searchKeyword = ref('')
const categoryFilter = ref<'all' | 'friend' | 'group'>('all')
const selectedTalkers = ref<Set<string>>(new Set())
const syncMode = ref<'incremental' | 'full'>('incremental')
const syncJob = ref<DirectSyncProgress | null>(null)
let syncTimer: ReturnType<typeof setInterval> | null = null

function isInternalKeychainAccount(id: string): boolean {
  const trimmed = id.trim()
  return !trimmed || trimmed.startsWith('__')
}

const currentWeChatAccount = computed(() => {
  const cur = String(status.value?.engineStatus?.current_account || '')
  return isInternalKeychainAccount(cur) ? '' : cur
})

const hasKey = computed(() => Boolean(status.value?.engineStatus?.has_key || currentWeChatAccount.value))
const isReady = computed(() => Boolean(status.value?.running && hasKey.value))

const accountOptions = computed(() => {
  const raw = status.value?.engineStatus?.accounts
  if (!Array.isArray(raw)) return []
  return raw
    .map((item) => {
      const id = typeof item === 'string' ? item : String(item?.wxid || '')
      if (isInternalKeychainAccount(id)) return null
      const shortId = id.length > 14 ? `${id.slice(0, 12)}…` : id
      return { label: shortId, value: id }
    })
    .filter((v): v is { label: string; value: string } => Boolean(v))
})

const linkByTalker = computed(() => {
  const map = new Map<string, WeChatSessionLink>()
  for (const link of sessionLinks.value) {
    map.set(link.talker, link)
  }
  return map
})

function isHumanChatSession(s: RemoteWeChatSession): boolean {
  if (s.category !== 'friend' && s.category !== 'group') return false
  if (typeof s.message_count === 'number' && s.message_count <= 0) return false
  const u = (s.username || '').trim().toLowerCase()
  if (!u) return false
  // Filter out official accounts (gh_*), subscription/service/system holders, and bot/helper channels
  if (
    u.startsWith('gh_') ||
    u.startsWith('fake_') ||
    u === 'weixin' ||
    u === 'newsapp' ||
    u === 'fmessage' ||
    u === 'floatbottle' ||
    u === 'medianote' ||
    u === 'qmessage' ||
    u === 'qqmail' ||
    u === 'tmessage' ||
    u === 'brandsessionholder' ||
    u === 'brandservicesessionholder' ||
    u === 'notifymessage' ||
    u === 'appbrandcustomerservicemsg' ||
    u === 'opencustomerservicemsg' ||
    u === 'mphelper' ||
    u === 'chatroom_session_box' ||
    u.endsWith('@app') ||
    u.endsWith('@kefu.openim')
  ) {
    return false
  }
  return true
}

const filteredRemoteSessions = computed(() => {
  const kw = searchKeyword.value.trim().toLowerCase()
  return remoteSessions.value.filter((s) => {
    if (!isHumanChatSession(s)) return false
    if (categoryFilter.value !== 'all' && s.category !== categoryFilter.value) return false
    if (!kw) return true
    return s.display_name.toLowerCase().includes(kw) || s.username.toLowerCase().includes(kw)
  })
})

async function pollCaptureOnce() {
  try {
    const res = await wechatBridgeApi.getAutoCaptureStatus()
    const running = Boolean(res.running)
    const done = Boolean(res.done)
    const stage = String(res.stage || '')
    const error = String(res.error || '')

    if (stage) captureStage.value = stage
    captureError.value = error

    if (!running) {
      stopCapturePolling()
      if (done) {
        toast.success(stage || '微信密钥获取成功')
        showKeyModal.value = false
        await refreshAll(true, false)
      } else if (error) {
        toast.fail(error)
      }
    }
  } catch (err) {
    stopCapturePolling()
    captureError.value = err instanceof Error ? err.message : String(err)
  }
}

function startCapturePolling() {
  stopCapturePolling()
  capturingKey.value = true
  captureTimer = setInterval(() => {
    void pollCaptureOnce()
  }, 1200)
}

function stopCapturePolling() {
  capturingKey.value = false
  if (captureTimer) {
    clearInterval(captureTimer)
    captureTimer = null
  }
}

async function refreshAll(probe = true, autoConnect = false) {
  loadingStatus.value = true
  try {
    const [cfg, st] = await Promise.all([wechatBridgeApi.getConfig(), wechatBridgeApi.getStatus(probe)])
    config.value = cfg
    status.value = st
    wechatTabCache.config = cfg
    wechatTabCache.status = st
    cfgWechatExportDir.value = cfg.wechatExportDir

    if (autoConnect && st.available && !st.running) {
      connecting.value = true
      try {
        status.value = await wechatBridgeApi.startSidecar()
        wechatTabCache.status = status.value
      } finally {
        connecting.value = false
      }
    }

    if (status.value?.running) {
      // Sync any already-running background capture task
      try {
        const cap = await wechatBridgeApi.getAutoCaptureStatus()
        if (cap.running) {
          captureStage.value = String(cap.stage || '正在获取密钥…')
          startCapturePolling()
        }
      } catch {
        /* ignore */
      }

      if (hasKey.value) {
        await loadRemoteSessions()
      }
    }
    wechatTabCache.loadedOnce = true
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    loadingStatus.value = false
  }
}

async function handleSaveConfig() {
  savingConfig.value = true
  try {
    const updated = await wechatBridgeApi.updateConfig({
      wechatExportDir: cfgWechatExportDir.value.trim(),
    })
    config.value = updated
    toast.success('读取组件目录已保存')
    await refreshAll(true, true)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    savingConfig.value = false
  }
}

async function handleStartSidecar() {
  connecting.value = true
  try {
    status.value = await wechatBridgeApi.startSidecar()
    if (hasKey.value) {
      await loadRemoteSessions()
    }
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    connecting.value = false
  }
}

async function handleStopSidecar() {
  await wechatBridgeApi.stopSidecar()
  status.value = await wechatBridgeApi.getStatus(false)
  remoteSessions.value = []
  wechatTabCache.status = status.value
  wechatTabCache.remoteSessions = []
  wechatTabCache.loadedOnce = false
  showAdvancedModal.value = false
  toast.success('已断开本机微信连接')
}

async function handleImportKey() {
  const key = manualKeyInput.value.trim()
  if (!key) return
  importingKey.value = true
  captureError.value = ''
  try {
    await wechatBridgeApi.importKey({ key })
    manualKeyInput.value = ''
    toast.success('密钥验证通过并已存入系统钥匙串')
    showKeyModal.value = false
    await refreshAll(true, false)
  } catch (err) {
    captureError.value = err instanceof Error ? err.message : String(err)
    toast.fail(captureError.value)
  } finally {
    importingKey.value = false
  }
}

async function handleAutoMediaKey() {
  try {
    await wechatBridgeApi.autoMediaKey()
    toast.success('高清原图与原版表情解密已就绪')
    await refreshAll(true, false)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

async function handleVerifyAccount() {
  try {
    const res = await wechatBridgeApi.verifyAccount()
    const report = String(res.report_text || res.summary || '验证通过')
    verifyReport.value = report
    toast.success('数据库校验完成')
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

async function handleStartKeyCapture() {
  if (capturingKey.value) return
  captureError.value = ''
  captureStage.value = '正在启动自动获取，请按提示完成微信登录…'
  try {
    await wechatBridgeApi.startAutoCapture('auto')
    startCapturePolling()
    // Poll once immediately so initial stage updates right away
    setTimeout(() => void pollCaptureOnce(), 400)
  } catch (err) {
    stopCapturePolling()
    captureError.value = err instanceof Error ? err.message : String(err)
    toast.fail(captureError.value)
  }
}

async function handleCancelKeyCapture() {
  try {
    await wechatBridgeApi.cancelAutoCapture()
  } finally {
    stopCapturePolling()
    captureStage.value = '已取消获取'
  }
}

async function loadRemoteSessions() {
  loadingSessions.value = true
  try {
    const [remote, links] = await Promise.all([wechatBridgeApi.listRemoteSessions(), wechatBridgeApi.listLinks()])
    remoteSessions.value = remote.sessions ?? []
    sessionLinks.value = links.links ?? []
    wechatTabCache.remoteSessions = remoteSessions.value
    wechatTabCache.sessionLinks = sessionLinks.value
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    loadingSessions.value = false
  }
}

function toggleSelectTalker(username: string) {
  const next = new Set(selectedTalkers.value)
  if (next.has(username)) next.delete(username)
  else next.add(username)
  selectedTalkers.value = next
}

function selectAllFiltered() {
  const next = new Set(selectedTalkers.value)
  for (const s of filteredRemoteSessions.value) {
    next.add(s.username)
  }
  selectedTalkers.value = next
}

function clearSelection() {
  selectedTalkers.value = new Set()
}

async function handleStartSync() {
  const talkers = Array.from(selectedTalkers.value)
  if (talkers.length === 0) {
    toast.info('请先勾选需要导入的微信会话')
    return
  }
  const byUsername = new Map(remoteSessions.value.map((s) => [s.username, s]))
  const targets = talkers.map((talker) => {
    const info = byUsername.get(talker)
    return {
      talker,
      displayName: info?.display_name,
      category: info?.category,
      mode: syncMode.value,
    }
  })
  try {
    const job = await wechatBridgeApi.startDirectSync(targets)
    syncJob.value = job
    stopSyncPolling()
    syncTimer = setInterval(async () => {
      try {
        const prevCompleted = syncJob.value?.completedSessions ?? 0
        const current = await wechatBridgeApi.getDirectSyncStatus(job.jobId)
        syncJob.value = current
        if (current.completedSessions > prevCompleted) {
          void sessionStore.loadSessions()
        }
        if (current.status !== 'running') {
          stopSyncPolling()
          await sessionStore.loadSessions()
          await loadRemoteSessions()
          if (current.status === 'completed') {
            const failed = (current.results ?? []).filter((r) => Boolean(r.error))
            if (failed.length > 0 && current.importedMessages === 0) {
              toast.fail(`导入失败：${failed[0]?.error || '未知错误'}`)
            } else if (failed.length > 0) {
              toast.info(
                `导入完成：新增 ${current.importedMessages.toLocaleString()} 条消息（${failed.length} 个会话失败）`
              )
            } else if (current.importedMessages === 0) {
              toast.success('已是最新，无需重复导入')
            } else {
              toast.success(`导入完成：新增 ${current.importedMessages.toLocaleString()} 条消息`)
            }
          } else if (current.status === 'failed') {
            toast.fail(current.error || '导入失败')
          }
        }
      } catch (err) {
        stopSyncPolling()
        toast.fail(err instanceof Error ? err.message : String(err))
      }
    }, 800)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

function stopSyncPolling() {
  if (syncTimer) {
    clearInterval(syncTimer)
    syncTimer = null
  }
}

async function handleCancelSync() {
  if (!syncJob.value) return
  await wechatBridgeApi.cancelDirectSync(syncJob.value.jobId)
  stopSyncPolling()
  toast.info('已取消导入')
}

async function handleSwitchAccount(wxid: string) {
  try {
    await wechatBridgeApi.switchAccount(wxid)
    await refreshAll(true, false)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

onMounted(() => {
  if (wechatTabCache.loadedOnce && wechatTabCache.status?.running && wechatTabCache.remoteSessions.length > 0) {
    // Only refresh lightweight session links in the background so "已导入" badges stay fresh without flashing loading
    void wechatBridgeApi
      .listLinks()
      .then((res) => {
        sessionLinks.value = res.links ?? []
        wechatTabCache.sessionLinks = sessionLinks.value
      })
      .catch(() => {})
    return
  }
  void refreshAll(true, true)
})

onBeforeUnmount(() => {
  stopCapturePolling()
  stopSyncPolling()
})

defineExpose({
  refresh: () => refreshAll(true, false),
})
</script>

<template>
  <div
    class="rounded-2xl border border-gray-200/80 bg-white p-5 shadow-sm dark:border-gray-800 dark:bg-gray-900/60"
    data-testid="wechat-import-panel"
  >
    <!-- 顶部单行标题与状态操作栏（无多余横幅与堆叠） -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="min-w-0">
        <div class="flex items-center gap-2">
          <h3 class="text-base font-semibold text-gray-900 dark:text-white">从本机微信直接导入</h3>
          <span
            class="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-medium"
            :class="
              isReady
                ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300'
                : status?.running
                  ? 'bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300'
                  : 'bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-400'
            "
          >
            <span
              class="h-1.5 w-1.5 rounded-full"
              :class="isReady ? 'bg-emerald-500' : status?.running ? 'bg-amber-500' : 'bg-gray-400'"
            />
            {{
              connecting
                ? '正在连接本机微信…'
                : isReady
                  ? '已就绪'
                  : status?.running
                    ? '待获取微信密钥'
                    : status?.available
                      ? '未连接'
                      : '未检测到读取组件'
            }}
          </span>
        </div>
        <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
          勾选好友或群聊即可增量同步聊天记录、双方头像与高清原图，无需手动导出文件
        </p>
      </div>

      <div class="flex items-center gap-1.5">
        <UButton
          v-if="!status?.running"
          size="xs"
          color="primary"
          :loading="connecting || loadingStatus"
          :disabled="!status?.available"
          @click="handleStartSidecar"
        >
          连接本机微信
        </UButton>
        <template v-else>
          <USelect
            v-if="accountOptions.length > 1"
            :model-value="currentWeChatAccount || undefined"
            size="xs"
            class="w-36"
            :items="accountOptions"
            @update:model-value="(val) => handleSwitchAccount(String(val))"
          />
          <UButton size="xs" variant="ghost" icon="i-heroicons-key" @click="showKeyModal = true">
            {{ hasKey ? '密钥管理' : '获取密钥' }}
          </UButton>
          <UButton size="xs" variant="ghost" icon="i-heroicons-cog-6-tooth" @click="showAdvancedModal = true">
            高级
          </UButton>
        </template>
      </div>
    </div>

    <!-- 未检测到组件时的清晰引导 -->
    <div
      v-if="status && !status.available"
      class="mt-4 flex items-center justify-between rounded-xl border border-dashed border-gray-300 bg-gray-50/80 px-4 py-5 text-xs text-gray-500 dark:border-gray-700 dark:bg-gray-800/40"
    >
      <span>未自动探测到本机微信读取组件，请点击右侧配置目录。</span>
      <UButton size="xs" variant="outline" @click="showAdvancedModal = true">配置组件目录</UButton>
    </div>

    <!-- 已连接但未解锁密钥时的简洁引导卡 -->
    <div
      v-else-if="status?.running && !hasKey"
      class="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-pink-200/80 bg-pink-50/40 px-4 py-5 dark:border-pink-900/40 dark:bg-pink-950/10"
    >
      <div>
        <p class="text-sm font-medium text-gray-900 dark:text-white">首次使用需授权读取本机微信数据库密钥</p>
        <p class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
          密钥仅保存在你的 macOS 系统钥匙串中，不上传云端、不落明文文件
        </p>
      </div>
      <UButton size="sm" color="primary" icon="i-heroicons-key" @click="showKeyModal = true">获取 / 导入口令</UButton>
    </div>

    <!-- 已就绪：宽敞清爽的微信会话选择与一键导入区 -->
    <div v-else-if="isReady" class="mt-4">
      <!-- 同步进度条 -->
      <div
        v-if="syncJob"
        class="mb-3 rounded-lg border border-pink-200 bg-pink-50/70 px-3 py-2 text-xs dark:border-pink-800/60 dark:bg-pink-950/20"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="font-medium text-pink-700 dark:text-pink-300">
            {{
              syncJob.status === 'running'
                ? `正在导入 (${syncJob.completedSessions}/${syncJob.totalSessions})：${syncJob.currentName} · 已读取 ${syncJob.fetchedMessages.toLocaleString()} 条 · 已入库 ${syncJob.importedMessages.toLocaleString()} 条`
                : `导入${syncJob.status === 'completed' ? '完成' : '结束'} · 共读取 ${syncJob.fetchedMessages.toLocaleString()} 条，新增入库 ${syncJob.importedMessages.toLocaleString()} 条`
            }}
          </span>
          <UButton
            v-if="syncJob.status === 'running'"
            size="xs"
            variant="ghost"
            color="error"
            @click="handleCancelSync"
          >
            取消
          </UButton>
        </div>
        <div
          v-if="syncJob.status === 'running' && syncJob.totalSessions > 0"
          class="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-pink-100 dark:bg-pink-900/40"
        >
          <div
            class="h-full bg-pink-500 transition-all duration-300"
            :style="{ width: `${Math.max(4, Math.round((syncJob.completedSessions / syncJob.totalSessions) * 100))}%` }"
          />
        </div>
      </div>

      <!-- 筛选与操作栏 -->
      <div class="flex flex-wrap items-center gap-2">
        <UInput
          v-model="searchKeyword"
          size="xs"
          icon="i-heroicons-magnifying-glass"
          class="w-52"
          placeholder="搜索微信好友或群聊…"
        />
        <div class="flex items-center gap-0.5">
          <UButton
            v-for="cat in [
              { id: 'all', label: '全部' },
              { id: 'friend', label: '好友' },
              { id: 'group', label: '群聊' },
            ] as const"
            :key="cat.id"
            size="xs"
            :variant="categoryFilter === cat.id ? 'solid' : 'ghost'"
            @click="categoryFilter = cat.id"
          >
            {{ cat.label }}
          </UButton>
        </div>

        <div class="ml-auto flex flex-wrap items-center gap-1.5">
          <UButton size="xs" variant="ghost" @click="selectAllFiltered">全选</UButton>
          <UButton size="xs" variant="ghost" @click="clearSelection">清空</UButton>
          <USelect
            v-model="syncMode"
            size="xs"
            class="w-24"
            :items="[
              { label: '增量更新', value: 'incremental' },
              { label: '全量重扫', value: 'full' },
            ]"
          />
          <UButton size="xs" variant="outline" :loading="loadingSessions" @click="loadRemoteSessions">刷新</UButton>
          <UButton
            size="xs"
            color="primary"
            icon="i-heroicons-arrow-down-tray"
            :disabled="selectedTalkers.size === 0 || syncJob?.status === 'running'"
            @click="handleStartSync"
          >
            导入已选 ({{ selectedTalkers.size }})
          </UButton>
        </div>
      </div>

      <!-- 会话列表 -->
      <div class="mt-3 max-h-[340px] overflow-y-auto rounded-xl border border-gray-200/80 dark:border-gray-700/80">
        <div v-if="filteredRemoteSessions.length === 0" class="py-12 text-center text-xs text-gray-400">
          {{ loadingSessions ? '正在读取微信会话列表…' : '未找到匹配的会话，可点击右上角「刷新」重新加载' }}
        </div>
        <label
          v-for="s in filteredRemoteSessions"
          :key="s.username"
          class="flex cursor-pointer items-center justify-between border-b border-gray-100 px-3.5 py-2.5 text-xs last:border-b-0 hover:bg-gray-50 dark:border-gray-800 dark:hover:bg-gray-800/40"
        >
          <div class="flex min-w-0 items-center gap-2.5">
            <input
              type="checkbox"
              :checked="selectedTalkers.has(s.username)"
              class="rounded border-gray-300 text-pink-500"
              @change="toggleSelectTalker(s.username)"
            />
            <span class="truncate font-medium text-gray-800 dark:text-gray-200">{{ s.display_name }}</span>
            <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] text-gray-500 dark:bg-gray-800">
              {{ s.category === 'group' ? '群聊' : s.category === 'friend' ? '好友' : '公众号' }}
            </span>
            <span
              v-if="linkByTalker.has(s.username)"
              class="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300"
            >
              已导入
            </span>
          </div>
          <span class="shrink-0 tabular-nums text-gray-400">{{ s.message_count ?? '-' }} 条</span>
        </label>
      </div>
    </div>

    <!-- 弹窗一：微信密钥管理（不占主页面空间） -->
    <UModal v-model:open="showKeyModal" :ui="{ content: 'max-w-xl' }">
      <template #content>
        <div class="bg-white p-5 dark:bg-gray-900">
          <div class="flex items-center justify-between border-b border-gray-100 pb-3 dark:border-gray-800">
            <div>
              <h3 class="text-sm font-semibold text-gray-900 dark:text-white">微信数据库密钥管理</h3>
              <p class="mt-0.5 text-xs text-gray-500">
                当前状态：{{ hasKey ? '已解锁并存入 macOS 钥匙串' : '尚未配置密钥' }}
              </p>
            </div>
            <UButton icon="i-heroicons-x-mark" size="xs" variant="ghost" @click="showKeyModal = false" />
          </div>

          <div class="mt-4 space-y-4">
            <!-- 方式一：自动获取 -->
            <div class="rounded-xl border border-gray-200 bg-gray-50 p-3.5 dark:border-gray-700 dark:bg-gray-800/40">
              <p class="text-xs font-semibold text-gray-800 dark:text-gray-200">方式一：一键自动获取</p>
              <p class="mt-1 text-[11px] text-gray-500">
                点击后会拉起微信并监听登录完成后的数据库解密密钥；若弹出系统权限提示请允许。
                <span v-if="status?.externalAppRunning" class="text-amber-600 dark:text-amber-400">
                  （检测到 WeChatExport 正在运行，请避免两端同时点击获取）
                </span>
              </p>
              <div class="mt-3 flex flex-wrap items-center gap-2">
                <UButton
                  size="xs"
                  color="primary"
                  icon="i-heroicons-key"
                  :loading="capturingKey"
                  @click="handleStartKeyCapture"
                >
                  一键自动获取
                </UButton>
                <UButton v-if="capturingKey" size="xs" color="error" variant="soft" @click="handleCancelKeyCapture">
                  取消获取
                </UButton>
                <UButton size="xs" variant="outline" @click="handleAutoMediaKey">解锁高清原图与表情</UButton>
              </div>
              <p v-if="captureStage" class="mt-2 text-xs text-gray-600 dark:text-gray-300">{{ captureStage }}</p>
              <p v-if="captureError" class="mt-2 text-xs text-red-600 dark:text-red-400">{{ captureError }}</p>
            </div>

            <!-- 方式二：手动粘贴 -->
            <div class="rounded-xl border border-gray-200 bg-gray-50 p-3.5 dark:border-gray-700 dark:bg-gray-800/40">
              <p class="text-xs font-semibold text-gray-800 dark:text-gray-200">方式二：手动粘贴 64 位十六进制密钥</p>
              <div class="mt-2.5 flex items-center gap-2">
                <UInput
                  v-model="manualKeyInput"
                  type="password"
                  size="xs"
                  class="w-full flex-1"
                  placeholder="粘贴 64 位十六进制密钥（验证通过后写入钥匙串）"
                />
                <UButton size="xs" color="primary" :loading="importingKey" @click="handleImportKey">验证存入</UButton>
              </div>
            </div>
          </div>
        </div>
      </template>
    </UModal>

    <!-- 弹窗二：高级诊断与组件目录 -->
    <UModal v-model:open="showAdvancedModal" :ui="{ content: 'max-w-lg' }">
      <template #content>
        <div class="bg-white p-5 dark:bg-gray-900">
          <div class="flex items-center justify-between border-b border-gray-100 pb-3 dark:border-gray-800">
            <h3 class="text-sm font-semibold text-gray-900 dark:text-white">微信读取组件与高级诊断</h3>
            <UButton icon="i-heroicons-x-mark" size="xs" variant="ghost" @click="showAdvancedModal = false" />
          </div>

          <div class="mt-4 space-y-4 text-xs">
            <div>
              <label class="mb-1 block font-medium text-gray-700 dark:text-gray-300">
                本地 wechat-export 组件目录（留空自动探测）
              </label>
              <div class="flex items-center gap-2">
                <UInput
                  v-model="cfgWechatExportDir"
                  size="xs"
                  class="w-full flex-1"
                  :placeholder="config?.resolvedWeChatExportDir || '自动探测本机 wechat-export 目录'"
                />
                <UButton size="xs" color="primary" :loading="savingConfig" @click="handleSaveConfig">保存</UButton>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2 border-t border-gray-100 pt-3 dark:border-gray-800">
              <UButton v-if="status?.running" size="xs" variant="outline" @click="handleVerifyAccount">
                校验数据库完整性
              </UButton>
              <UButton v-if="status?.running" size="xs" variant="outline" @click="refreshAll(true, false)">
                刷新连接状态
              </UButton>
              <UButton v-if="status?.running" size="xs" color="error" variant="soft" @click="handleStopSidecar">
                断开本机微信连接
              </UButton>
            </div>

            <pre
              v-if="verifyReport"
              class="max-h-40 overflow-auto rounded-lg bg-gray-100 p-2.5 font-mono text-[11px] text-gray-700 dark:bg-gray-800 dark:text-gray-300"
              >{{ verifyReport }}</pre
            >
          </div>
        </div>
      </template>
    </UModal>
  </div>
</template>
