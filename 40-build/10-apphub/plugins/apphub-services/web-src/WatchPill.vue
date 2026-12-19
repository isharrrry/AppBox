<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref } from 'vue'
import { PLUGIN_CTX_KEY, StatusPill, request, type PluginCtx } from '@apphub/sdk'
import type { Health } from './api/services'
import { registerServiceSearch } from './service-search'
import { refreshCatalog, state } from './store/console'

/**
 * 顶栏状态槽（`shell.topbar.status`）：看门狗线程是否在跑。
 *
 * 自己轮询 `/api/health`（5 秒一轮，页面隐藏时暂停），不依赖壳的 `shellState.health`，
 * 这样服务插件禁用/卸载时这个槽自然消失，壳只保留中性药丸。
 */

const HEALTH_POLL_MS = 5000

const health = ref<Health | null>(null)
const failed = ref(false)
let timer: ReturnType<typeof setInterval> | undefined
const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null
let offSearch: (() => void) | null = null

async function fetchHealth(): Promise<void> {
  try {
    health.value = await request<Health>('/api/health')
    failed.value = false
  } catch {
    failed.value = true
    health.value = null
  }
}

function clearTimer(): void {
  if (timer !== undefined) {
    clearInterval(timer)
    timer = undefined
  }
}

function startTimer(): void {
  clearTimer()
  timer = setInterval(() => void fetchHealth(), HEALTH_POLL_MS)
}

function onVisibilityChange(): void {
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
    clearTimer()
    return
  }
  void fetchHealth()
  startTimer()
}

onMounted(() => {
  // 服务搜索源随常驻槽位注册：首页被其它插件接管时，/ 页面实例会被 KeepAlive 剪掉，
  // 若仍把搜索源绑在 Services.vue 生命周期上，默认首页会搜不到任何服务条目。
  offSearch = registerServiceSearch(pluginCtx)
  // 搜索源依赖 state.services；默认停在视频首页时 Services.vue 不会挂载，
  // 这里预加载一次目录，保证全局搜索无需先访问服务页也能命中条目/分组。
  if (pluginCtx && state.loading) void refreshCatalog()
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
    if (document.visibilityState === 'hidden') return
  }
  void fetchHealth()
  startTimer()
})

onBeforeUnmount(() => {
  offSearch?.()
  offSearch = null
  clearTimer()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onVisibilityChange)
  }
})

const running = computed(() => Boolean(health.value?.watchdog?.running))
const intervalS = computed(() => Number(health.value?.watchdog?.interval_s ?? 0))

const tone = computed(() => (failed.value ? 'fault' : running.value ? 'normal' : 'warn'))
const text = computed(() => (failed.value ? '后端未连接' : running.value ? '值守中' : '值守未开'))
const hint = computed(() => {
  if (failed.value) return '读不到 /api/health：后端没起，或端口不是 5100'
  if (running.value) return `看门狗线程在跑，巡检周期 ${intervalS.value}s`
  return '看门狗线程未运行：条目掉线后不会自动拉起'
})
</script>

<template>
  <span class="slot-status" :title="hint">
    <StatusPill :tone="tone" :text="text" />
  </span>
</template>
