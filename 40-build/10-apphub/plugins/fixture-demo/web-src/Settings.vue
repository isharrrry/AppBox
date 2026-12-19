<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Card, usePluginCtx } from '@apphub/sdk'

const ctx = usePluginCtx()
const demoText = ref('你好，插件')
const demoEnabled = ref(true)
const status = ref('')
const saving = ref(false)

onMounted(async () => {
  try {
    // 设置项走 /api/plugins/<id>/settings，与 manifest.settingsTabs.schema 的两个字段对应。
    const snapshot = await ctx.settings.get()
    const values = snapshot?.values ?? {}
    if (typeof values.demo_text === 'string') demoText.value = values.demo_text
    if (typeof values.demo_enabled === 'boolean') demoEnabled.value = values.demo_enabled
  } catch {
    // 壳后端未就绪时保留默认值，设置页仍可展示（单测/离线预览）。
  }
})

async function save() {
  saving.value = true
  status.value = ''
  try {
    await ctx.settings.save({ demo_text: demoText.value, demo_enabled: demoEnabled.value })
    status.value = '已保存'
  } catch (error) {
    status.value = `保存失败：${(error as Error)?.message ?? String(error)}`
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Card title="演示设置" note="fixture-demo 的纯偏好项">
    <div class="demo-settings">
      <label class="demo-field">
        <span>演示文本</span>
        <input v-model="demoText" type="text" placeholder="输入一段演示文本" />
      </label>
      <label class="demo-check">
        <input v-model="demoEnabled" type="checkbox" />
        <span>启用演示开关</span>
      </label>
      <div class="demo-actions">
        <button type="button" :disabled="saving" @click="save">
          {{ saving ? '保存中…' : '保存设置' }}
        </button>
        <span v-if="status" class="demo-status">{{ status }}</span>
      </div>
    </div>
  </Card>
</template>

<style scoped>
.demo-settings {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.demo-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
}

.demo-check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}

.demo-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.demo-status {
  color: var(--app-text-muted, #5b6b76);
  font-size: 12px;
}
</style>
