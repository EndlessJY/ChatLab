<script setup lang="ts">
/**
 * WeChat 4.x Rich Media renderer inside ChatRecord bubbles:
 * - Decrypted HD images (.dat V2 / wxgf) with click-to-zoom lightbox
 * - Animated GIFs / custom stickers at original frame rate
 * - SILK voice playback (decoded WAV) + on-demand Whisper transcription
 * - Floating modal video player with HTTP Range seeking
 */

import { computed, ref } from 'vue'
import { MessageType } from '@openchatlab/shared-types'
import {
  buildBridgeMediaUrl,
  getCachedSessionMediaMeta,
  getCachedVoiceTranscript,
  isSessionLinkedToWeChat,
  wechatBridgeApi,
} from '@/services/wechat-bridge'

const props = defineProps<{
  sessionId: string
  messageId: number
  messageType: number
  platformMessageId?: string | null
  content?: string
}>()

const imgFailed = ref(false)
const lightboxOpen = ref(false)
const videoOpen = ref(false)
const transcribing = ref(false)
const transcribeError = ref('')
const localTranscript = ref('')

const linked = computed(() => isSessionLinkedToWeChat(props.sessionId))
const mediaMeta = computed(() => getCachedSessionMediaMeta(props.sessionId, props.platformMessageId))
const cachedTranscript = computed(() => getCachedVoiceTranscript(props.sessionId, props.platformMessageId))
const effectiveTranscript = computed(() => localTranscript.value || cachedTranscript.value?.text || '')

const isImage = computed(() => props.messageType === MessageType.IMAGE)
const isSticker = computed(() => props.messageType === MessageType.EMOJI)
const isVoice = computed(() => props.messageType === MessageType.VOICE)
const isVideo = computed(() => props.messageType === MessageType.VIDEO)

const canRenderMedia = computed(
  () =>
    linked.value &&
    Boolean(props.platformMessageId) &&
    (isImage.value || isSticker.value || isVoice.value || isVideo.value)
)

const mediaSrc = computed(() => {
  if (!canRenderMedia.value || !props.platformMessageId) return ''
  const kind = isImage.value ? 'image' : isSticker.value ? 'sticker' : isVoice.value ? 'voice' : 'video'
  return buildBridgeMediaUrl({
    sessionId: props.sessionId,
    platformMessageId: props.platformMessageId,
    kind,
  })
})

async function handleTranscribeVoice() {
  if (!props.platformMessageId || transcribing.value) return
  transcribing.value = true
  transcribeError.value = ''
  try {
    const res = await wechatBridgeApi.transcribeVoice({
      sessionId: props.sessionId,
      platformMessageId: props.platformMessageId,
      messageId: props.messageId,
      writeBackToDb: true,
    })
    localTranscript.value = res.entry.text
  } catch (err) {
    transcribeError.value = err instanceof Error ? err.message : String(err)
  } finally {
    transcribing.value = false
  }
}
</script>

<template>
  <div v-if="canRenderMedia" class="mt-2">
    <!-- 高清原图 / GIF / wxgf -->
    <template v-if="(isImage || isSticker) && !imgFailed">
      <button
        type="button"
        class="group relative block overflow-hidden rounded-xl border border-gray-200/70 bg-black/5 transition hover:opacity-95 dark:border-gray-700/70"
        @click="lightboxOpen = true"
      >
        <img
          :src="mediaSrc"
          :alt="isSticker ? '表情包' : '图片'"
          :class="isSticker ? 'max-h-36 max-w-36 object-contain' : 'max-h-64 max-w-xs object-cover'"
          loading="lazy"
          @error="imgFailed = true"
        />
      </button>

      <UModal v-model:open="lightboxOpen" :ui="{ content: 'max-w-4xl bg-black/90 p-2' }">
        <template #content>
          <div class="relative flex max-h-[85vh] items-center justify-center">
            <img :src="mediaSrc" alt="原图预览" class="max-h-[82vh] max-w-full rounded-lg object-contain" />
            <UButton
              icon="i-heroicons-x-mark"
              size="sm"
              color="neutral"
              variant="solid"
              class="absolute right-2 top-2"
              @click="lightboxOpen = false"
            />
          </div>
        </template>
      </UModal>
    </template>

    <!-- SILK 语音播放 + Whisper 转写 -->
    <template v-else-if="isVoice">
      <div class="flex flex-col gap-1.5 rounded-xl bg-white/70 p-2 dark:bg-gray-900/50">
        <div class="flex items-center gap-2">
          <audio :src="mediaSrc" controls preload="none" class="h-8 max-w-[240px]" />
          <UButton
            size="xs"
            variant="soft"
            color="primary"
            :loading="transcribing"
            icon="i-heroicons-sparkles"
            @click="handleTranscribeVoice"
          >
            {{ effectiveTranscript ? '重转' : 'Whisper 转文字' }}
          </UButton>
        </div>
        <p v-if="effectiveTranscript" class="text-xs leading-relaxed text-gray-700 dark:text-gray-200">
          {{ effectiveTranscript }}
        </p>
        <p v-else-if="transcribeError" class="text-xs text-red-500">
          {{ transcribeError }}
        </p>
      </div>
    </template>

    <!-- 视频浮窗播放（支持 Range 拖动） -->
    <template v-else-if="isVideo">
      <div
        class="flex items-center gap-2 rounded-xl border border-gray-200/70 bg-white/70 px-3 py-2 dark:border-gray-700 dark:bg-gray-900/50"
      >
        <UIcon name="i-heroicons-film" class="h-5 w-5 text-pink-500" />
        <span class="text-xs text-gray-600 dark:text-gray-300">
          {{ mediaMeta?.filename || '微信视频' }}
        </span>
        <UButton size="xs" color="primary" variant="soft" icon="i-heroicons-play" @click="videoOpen = true">
          浮窗播放
        </UButton>
      </div>

      <UModal v-model:open="videoOpen" :ui="{ content: 'max-w-3xl bg-black p-3' }">
        <template #content>
          <div class="relative flex flex-col gap-2">
            <div class="flex items-center justify-between text-xs text-gray-300">
              <span>{{ mediaMeta?.filename || '视频播放' }}</span>
              <UButton icon="i-heroicons-x-mark" size="xs" variant="ghost" color="neutral" @click="videoOpen = false" />
            </div>
            <video :src="mediaSrc" controls autoplay class="max-h-[75vh] w-full rounded-lg bg-black" />
          </div>
        </template>
      </UModal>
    </template>
  </div>
</template>
