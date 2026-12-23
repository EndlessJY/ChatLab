<script setup lang="ts">
/**
 * FTS5 Full-Text Search & Multi-Dimensional Filter Panel.
 * Searches across current session or all sessions using ChatLab's isolated local FTS5 index.
 */

import { onMounted, ref } from 'vue'
import { MessageType } from '@openchatlab/shared-types'
import { formatDateTime } from '@/utils/dateFormat'
import { wechatBridgeApi, type FtsIndexStatus, type FtsSearchHit } from '@/services/wechat-bridge'

const props = defineProps<{
  sessionId?: string | null
}>()

const emit = defineEmits<{
  (e: 'jump-to-message', payload: { sessionId: string; messageId: number; keyword: string }): void
}>()

const status = ref<FtsIndexStatus | null>(null)
const building = ref(false)
const searching = ref(false)
const queryText = ref('')
const senderFilter = ref('')
const typeFilter = ref<string>('all')
const scopeAllSessions = ref(false)
const hits = ref<FtsSearchHit[]>([])
const total = ref(0)
const tookMs = ref(0)

const typeOptions = [
  { label: '全部类型', value: 'all' },
  { label: '文本', value: String(MessageType.TEXT) },
  { label: '语音/转写', value: String(MessageType.VOICE) },
  { label: '图片', value: String(MessageType.IMAGE) },
  { label: '链接/分享', value: String(MessageType.LINK) },
  { label: '文件', value: String(MessageType.FILE) },
]

async function refreshStatus() {
  try {
    status.value = await wechatBridgeApi.getFtsStatus()
  } catch {
    status.value = null
  }
}

async function handleBuildIndex() {
  building.value = true
  try {
    status.value = await wechatBridgeApi.buildFtsIndex(
      scopeAllSessions.value || !props.sessionId ? undefined : [props.sessionId]
    )
    if (queryText.value.trim()) {
      await handleSearch()
    }
  } finally {
    building.value = false
  }
}

async function handleSearch() {
  searching.value = true
  try {
    const res = await wechatBridgeApi.searchFts({
      q: queryText.value.trim(),
      sessionId: scopeAllSessions.value ? undefined : props.sessionId || undefined,
      sender: senderFilter.value.trim() || undefined,
      type: typeFilter.value === 'all' ? undefined : Number(typeFilter.value),
      limit: 60,
    })
    hits.value = res.hits
    total.value = res.total
    tookMs.value = res.tookMs
  } finally {
    searching.value = false
  }
}

onMounted(() => {
  void refreshStatus()
})
</script>

<template>
  <div class="flex h-full flex-col gap-3 p-3">
    <div
      class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-gray-50 px-3 py-2 text-xs dark:bg-gray-800/50"
    >
      <div class="text-gray-600 dark:text-gray-300">
        <span class="font-medium">FTS5 全文索引：</span>
        <span v-if="status?.ready">
          已索引 {{ status.indexedSessions }} 个会话 / {{ status.indexedMessages }} 条消息
        </span>
        <span v-else>尚未建立索引</span>
      </div>
      <div class="flex items-center gap-2">
        <label class="flex items-center gap-1 text-gray-500">
          <input v-model="scopeAllSessions" type="checkbox" class="rounded" />
          跨会话全库检索
        </label>
        <UButton size="xs" variant="soft" color="primary" :loading="building" @click="handleBuildIndex">
          {{ status?.ready ? '更新索引' : '构建索引' }}
        </UButton>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <UInput
        v-model="queryText"
        size="xs"
        class="min-w-[180px] flex-1"
        placeholder="输入任意中文/英文关键词（回车搜索）…"
        @keyup.enter="handleSearch"
      />
      <UInput v-model="senderFilter" size="xs" class="w-32" placeholder="发送者筛选" @keyup.enter="handleSearch" />
      <USelect v-model="typeFilter" size="xs" class="w-28" :items="typeOptions" />
      <UButton size="xs" color="primary" :loading="searching" @click="handleSearch">FTS5 检索</UButton>
    </div>

    <div v-if="hits.length > 0" class="text-xs text-gray-500">
      命中 {{ total }} 条（耗时 {{ tookMs }}ms，点击任意结果定位上下文）
    </div>

    <div class="min-h-0 flex-1 overflow-y-auto rounded-lg border border-gray-200 dark:border-gray-700">
      <div v-if="hits.length === 0" class="py-10 text-center text-xs text-gray-400">
        {{ status?.ready ? '输入关键词执行毫秒级 FTS5 全文检索' : '请先点击「构建索引」建立本地 FTS5 索引' }}
      </div>
      <button
        v-for="hit in hits"
        :key="`${hit.sessionId}:${hit.messageId}`"
        type="button"
        class="block w-full border-b border-gray-100 px-3 py-2 text-left transition hover:bg-pink-50/50 dark:border-gray-800 dark:hover:bg-pink-950/20"
        @click="emit('jump-to-message', { sessionId: hit.sessionId, messageId: hit.messageId, keyword: queryText })"
      >
        <div class="flex items-center justify-between text-[11px] text-gray-500">
          <span class="font-medium text-gray-700 dark:text-gray-200">
            {{ hit.senderName }}
            <span v-if="scopeAllSessions" class="ml-1 font-normal text-gray-400">· {{ hit.sessionName }}</span>
          </span>
          <span>{{ formatDateTime(hit.ts) }}</span>
        </div>
        <p class="mt-1 line-clamp-2 text-xs text-gray-700 dark:text-gray-300">{{ hit.snippet }}</p>
      </button>
    </div>
  </div>
</template>
