<script setup lang="ts">
/**
 * Multi-Step Batch Export Center Modal.
 * Step 1: Select conversations (multi-select, search, type filter)
 * Step 2: Select time range (All Time / Last Year / Last 30d / Custom) + Format (7 formats) + Directory
 * Step 3: Live progress & one-click reveal output folder
 */

import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useSessionStore } from '@/stores/session'
import { useSettingsStore } from '@/stores/settings'
import { useToast } from '@/composables/useToast'
import { wechatBridgeApi, type BatchExportFormat, type BatchExportJob } from '@/services/wechat-bridge'

const open = defineModel<boolean>({ default: false })

const props = defineProps<{
  defaultSessionId?: string | null
}>()

const sessionStore = useSessionStore()
const settingsStore = useSettingsStore()
const toast = useToast()

const step = ref<1 | 2 | 3>(1)
const searchKw = ref('')
const chatTypeFilter = ref<'all' | 'private' | 'group'>('all')
const selectedIds = ref<Set<string>>(new Set())

const timeMode = ref<'all' | 'year' | '30d' | 'custom'>('all')
const startDateStr = ref('')
const endDateStr = ref('')
const format = ref<BatchExportFormat>('html')
const outDir = ref('')

const job = ref<BatchExportJob | null>(null)
let pollTimer: ReturnType<typeof setInterval> | null = null

const formatOptions: Array<{ value: BatchExportFormat; label: string; desc: string }> = [
  { value: 'html', label: '高颜值离线 HTML', desc: '单页气泡排版、日期分隔、可直接打印' },
  { value: 'pdf', label: 'PDF 文档', desc: '桌面端原生排版渲染 A4 PDF' },
  { value: 'md', label: 'Markdown (.md)', desc: '按日期分节，适合知识库/Obsidian 归档' },
  { value: 'jsonl', label: 'ChatLab JSONL', desc: '标准 v0.0.2 交换格式，支持无损重导入' },
  { value: 'json', label: 'JSON (.json)', desc: '完整结构化元信息与消息数组' },
  { value: 'csv', label: 'CSV 表格 (.csv)', desc: 'UTF-8 BOM，Excel 直接打开不乱码' },
  { value: 'txt', label: '纯文本 (.txt)', desc: '最轻量的通用时间线文本格式' },
]

const filteredSessions = computed(() => {
  const kw = searchKw.value.trim().toLowerCase()
  return sessionStore.sessions.filter((s) => {
    if (chatTypeFilter.value !== 'all' && s.type !== chatTypeFilter.value) return false
    if (!kw) return true
    return s.name.toLowerCase().includes(kw) || s.id.toLowerCase().includes(kw)
  })
})

watch(
  open,
  (isOpen) => {
    if (isOpen) {
      step.value = 1
      job.value = null
      stopPolling()
      if (props.defaultSessionId) {
        selectedIds.value = new Set([props.defaultSessionId])
      } else if (selectedIds.value.size === 0 && sessionStore.currentSessionId) {
        selectedIds.value = new Set([sessionStore.currentSessionId])
      }
    } else {
      stopPolling()
    }
  },
  { immediate: true }
)

function toggleId(id: string) {
  const next = new Set(selectedIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selectedIds.value = next
}

function selectAllFiltered() {
  const next = new Set(selectedIds.value)
  for (const s of filteredSessions.value) next.add(s.id)
  selectedIds.value = next
}

function clearAll() {
  selectedIds.value = new Set()
}

function computeTimeWindow(): { allTime: boolean; startTs?: number; endTs?: number } {
  if (timeMode.value === 'all') return { allTime: true }
  const nowSec = Math.floor(Date.now() / 1000)
  if (timeMode.value === '30d') {
    return { allTime: false, startTs: nowSec - 30 * 86_400, endTs: nowSec }
  }
  if (timeMode.value === 'year') {
    return { allTime: false, startTs: nowSec - 365 * 86_400, endTs: nowSec }
  }
  const startTs = startDateStr.value ? Math.floor(Date.parse(`${startDateStr.value}T00:00:00+08:00`) / 1000) : undefined
  const endTs = endDateStr.value ? Math.floor(Date.parse(`${endDateStr.value}T23:59:59+08:00`) / 1000) : undefined
  return { allTime: false, startTs, endTs }
}

async function handleStartExport() {
  if (selectedIds.value.size === 0) {
    toast.fail('请先选择至少一个会话')
    return
  }
  step.value = 3
  const tw = computeTimeWindow()
  try {
    const started = await wechatBridgeApi.startBatchExport({
      sessionIds: [...selectedIds.value],
      format: format.value,
      allTime: tw.allTime,
      startTs: tw.startTs,
      endTs: tw.endTs,
      outDir: outDir.value.trim() || undefined,
      timezone: settingsStore.timezone,
    })
    job.value = started
    stopPolling()
    pollTimer = setInterval(async () => {
      try {
        const cur = await wechatBridgeApi.getBatchExportStatus(started.jobId)
        job.value = cur
        if (cur.status !== 'running') {
          stopPolling()
          if (cur.status === 'completed') {
            toast.success(`批量导出完成，共生成 ${cur.files.filter((f) => !f.error).length} 个文件`)
          } else if (cur.error) {
            toast.fail(cur.error)
          }
        }
      } catch {
        stopPolling()
      }
    }, 600)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

async function handleCancel() {
  if (!job.value) return
  await wechatBridgeApi.cancelBatchExport(job.value.jobId)
}

async function handleOpenPath(target: string) {
  try {
    await wechatBridgeApi.openLocalPath(target)
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  }
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

onBeforeUnmount(stopPolling)
</script>

<template>
  <UModal v-model:open="open" :ui="{ content: 'max-w-3xl' }">
    <template #content>
      <div class="flex max-h-[85vh] flex-col overflow-hidden bg-white dark:bg-page-dark">
        <!-- Header -->
        <div class="flex items-center justify-between border-b border-gray-200 px-5 py-3.5 dark:border-gray-700">
          <div>
            <h2 class="text-base font-semibold text-gray-900 dark:text-white">分步式批量多格式导出中心</h2>
            <p class="text-xs text-gray-500">
              1. 选择会话 → 2. 时间范围（含全部时间）与格式 → 3. 批量导出（当前时区：{{ settingsStore.timezone }}）
            </p>
          </div>
          <UButton icon="i-heroicons-x-mark" variant="ghost" size="xs" @click="open = false" />
        </div>

        <!-- Step Indicator -->
        <div class="flex items-center gap-4 border-b border-gray-100 px-5 py-2.5 text-xs dark:border-gray-800">
          <span :class="step === 1 ? 'font-semibold text-pink-600' : 'text-gray-400'">
            ① 选择会话 ({{ selectedIds.size }})
          </span>
          <span class="text-gray-300">→</span>
          <span :class="step === 2 ? 'font-semibold text-pink-600' : 'text-gray-400'">② 时间范围与格式</span>
          <span class="text-gray-300">→</span>
          <span :class="step === 3 ? 'font-semibold text-pink-600' : 'text-gray-400'">③ 批量导出结果</span>
        </div>

        <!-- Body -->
        <div class="flex-1 overflow-y-auto p-5">
          <!-- Step 1 -->
          <div v-if="step === 1" class="space-y-3">
            <div class="flex flex-wrap items-center gap-2">
              <UInput v-model="searchKw" size="xs" class="w-56" placeholder="搜索已导入的会话…" />
              <UButton
                v-for="t in [
                  { id: 'all', label: '全部' },
                  { id: 'private', label: '私聊' },
                  { id: 'group', label: '群聊' },
                ] as const"
                :key="t.id"
                size="xs"
                :variant="chatTypeFilter === t.id ? 'solid' : 'ghost'"
                @click="chatTypeFilter = t.id"
              >
                {{ t.label }}
              </UButton>
              <div class="ml-auto flex gap-1">
                <UButton size="xs" variant="ghost" @click="selectAllFiltered">全选</UButton>
                <UButton size="xs" variant="ghost" @click="clearAll">清空</UButton>
              </div>
            </div>

            <div class="max-h-72 overflow-y-auto rounded-lg border border-gray-200 dark:border-gray-700">
              <label
                v-for="s in filteredSessions"
                :key="s.id"
                class="flex cursor-pointer items-center justify-between border-b border-gray-100 px-3 py-2 text-xs last:border-b-0 hover:bg-gray-50 dark:border-gray-800 dark:hover:bg-gray-800/40"
              >
                <div class="flex items-center gap-2.5">
                  <input
                    type="checkbox"
                    :checked="selectedIds.has(s.id)"
                    class="rounded border-gray-300 text-pink-500"
                    @change="toggleId(s.id)"
                  />
                  <span class="font-medium text-gray-800 dark:text-gray-200">{{ s.name }}</span>
                  <span class="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] text-gray-500 dark:bg-gray-800">
                    {{ s.type === 'group' ? '群聊' : '私聊' }}
                  </span>
                </div>
                <span class="text-gray-400">{{ s.messageCount }} 条</span>
              </label>
            </div>
          </div>

          <!-- Step 2 -->
          <div v-else-if="step === 2" class="space-y-5">
            <div>
              <p class="mb-2 text-xs font-semibold text-gray-700 dark:text-gray-200">时间范围</p>
              <div class="flex flex-wrap gap-2">
                <UButton
                  v-for="opt in [
                    { id: 'all', label: '全部时间' },
                    { id: 'year', label: '近一年 (365天)' },
                    { id: '30d', label: '近 30 天' },
                    { id: 'custom', label: '自定义日期范围' },
                  ] as const"
                  :key="opt.id"
                  size="xs"
                  :variant="timeMode === opt.id ? 'solid' : 'outline'"
                  @click="timeMode = opt.id"
                >
                  {{ opt.label }}
                </UButton>
              </div>
              <div v-if="timeMode === 'custom'" class="mt-2.5 flex items-center gap-2 text-xs">
                <input
                  v-model="startDateStr"
                  type="date"
                  class="rounded border border-gray-300 px-2 py-1 dark:border-gray-700 dark:bg-gray-800"
                />
                <span>至</span>
                <input
                  v-model="endDateStr"
                  type="date"
                  class="rounded border border-gray-300 px-2 py-1 dark:border-gray-700 dark:bg-gray-800"
                />
              </div>
            </div>

            <div>
              <p class="mb-2 text-xs font-semibold text-gray-700 dark:text-gray-200">导出格式（7 种）</p>
              <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <button
                  v-for="opt in formatOptions"
                  :key="opt.value"
                  type="button"
                  class="rounded-lg border p-2.5 text-left transition"
                  :class="
                    format === opt.value
                      ? 'border-pink-500 bg-pink-50/70 dark:bg-pink-950/20'
                      : 'border-gray-200 hover:border-gray-300 dark:border-gray-700'
                  "
                  @click="format = opt.value"
                >
                  <div class="text-xs font-semibold text-gray-900 dark:text-white">{{ opt.label }}</div>
                  <div class="mt-0.5 text-[11px] text-gray-500">{{ opt.desc }}</div>
                </button>
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-semibold text-gray-700 dark:text-gray-200">
                输出目录（留空默认桌面 ChatLabExports）
              </label>
              <UInput v-model="outDir" size="xs" placeholder="~/Desktop/ChatLabExports" />
            </div>
          </div>

          <!-- Step 3 -->
          <div v-else class="space-y-4">
            <div
              v-if="job"
              class="rounded-lg border border-gray-200 bg-gray-50 p-4 dark:border-gray-700 dark:bg-gray-800/40"
            >
              <div class="flex items-center justify-between text-xs">
                <span class="font-semibold text-gray-900 dark:text-white">
                  {{
                    job.status === 'running'
                      ? `正在导出 (${job.completedSessions}/${job.totalSessions})：${job.currentSessionName}`
                      : `导出完成 (${job.completedSessions}/${job.totalSessions})`
                  }}
                </span>
                <div class="flex gap-2">
                  <UButton
                    v-if="job.status === 'running'"
                    size="xs"
                    color="error"
                    variant="ghost"
                    @click="handleCancel"
                  >
                    取消
                  </UButton>
                  <UButton
                    v-if="job.outDir"
                    size="xs"
                    color="primary"
                    variant="soft"
                    icon="i-heroicons-folder-open"
                    @click="handleOpenPath(job.outDir)"
                  >
                    打开导出目录
                  </UButton>
                </div>
              </div>
              <p class="mt-1 text-[11px] text-gray-500">{{ job.outDir }}</p>
            </div>

            <div
              v-if="job?.files?.length"
              class="max-h-60 overflow-y-auto rounded-lg border border-gray-200 dark:border-gray-700"
            >
              <div
                v-for="f in job.files"
                :key="f.sessionId"
                class="flex items-center justify-between border-b border-gray-100 px-3 py-2 text-xs last:border-b-0 dark:border-gray-800"
              >
                <div class="min-w-0">
                  <p class="truncate font-medium text-gray-800 dark:text-gray-200">{{ f.sessionName }}</p>
                  <p v-if="f.error" class="text-[11px] text-red-500">{{ f.error }}</p>
                  <p v-else class="truncate text-[11px] text-gray-500">{{ f.messageCount }} 条 · {{ f.filePath }}</p>
                </div>
                <UButton v-if="f.filePath && !f.error" size="xs" variant="ghost" @click="handleOpenPath(f.filePath)">
                  定位文件
                </UButton>
              </div>
            </div>
          </div>
        </div>

        <!-- Footer -->
        <div class="flex items-center justify-between border-t border-gray-200 px-5 py-3 dark:border-gray-700">
          <UButton v-if="step === 2" size="xs" variant="outline" @click="step = 1">上一步</UButton>
          <UButton v-else-if="step === 3" size="xs" variant="outline" @click="step = 1">再导出一批</UButton>
          <span v-else />

          <div class="flex gap-2">
            <UButton size="xs" variant="ghost" @click="open = false">关闭</UButton>
            <UButton v-if="step === 1" size="xs" color="primary" :disabled="selectedIds.size === 0" @click="step = 2">
              下一步：配置时间与格式
            </UButton>
            <UButton
              v-else-if="step === 2"
              size="xs"
              color="primary"
              icon="i-heroicons-arrow-down-tray"
              @click="handleStartExport"
            >
              开始批量导出 ({{ selectedIds.size }} 个会话)
            </UButton>
          </div>
        </div>
      </div>
    </template>
  </UModal>
</template>
