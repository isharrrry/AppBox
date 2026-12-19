<script setup lang="ts">
import { computed } from 'vue'
import PluginView from '@/ui/PluginView.vue'
import { slotEntries } from '@/store/shell'

/**
 * 插件槽位容器：把某槽位的全部贡献项渲染成独立的 PluginView 实例。
 *
 * 槽位注入方式 `mode`（append/prepend/replace/block/hide）由槽位求值器/后端处理，
 * 这里只消费 `slotEntries()` 返回的 `entryMode`（component/mount）并映射成 PluginView 的 `mode`，
 * 两者字段名刻意分开，避免把 `replace` 之类注入模式误当成组件形态。
 */
const props = defineProps<{ slot: string }>()

// slotEntries 内部读取响应式的 shellState.plugins 与 pluginEpoch，因此 computed 会随快照自动重算。
const entries = computed(() => slotEntries(props.slot))
</script>

<template>
  <template v-if="entries.length">
    <PluginView
      v-for="entry in entries"
      :key="`${entry.pluginId}:${entry.version}:${entry.pluginEpoch}`"
      :plugin-id="entry.pluginId"
      :entry-url="entry.entryUrl"
      :mode="entry.entryMode"
      :component-export="entry.componentExport"
      :plugin-version="entry.version"
      :plugin-epoch="entry.pluginEpoch"
      :web-css-url="entry.webCssUrl"
    />
  </template>
  <slot v-else name="empty" />
</template>
