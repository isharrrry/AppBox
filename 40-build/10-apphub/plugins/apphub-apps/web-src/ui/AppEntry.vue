<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElTooltip } from 'element-plus'
import { Icon } from '@apphub/sdk'
import { authedBlobUrl } from '../api/blob'
import type { EntryInfo } from '../lib/entry-info'

const props = defineProps<{ info: EntryInfo }>()
const image = ref('')
const rows = computed(() => props.info.details.filter(([, value]) => !!value))
const attempt = ref(0)
const imageSource = computed(() => {
  const inline = props.info.image || ''
  // 只接受位图数据或本控制台生成的鉴权接口。清单中的 URL、路径、SVG 均不直接加载。
  const embedded = inline.length <= 256 * 1024 && /^data:image\/(?:png|jpe?g|gif|webp|bmp|x-icon|vnd\.microsoft\.icon);base64,/i.test(inline)
  return [embedded && inline, props.info.iconPath, props.info.alternatePath].filter(Boolean) as string[]
})
// 按实际图片地址监听，轮询导致条目对象更新时不重复请求。
watch(() => imageSource.value.join('\n'), () => { attempt.value = 0 })
watch(() => imageSource.value[attempt.value], async (src, _, cleanup) => {
  image.value = ''
  if (!src) return
  if (src.startsWith('data:')) { image.value = src; return }
  if (!src.startsWith('/api/')) return
  let stale = false
  let blob = ''
  cleanup(() => {
    stale = true
    if (blob) URL.revokeObjectURL(blob)
  })
  try {
    blob = await authedBlobUrl(src)
    if (stale) URL.revokeObjectURL(blob)
    else image.value = blob
  } catch {
    if (!stale) attempt.value++
  }
}, { immediate: true })
</script>

<template>
  <ElTooltip :placement="info.local ? 'bottom-start' : 'right-start'" effect="light" :show-after="220" :hide-after="160"
    :trigger="['hover', 'focus']" :enterable="true" :persistent="false" popper-class="app-entry-tooltip">
    <template #content>
      <section class="entry-details">
        <header><strong>{{ info.name }}</strong><span>{{ info.type }}</span></header>
        <dl>
          <dt>Key</dt><dd class="mono entry-key">{{ info.key }}</dd>
          <dt>版本</dt><dd>{{ info.version || '未提供' }}</dd>
          <template v-for="[label, value] in rows" :key="label">
            <dt>{{ label }}</dt><dd>{{ value }}</dd>
          </template>
        </dl>
        <p v-if="info.description">{{ info.description }}</p>
      </section>
    </template>
    <div class="entry-trigger" tabindex="0" :aria-label="`${info.name} ${info.version} 详情`">
      <span class="svc-icon-col" aria-hidden="true">
        <img v-if="image" :src="image" class="svc-icon-img" alt="" @error="attempt++" />
        <Icon v-else class="svc-icon" :name="info.symbol" :size="24" />
      </span>
      <slot />
    </div>
  </ElTooltip>
</template>

<style scoped>
.entry-trigger { display: flex; align-items: center; min-width: 0; gap: 9px; cursor: help; }
.entry-trigger:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 5px; }
.entry-details { width: min(374px, calc(100vw - 56px)); max-height: min(66vh, 520px); overflow: auto;
  padding: 4px; color: var(--text); font-size: 12px; line-height: 1.55; user-select: text; white-space: normal; }
.entry-details header { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }
.entry-details strong { font-size: 14px; overflow-wrap: anywhere; }
.entry-details header span { flex: none; font-size: 11px; color: var(--accent); }
.entry-details dl { display: grid; grid-template-columns: 66px minmax(0, 1fr); gap: 5px 12px; margin: 10px 0 0;
  padding-top: 10px; border-top: 1px solid var(--rule); }
.entry-details dt { color: var(--muted); }
.entry-details dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.entry-key { font-weight: 600; color: var(--accent); }
.entry-details p { margin: 10px 0 0; padding-top: 9px; border-top: 1px solid var(--rule); white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
