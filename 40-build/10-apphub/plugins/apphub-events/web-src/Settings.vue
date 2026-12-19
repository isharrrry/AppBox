<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { Card, Icon, PageHead, usePluginCtx } from '@apphub/sdk'
import { clearEvents, eventErrorMessage } from './api'

/**
 * 事件日志插件的设置 Tab。
 *
 * 只读写本插件纯偏好（`/api/plugins/apphub-events/settings`）：
 * `max_events` / `persist` / `retention_days` / `auto_refresh` / `refresh_interval_s`。
 * 「清空事件缓冲」是动作不是设置，单独走插件扩展路由，绝不影响壳诊断日志。
 */

interface EventSettings {
  max_events: number
  persist: boolean
  retention_days: number
  auto_refresh: boolean
  refresh_interval_s: number
}

const DEFAULTS: EventSettings = {
  max_events: 300,
  persist: false,
  retention_days: 7,
  auto_refresh: false,
  refresh_interval_s: 3,
}

const RANGES: Record<'max_events' | 'retention_days' | 'refresh_interval_s', [number, number]> = {
  max_events: [100, 5000],
  retention_days: [1, 90],
  refresh_interval_s: [2, 60],
}

const LABELS: Record<keyof typeof RANGES, string> = {
  max_events: '内存缓冲条数',
  retention_days: '持久化保留天数',
  refresh_interval_s: '自动刷新周期（秒）',
}

const ctx = usePluginCtx()

const form = reactive<EventSettings>({ ...DEFAULTS })
const fingerprint = ref<string | undefined>(undefined)
const loading = ref(true)
const saving = ref(false)
const clearing = ref(false)
const error = ref('')
const message = ref('')

function toInt(value: unknown, fallback: number): number {
  const number = Number(value)
  return Number.isFinite(number) ? Math.trunc(number) : fallback
}

function applyValues(values: Record<string, any>) {
  form.max_events = toInt(values.max_events, DEFAULTS.max_events)
  form.persist = values.persist === true
  form.retention_days = toInt(values.retention_days, DEFAULTS.retention_days)
  form.auto_refresh = values.auto_refresh === true
  form.refresh_interval_s = toInt(values.refresh_interval_s, DEFAULTS.refresh_interval_s)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const snapshot = await ctx.settings.get()
    applyValues(snapshot?.values ?? {})
    fingerprint.value = snapshot?.fingerprint
  } catch (err) {
    error.value = eventErrorMessage(err)
  } finally {
    loading.value = false
  }
}

function validate(): string {
  for (const key of Object.keys(RANGES) as Array<keyof typeof RANGES>) {
    const [min, max] = RANGES[key]
    const value = form[key]
    if (!Number.isInteger(value) || value < min || value > max) {
      return `${LABELS[key]}必须是 ${min}~${max} 的整数`
    }
  }
  return ''
}

function currentPatch(): EventSettings {
  return {
    max_events: form.max_events,
    persist: form.persist,
    retention_days: form.retention_days,
    auto_refresh: form.auto_refresh,
    refresh_interval_s: form.refresh_interval_s,
  }
}

async function savePatch(patch: EventSettings, okMessage: string) {
  saving.value = true
  error.value = ''
  message.value = ''
  try {
    // 后端 save 收 Record<string, unknown>；显式展开成新对象，避免接口类型不带索引签名。
    const result = await ctx.settings.save(
      {
        max_events: patch.max_events,
        persist: patch.persist,
        retention_days: patch.retention_days,
        auto_refresh: patch.auto_refresh,
        refresh_interval_s: patch.refresh_interval_s,
      },
      fingerprint.value,
    )
    if (result?.values) applyValues(result.values)
    if (result?.fingerprint !== undefined) fingerprint.value = result.fingerprint
    message.value = okMessage
    ctx.ui.toast(okMessage, 'success')
  } catch (err) {
    error.value = eventErrorMessage(err)
    ctx.ui.toast(error.value, 'error')
  } finally {
    saving.value = false
  }
}

async function onSave() {
  const invalid = validate()
  if (invalid) {
    error.value = invalid
    return
  }
  await savePatch(currentPatch(), '事件日志设置已保存')
}

async function onResetDefaults() {
  Object.assign(form, DEFAULTS)
  await savePatch({ ...DEFAULTS }, '已恢复事件日志默认设置')
}

async function onClear() {
  const confirmed = await ctx.ui.confirm({
    title: '清空事件缓冲',
    message: '将清空事件日志插件当前保存的全部事件（不影响壳诊断日志），且不可恢复。确认清空？',
    danger: true,
  })
  if (!confirmed) return
  clearing.value = true
  error.value = ''
  try {
    const cleared = await clearEvents()
    message.value = `已清空 ${cleared} 条事件`
    ctx.ui.toast(message.value, 'success')
  } catch (err) {
    error.value = eventErrorMessage(err)
  } finally {
    clearing.value = false
  }
}

onMounted(() => {
  void load()
})
</script>

<template>
  <div class="page">
    <PageHead
      title="事件日志"
      sub="事件日志插件的缓冲、持久化与事件页刷新偏好；保存后立即生效"
    >
      <template #actions>
        <button
          class="btn"
          type="button"
          :disabled="loading || saving"
          data-testid="events-settings-reload"
          @click="load"
        >
          <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新' }}
        </button>
      </template>
    </PageHead>

    <p class="set-note" data-testid="events-settings-scope">
      <Icon name="info" :size="14" />
      <span>这些设置只影响事件日志插件，不影响壳诊断日志。</span>
    </p>

    <div v-if="error" class="finding bad" data-testid="events-settings-error">
      <Icon name="alert" :size="14" />{{ error }}
    </div>
    <div v-if="message" class="finding ok" data-testid="events-settings-message">
      <Icon name="check" :size="14" />{{ message }}
    </div>

    <Card title="存储与刷新" note="持久化开启后写入插件私有目录 events.sqlite3">
      <div class="form-row">
        <label class="field">
          <span class="field-label">内存缓冲条数</span>
          <input
            v-model.number="form.max_events"
            class="input"
            type="number"
            min="100"
            max="5000"
            step="1"
            aria-label="内存缓冲条数"
            data-testid="setting-max-events"
          />
          <span class="field-hint">100~5000，默认 300；超出后丢弃最旧事件</span>
        </label>
        <label class="field">
          <span class="field-label">持久化保留天数</span>
          <input
            v-model.number="form.retention_days"
            class="input"
            type="number"
            min="1"
            max="90"
            step="1"
            aria-label="持久化保留天数"
            data-testid="setting-retention-days"
          />
          <span class="field-hint">1~90 天，默认 7；仅「跨重启持久化」开启时生效</span>
        </label>
      </div>

      <div class="form-row">
        <label class="field">
          <span class="field-label">自动刷新周期（秒）</span>
          <input
            v-model.number="form.refresh_interval_s"
            class="input"
            type="number"
            min="2"
            max="60"
            step="1"
            aria-label="自动刷新周期"
            data-testid="setting-refresh-interval"
          />
          <span class="field-hint">2~60 秒，默认 3；仅「自动刷新事件页」开启时使用</span>
        </label>
        <div class="field">
          <span class="field-label">开关</span>
          <label class="check-row">
            <input v-model="form.persist" type="checkbox" data-testid="setting-persist" />
            <span>跨重启持久化</span>
          </label>
          <label class="check-row">
            <input v-model="form.auto_refresh" type="checkbox" data-testid="setting-auto-refresh" />
            <span>自动刷新事件页（默认关闭）</span>
          </label>
        </div>
      </div>
    </Card>

    <div class="set-actions">
      <button
        class="btn btn-primary"
        type="button"
        :disabled="saving || loading"
        data-testid="events-settings-save"
        @click="onSave"
      >
        <Icon name="check" :size="14" />{{ saving ? '保存中…' : '保存' }}
      </button>
      <button
        class="btn"
        type="button"
        :disabled="saving || loading"
        data-testid="events-settings-reset"
        @click="onResetDefaults"
      >
        <Icon name="refresh" :size="14" />恢复默认
      </button>
      <button
        class="btn btn-danger"
        type="button"
        :disabled="clearing"
        data-testid="events-settings-clear"
        @click="onClear"
      >
        <Icon name="x" :size="14" />{{ clearing ? '清空中…' : '清空事件缓冲' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.set-note {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 12px;
  color: var(--muted);
  font-size: 12.5px;
}

.check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 26px;
  color: var(--muted);
  font-size: 12.5px;
}

.set-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-top: 12px;
}
</style>
