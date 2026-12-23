<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { createLazyAvatarObserver } from './lazy-avatar'
import { resolveBridgeAssetUrl } from '@/services/wechat-bridge'

type AvatarClass = string | Record<string, boolean> | Array<string | Record<string, boolean>>

const props = withDefaults(
  defineProps<{
    src?: string | null
    alt: string
    text?: string
    rootClass?: AvatarClass
    imageClass?: AvatarClass
    fallbackClass?: AvatarClass
    rootMargin?: string
  }>(),
  {
    src: null,
    text: '',
    rootClass: 'h-8 w-8 shrink-0',
    imageClass: 'h-8 w-8 rounded-full object-cover',
    fallbackClass: 'flex h-8 w-8 items-center justify-center rounded-full text-[10px] font-bold',
    rootMargin: '160px 0px',
  }
)

const avatarRoot = ref<HTMLElement | null>(null)
const shouldLoadImage = ref(false)
const imageFailed = ref(false)
let stopObserving: (() => void) | null = null

const resolvedSrc = computed(() => resolveBridgeAssetUrl(props.src))
const hasAvatar = computed(() => Boolean(resolvedSrc.value) && !imageFailed.value)
const fallbackText = computed(() => props.text || props.alt.trim().slice(0, 1))

function cleanupObserver() {
  stopObserving?.()
  stopObserving = null
}

function startObserver() {
  cleanupObserver()
  shouldLoadImage.value = false
  imageFailed.value = false

  if (!resolvedSrc.value || !avatarRoot.value) return

  stopObserving = createLazyAvatarObserver(
    avatarRoot.value,
    () => {
      shouldLoadImage.value = true
    },
    {
      rootMargin: props.rootMargin,
    }
  )
}

onMounted(startObserver)

watch(
  () => props.src,
  () => {
    startObserver()
  }
)

onBeforeUnmount(cleanupObserver)
</script>

<template>
  <div ref="avatarRoot" :class="rootClass">
    <img
      v-if="hasAvatar && shouldLoadImage"
      :src="resolvedSrc!"
      :alt="alt"
      :class="imageClass"
      loading="lazy"
      decoding="async"
      @error="imageFailed = true"
    />
    <div v-else :class="fallbackClass">
      {{ fallbackText }}
    </div>
  </div>
</template>
