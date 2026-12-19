<script setup lang="ts">
import { computed } from 'vue'
import ICONS from '@shared/icons.json'

// 图标来自共享路径表（viewBox 24×24、描边 1.5），不引图标字体与位图。
// 路径是本地静态数据，v-html 只渲染这串路径，不接受任何用户输入。
const props = withDefaults(defineProps<{ name: string; size?: number }>(), { size: 14 })
const path = computed(() => (ICONS as Record<string, string>)[props.name] ?? '')
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    v-html="path"
  />
</template>
