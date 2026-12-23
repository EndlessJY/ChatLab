<script setup lang="ts">
/**
 * 页面 Header 通用组件
 * 包含标题、描述、可选头像/图标，以及默认 slot 用于额外内容
 */

import { computed, ref, watch } from 'vue'
import { IS_ELECTRON } from '@/utils/platform'
import { useI18n } from 'vue-i18n'
import { useLayoutStore } from '@/stores/layout'
import { resolveBridgeAssetUrl } from '@/services/wechat-bridge'

const { t } = useI18n()
const layout = useLayoutStore()

const props = withDefaults(
  defineProps<{
    title: string
    description?: string
    icon?: string // fallback 图标
    iconClass?: string // 图标背景样式类
    avatar?: string | null // 头像图片（base64 Data URL 或桥接代理 URL），优先级高于 icon
    size?: 'default' | 'compact' // 紧凑模式用于需要更小头部高度的页面
    bordered?: boolean
  }>(),
  {
    size: 'default',
    bordered: true,
  }
)

const avatarFailed = ref(false)
const resolvedAvatar = computed(() => resolveBridgeAssetUrl(props.avatar))
watch(
  () => props.avatar,
  () => {
    avatarFailed.value = false
  }
)
</script>

<template>
  <div
    class="relative px-6"
    :class="[
      props.bordered ? 'border-b border-gray-200/50 dark:border-gray-800/50' : '',
      props.size === 'compact' ? 'pb-1.5' : 'pb-2',
    ]"
  >
    <!-- 拖拽区域 - 覆盖顶部安全区域（平台自适应）
         macOS: 16px padding + 16px = 32px | Windows/Linux: 32px padding + 16px = 48px -->
    <div v-if="IS_ELECTRON" class="titlebar-drag-cover" />

    <!-- 标题区域 -->
    <div class="flex items-center justify-between">
      <div class="flex items-center" :class="props.size === 'compact' ? 'gap-2.5' : 'gap-3'">
        <!-- 头像图片（优先显示，404 时优雅回退图标） -->
        <img
          v-if="resolvedAvatar && !avatarFailed"
          :src="resolvedAvatar"
          :alt="title"
          class="object-cover"
          :class="props.size === 'compact' ? 'h-6 w-6 rounded-md' : 'h-10 w-10 rounded-xl'"
          @error="avatarFailed = true"
        />
        <!-- 可选图标（fallback） -->
        <div
          v-else-if="icon"
          class="flex items-center justify-center"
          :class="[iconClass, props.size === 'compact' ? 'h-6 w-6 rounded-md' : 'h-10 w-10 rounded-xl']"
        >
          <UIcon :name="icon" class="text-white" :class="props.size === 'compact' ? 'h-3 w-3' : 'h-5 w-5'" />
        </div>
        <div class="group/title flex items-baseline gap-2">
          <h1
            class="font-semibold text-gray-900 dark:text-white"
            :class="props.size === 'compact' ? 'text-base' : 'text-lg'"
          >
            {{ title }}
          </h1>
          <p
            v-if="description"
            class="pointer-events-none whitespace-nowrap text-gray-500 opacity-0 transition-opacity duration-200 group-hover/title:opacity-100 dark:text-gray-400"
            :class="props.size === 'compact' ? 'text-[11px]' : 'text-xs'"
          >
            {{ description }}
          </p>
        </div>
      </div>

      <!-- 中间拖拽占位符 - 填充中间空白区域 -->
      <div class="flex-1 self-stretch mx-4" style="-webkit-app-region: drag" />

      <!-- 右侧操作区域 -->
      <div class="header-actions relative z-[40] flex items-center gap-2">
        <slot name="actions" />
        <UButton
          v-if="layout.canOpenSidePanel"
          data-side-panel-toggle
          icon="i-lucide-panel-right"
          color="neutral"
          variant="ghost"
          size="sm"
          :class="layout.sidePanelOpen ? 'bg-gray-100 dark:bg-white/10' : ''"
          :aria-label="t(layout.sidePanelOpen ? 'common.sidePanel.collapse' : 'common.sidePanel.expand')"
          :aria-expanded="layout.sidePanelOpen"
          aria-controls="app-side-panel"
          @click="layout.toggleSidePanel()"
        />
      </div>
    </div>

    <!-- 额外内容 slot（如 Tabs） -->
    <slot />
  </div>
</template>

<style scoped>
/* 标题栏拖拽覆盖区域 - 仅覆盖顶部安全区，不侵入下方操作按钮热区 */
.titlebar-drag-cover {
  position: absolute;
  left: 0;
  right: 0;
  z-index: 30;
  top: calc(-1 * var(--titlebar-area-height));
  height: var(--titlebar-area-height);
  -webkit-app-region: drag;
}

.header-actions {
  -webkit-app-region: no-drag;
}

.header-actions :deep(*) {
  -webkit-app-region: no-drag;
}
</style>
