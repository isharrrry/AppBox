<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import PluginView from '@/ui/PluginView.vue'
import SchemaSettingsForm from './SchemaSettingsForm.vue'
import { describeError, request } from '@/api/http'
import { pluginEpoch, refreshPlugins, shellState, type ShellSettingsTabItem } from '@/store/shell'

/**
 * 单个插件的设置 Tab。
 *
 * - on-demand 插件初始 `inactive`：先显示「按需激活中…」并 `POST ensure-active`，
 *   成功后才挂载设置组件；失败显示原因码与「去插件管理处理」；
 * - 插件同时声明了 `componentExport` 与 `schema` 时优先自定义组件（与官方插件一致）；
 *   只有 `schema` 没有 `componentExport` 时才走 SchemaSettingsForm 自动表单。
 */

const props = defineProps<{ tab: ShellSettingsTabItem }>()
const emit = defineEmits<{ (e: 'go-manager'): void }>()

const plugin = computed(() => shellState.plugins.find((item) => item.id === props.tab.pluginId) ?? null)
const effectiveStatus = computed(() => plugin.value?.status ?? props.tab.status)

const activating = ref(false)
const activationDone = ref(effectiveStatus.value === 'active')
const activationError = ref('')
let activationSeq = 0

async function ensureActive(): Promise<void> {
  if (activating.value || activationDone.value) return
  const pluginId = props.tab.pluginId
  if (!pluginId || effectiveStatus.value !== 'inactive') return

  const seq = ++activationSeq
  activating.value = true
  activationError.value = ''
  try {
    await request(`/api/plugins/${encodeURIComponent(pluginId)}/ensure-active`, { method: 'POST' })
    if (seq !== activationSeq) return
    activationDone.value = true
    activating.value = false
    // 后台补拉最新快照更新运行态/epoch；不阻塞设置组件先渲染出来。
    void refreshPlugins()
  } catch (error) {
    if (seq !== activationSeq) return
    activationError.value = describeError(error)
  } finally {
    if (seq === activationSeq) activating.value = false
  }
}

function retryEnsure(): void {
  activationSeq += 1
  activating.value = false
  activationError.value = ''
  activationDone.value = false
  void ensureActive()
}

watch(
  () => [props.tab.pluginId, effectiveStatus.value] as const,
  ([pluginId, status], prev) => {
    if (prev && prev[0] !== pluginId) {
      activationSeq += 1
      activating.value = false
      activationError.value = ''
      activationDone.value = status === 'active'
    }
    if (status === 'active') {
      activationDone.value = true
      activationError.value = ''
      return
    }
    if (status === 'inactive' && !activationDone.value && !activating.value && !activationError.value) {
      void ensureActive()
    }
  },
  { immediate: true },
)

// store 的 settingsTabItems 已直接下发 schema / hasComponent / pluginVersion / webCssUrl，
// 不必再回查 shellState.plugins 的原始贡献项（消除两层口径漂移）。
const schema = computed<Record<string, unknown> | null>(() => props.tab.schema ?? null)
const useSchemaForm = computed(() => Boolean(schema.value && !props.tab.hasComponent))
const pluginVersion = computed(() => props.tab.pluginVersion || plugin.value?.version || '')
const webCssUrl = computed(() => props.tab.webCssUrl || plugin.value?.webCssUrl || '')
const viewMode = computed<'component' | 'mount'>(() => (props.tab.mode === 'mount' ? 'mount' : 'component'))

const showActivating = computed(
  () =>
    activating.value ||
    (effectiveStatus.value === 'inactive' && !activationDone.value && !activationError.value),
)
</script>

<template>
  <div class="settings-plugin-tab" :data-plugin-settings-tab="tab.id">
    <div v-if="showActivating" class="settings-tab-activating" role="status">
      该插件按需激活中…
    </div>

    <div v-else-if="activationError" class="settings-tab-error" role="alert">
      <div class="settings-tab-error-title">该插件按需激活失败</div>
      <div class="settings-tab-error-msg">{{ activationError }}</div>
      <div class="settings-tab-error-actions">
        <button class="btn settings-tab-retry" type="button" @click="retryEnsure">重试</button>
        <button class="btn btn-primary settings-tab-go-manager" type="button" @click="emit('go-manager')">
          去插件管理处理
        </button>
      </div>
    </div>

    <SchemaSettingsForm
      v-else-if="useSchemaForm && schema"
      :plugin-id="tab.pluginId"
      :schema="schema"
    />

    <PluginView
      v-else
      :plugin-id="tab.pluginId"
      :entry-url="tab.entryUrl"
      :mode="viewMode"
      :component-export="tab.componentExport"
      :plugin-version="pluginVersion"
      :plugin-epoch="pluginEpoch(tab.pluginId)"
      :web-css-url="webCssUrl"
    />
  </div>
</template>
