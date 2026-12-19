<script setup lang="ts">
// 壳基础状态药丸只关心色调枚举；不再依赖业务侧的 lib/status.ts（该文件随服务插件迁走）。
type Tone = 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'

withDefaults(defineProps<{ tone?: Tone; text?: string }>(), { tone: 'plain', text: '' })
</script>

<template>
  <span class="pill" :class="`pill-${tone}`">
    <span class="dot" />
    <template v-if="text">{{ text }}</template>
    <slot v-else />
  </span>
</template>
