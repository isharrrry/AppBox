<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { StatusPill, describeError } from '@apphub/sdk'
import {
  confirmAndDeployPendingPlugins,
  goPluginManager,
  invokeDeployBundledPlugins,
  notifyPluginDeployChanged,
  pluginDeploySummary,
  type PluginDeployResult,
} from '../lib/plugin-deploy'

/**
 * 应用安装 / 传输任务行里的插件部署状态。
 *
 * 普通应用（`none`/`skipped`）不渲染任何 DOM，保证既有界面零变化；
 * 只有真的声明了插件的包才出现状态徽标与「重试部署 / 确认并启用」按钮。
 */
const props = defineProps<{
  deploy?: PluginDeployResult | null
  installId?: string
}>()

const emit = defineEmits<{
  (e: 'changed'): void
}>()

const summary = computed(() => pluginDeploySummary(props.deploy))
const busy = ref<'retry' | 'confirm' | null>(null)
const resolvedInstallId = computed(() =>
  String(props.installId || props.deploy?.install_id || ''),
)

async function onRetry(): Promise<void> {
  if (busy.value) return
  const installId = resolvedInstallId.value
  if (!installId) {
    ElMessage.warning('缺少安装记录标识，无法重试部署')
    return
  }
  busy.value = 'retry'
  try {
    await invokeDeployBundledPlugins(installId)
    notifyPluginDeployChanged()
    ElMessage.success('已重试部署包内插件')
    emit('changed')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    busy.value = null
  }
}

async function onConfirm(): Promise<void> {
  if (busy.value || !props.deploy) return
  const installId = resolvedInstallId.value
  if (!installId) {
    ElMessage.warning('缺少安装记录标识，无法确认插件')
    return
  }
  busy.value = 'confirm'
  try {
    const done = await confirmAndDeployPendingPlugins(props.deploy, installId)
    if (!done) {
      // 找不到 consent.digest（或插件列表读不到）时，不硬猜摘要，转插件管理兜底。
      ElMessage.warning('未找到插件确认摘要，已转到插件管理')
      goPluginManager()
      return
    }
    notifyPluginDeployChanged()
    ElMessage.success('已确认并启用插件')
    emit('changed')
  } catch (error) {
    ElMessage.error(describeError(error))
  } finally {
    busy.value = null
  }
}
</script>

<template>
  <div
    v-if="summary"
    class="plugin-deploy-status"
    :data-state="deploy?.state || ''"
  >
    <div class="plugin-deploy-row">
      <StatusPill :tone="summary.tone" :text="summary.text" />
      <span v-if="summary.detail" class="plugin-deploy-detail">{{ summary.detail }}</span>
    </div>
    <div v-if="summary.canRetry || summary.canConfirm" class="plugin-deploy-actions">
      <button
        v-if="summary.canRetry"
        class="btn plugin-deploy-retry"
        type="button"
        :disabled="busy !== null"
        @click="onRetry"
      >
        {{ busy === 'retry' ? '重试中…' : '重试部署' }}
      </button>
      <button
        v-if="summary.canConfirm"
        class="btn btn-primary plugin-deploy-confirm"
        type="button"
        :disabled="busy !== null"
        @click="onConfirm"
      >
        {{ busy === 'confirm' ? '确认中…' : '确认并启用' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.plugin-deploy-status {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  flex-wrap: wrap;
  padding: 6px 0 0;
}

.plugin-deploy-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.plugin-deploy-detail {
  font-size: 11.5px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.plugin-deploy-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
</style>
