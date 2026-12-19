<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { ApiError, Icon, StatusPill, describeError, formatClock } from '@apphub/sdk'
import type { ServiceEvent } from './api/services'
import { eventLabel, eventTone } from './lib/status'
import { fetchServiceEvents, loadLog, state } from './store/console'

const props = defineProps<{ modelValue: boolean; serviceId: string }>()
const emit = defineEmits<{ 'update:modelValue': [boolean] }>()

const open = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

const service = computed(() => state.services.find((item) => item.id === props.serviceId))
const title = computed(() => `${service.value?.label ?? props.serviceId ?? ''} · 日志与事件`)

const logPath = ref('')
const logText = ref('')
const busy = ref(false)
/** 事件日志插件未启用时的提示（6025）：抽屉仍照常显示日志，只是事件列不出来。 */
const eventsHint = ref('')

/**
 * 抽屉自己的事件缓冲：取该条目最近 50 条，这是「刚发生了什么」，不是归档检索。
 *
 * 不复用 `state.events`：那个缓冲属于事件页，抽屉往里写会顺手改掉事件页的筛选
 * （下拉显示「全部条目」、表里只剩当前条目）。抽屉刷新是显式动作，不参与轮询。
 */
const events = ref<ServiceEvent[]>([])

async function reload() {
  if (!props.serviceId) return
  busy.value = true
  // 先清空：留着上一条目的行，配上新标题就是跨条目误导。
  events.value = []
  eventsHint.value = ''
  try {
    const data = await loadLog(props.serviceId, 300)
    logPath.value = data.path
    logText.value = data.text
    try {
      events.value = await fetchServiceEvents(props.serviceId, 50)
    } catch (error) {
      // 6025 = 事件日志插件未安装/未启用：折成空事件并提示，不影响上面的日志显示。
      if (error instanceof ApiError && error.code === 6025) {
        events.value = []
        eventsHint.value = '事件日志插件未启用'
      } else {
        throw error
      }
    }
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    busy.value = false
  }
}

// 打开时读、换条目重读；关着的时候不请求——轮询已经在拉状态，抽屉再拉一遍是浪费。
watch(
  () => [props.modelValue, props.serviceId] as const,
  ([isOpen, id]) => {
    if (isOpen && id) void reload()
  },
  { immediate: true },
)
</script>

<template>
  <el-drawer v-model="open" :title="title" size="560px" class="log-drawer">
    <div class="drawer">
      <div class="drawer-bar">
        <span class="mono dim log-path" :title="logPath || '尚未读取'">
          {{ logPath || '（尚未读取日志路径）' }}
        </span>
        <button class="btn btn-text" type="button" :disabled="busy" @click="reload">
          <Icon name="refresh" :size="14" />{{ busy ? '读取中…' : '刷新' }}
        </button>
      </div>

      <pre class="log-text">{{ logText || '（日志为空：条目还没被本控制台拉起过，或日志已被清理）' }}</pre>

      <h3 class="drawer-sub">该条目的事件</h3>
      <ul class="ev-list">
        <li v-for="(item, i) in events" :key="`${item.at}-${i}`" class="ev-row">
          <span class="ev-at mono">{{ formatClock(item.at) }}</span>
          <StatusPill :tone="eventTone(item.kind)" :text="eventLabel(item.kind)" />
          <span class="ev-text">{{ item.text }}</span>
        </li>
        <li v-if="!events.length" class="dim">{{ eventsHint || '没有该条目的事件' }}</li>
      </ul>
    </div>
  </el-drawer>
</template>
