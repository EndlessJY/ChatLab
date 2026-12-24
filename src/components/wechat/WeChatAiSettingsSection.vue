<script setup lang="ts">
/**
 * Unified AI settings section inside ChatLab's native AI Settings tab:
 * - Annual Recap Map-Reduce deep-read engine (`agy` CLI or reuse ChatLab's default LLM)
 * - Local MLX Whisper voice-to-text model
 */

import { computed, onMounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { useLLMStore } from '@/stores/llm'
import { useToast } from '@/composables/useToast'
import { wechatBridgeApi, type WeChatBridgeConfig } from '@/services/wechat-bridge'

const emit = defineEmits<{
  'config-changed': []
}>()

const toast = useToast()
const llmStore = useLLMStore()
const { configs, defaultAssistant, fastModel } = storeToRefs(llmStore)

const loading = ref(false)
const saving = ref(false)
const config = ref<WeChatBridgeConfig | null>(null)

const aiProvider = ref<'agy_cli' | 'chatlab_llm'>('agy_cli')
const aiMainModel = ref('gemini-4-neon-high')
const aiMapModel = ref('gemini-4-hydrogen-medium')
const whisperModel = ref('mlx-community/whisper-large-v3-turbo')

const activeDefaultAssistantLabel = computed(() => {
  const sel = defaultAssistant.value
  if (!sel?.configId) return '未配置（请先在上方「模型服务」与「默认模型」中设置）'
  const cfg = configs.value.find((c) => c.id === sel.configId)
  return cfg ? `${cfg.name} · ${sel.modelId || cfg.model}` : sel.modelId || '已配置'
})

const activeFastModelLabel = computed(() => {
  const sel = fastModel.value
  if (!sel?.configId) return '跟随默认助手模型'
  const cfg = configs.value.find((c) => c.id === sel.configId)
  return cfg ? `${cfg.name} · ${sel.modelId || cfg.model}` : sel.modelId || '跟随默认助手模型'
})

async function loadConfig() {
  loading.value = true
  try {
    const cfg = await wechatBridgeApi.getConfig()
    config.value = cfg
    aiProvider.value = cfg.aiProvider
    aiMainModel.value = cfg.aiMainModel || 'gemini-4-neon-high'
    aiMapModel.value = cfg.aiMapModel || 'gemini-4-hydrogen-medium'
    whisperModel.value = cfg.whisperModel || 'mlx-community/whisper-large-v3-turbo'
  } catch {
    /* ignore in web-only mode */
  } finally {
    loading.value = false
  }
}

async function handleSave() {
  saving.value = true
  try {
    const updated = await wechatBridgeApi.updateConfig({
      aiProvider: aiProvider.value,
      aiMainModel: aiMainModel.value.trim() || 'gemini-4-neon-high',
      aiMapModel: aiMapModel.value.trim() || 'gemini-4-hydrogen-medium',
      whisperModel: whisperModel.value.trim() || 'mlx-community/whisper-large-v3-turbo',
    })
    config.value = updated
    emit('config-changed')
    toast.success('精读与语音转写 AI 设置已保存')
  } catch (err) {
    toast.fail(err instanceof Error ? err.message : String(err))
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void loadConfig()
})
</script>

<template>
  <div>
    <div class="mb-3 flex items-center justify-between">
      <h4 class="flex items-center gap-2 text-sm font-semibold text-gray-900 dark:text-white">
        <UIcon name="i-heroicons-sparkles" class="h-4 w-4 text-pink-500" />
        年度精读与语音转写
      </h4>
      <UButton size="xs" color="primary" :loading="saving" :disabled="loading" @click="handleSave">保存</UButton>
    </div>

    <div class="space-y-5 rounded-lg border border-gray-200 bg-gray-50 p-4 dark:border-gray-700 dark:bg-gray-800/50">
      <!-- 1. 年度记忆画册 AI 全量分段精读引擎 -->
      <div class="space-y-3">
        <div>
          <p class="text-sm font-medium text-gray-900 dark:text-white">年度画册 AI 深度精读</p>
          <p class="text-xs text-gray-500 dark:text-gray-400">
            用于年度记忆画册的长对话分段精读与文稿生成；本机 agy CLI：
            <span :class="config?.agyAvailable ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600'">
              {{ config?.agyAvailable ? '✓ 可用' : '未检测到' }}
            </span>
          </p>
        </div>

        <div>
          <span class="mb-1 block text-xs text-gray-400 dark:text-gray-500">精读模型来源</span>
          <USelect
            v-model="aiProvider"
            :items="[
              { label: '本机 agy CLI（推荐，免配置 API Key）', value: 'agy_cli' },
              { label: '复用上方 ChatLab+ 默认模型', value: 'chatlab_llm' },
            ]"
            :ui="{ content: 'z-[200]' }"
            class="w-full"
            size="sm"
          />
        </div>

        <div v-if="aiProvider === 'agy_cli'" class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <span class="mb-1 block text-xs text-gray-400 dark:text-gray-500">主模型（最终成稿）</span>
            <UInput v-model="aiMainModel" size="sm" class="w-full" placeholder="gemini-4-neon-high" />
          </div>
          <div>
            <span class="mb-1 block text-xs text-gray-400 dark:text-gray-500">分段模型（批量提炼）</span>
            <UInput v-model="aiMapModel" size="sm" class="w-full" placeholder="gemini-4-hydrogen-medium" />
          </div>
        </div>

        <div
          v-else
          class="rounded-md border border-gray-200/80 bg-white px-3 py-2.5 text-xs text-gray-600 dark:border-gray-700 dark:bg-gray-900/60 dark:text-gray-300"
        >
          <p>
            <span class="text-gray-400">主模型（默认助手）：</span>
            <span class="font-medium text-gray-900 dark:text-white">{{ activeDefaultAssistantLabel }}</span>
          </p>
          <p class="mt-1">
            <span class="text-gray-400">分段模型（快速模型）：</span>
            <span class="font-medium text-gray-900 dark:text-white">{{ activeFastModelLabel }}</span>
          </p>
        </div>
      </div>

      <div class="border-t border-gray-200/70 dark:border-gray-700/70" />

      <!-- 2. 本地 Whisper 语音转文字模型 -->
      <div>
        <div class="mb-2">
          <p class="text-sm font-medium text-gray-900 dark:text-white">Whisper 语音转文字模型（本地 MLX）</p>
          <p class="text-xs text-gray-500 dark:text-gray-400">
            用于聊天记录中微信 SILK 语音消息的离线按需转写，转写结果自动缓存
          </p>
        </div>
        <UInput v-model="whisperModel" size="sm" class="w-full" placeholder="mlx-community/whisper-large-v3-turbo" />
      </div>
    </div>
  </div>
</template>
