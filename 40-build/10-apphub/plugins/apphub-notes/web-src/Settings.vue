<script setup lang="ts">
import { inject, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Card, PageHead, PLUGIN_CTX_KEY, request, type PluginCtx } from '@apphub/sdk'

/**
 * 「笔记」设置 Tab（§6.2 笔记偏好行）。
 *
 * 三项偏好走宿主通用设置端点 `GET/PUT /api/plugins/apphub-notes/settings`，
 * 落 `data/plugin-data/apphub-notes/settings.json`；正文与附件仍在
 * `config/notes/`（由后端 host_paths 决定），这里只读展示、不提供改路径。
 */

const PLUGIN_ID = 'apphub-notes'
const DEFAULTS = {
  max_file_mb: 20,
  default_view: 'split' as 'list' | 'split',
  font_scale: 1,
}

const pluginCtx = inject(PLUGIN_CTX_KEY, null) as PluginCtx | null

interface SettingsSnapshot {
  values?: Record<string, unknown>
  fingerprint?: string
  [key: string]: unknown
}

/** 有插件上下文时走 ctx.settings（会触发壳刷新）；测试/独立挂载兜底走 request。 */
async function fetchSnapshot(): Promise<SettingsSnapshot> {
  if (pluginCtx) return (await pluginCtx.settings.get()) as SettingsSnapshot
  return request<SettingsSnapshot>(`/api/plugins/${PLUGIN_ID}/settings`)
}

async function persist(patch: Record<string, unknown>, fingerprint?: string): Promise<SettingsSnapshot> {
  if (pluginCtx) {
    return (await pluginCtx.settings.save(patch, fingerprint)) as SettingsSnapshot
  }
  return request<SettingsSnapshot>(`/api/plugins/${PLUGIN_ID}/settings`, {
    method: 'PUT',
    body: { patch, fingerprint },
  })
}

const loading = ref(false)
const saving = ref(false)
const maxFileMb = ref<number>(DEFAULTS.max_file_mb)
const defaultView = ref<'list' | 'split'>(DEFAULTS.default_view)
const fontScale = ref<number>(DEFAULTS.font_scale)
const fingerprint = ref<string | undefined>(undefined)
const storePath = ref('config/notes/')
const hasReportedPath = ref(false)

function clampInt(value: number): number {
  if (!Number.isFinite(value)) return DEFAULTS.max_file_mb
  return Math.min(50, Math.max(1, Math.round(value)))
}

function clampScale(value: number): number {
  if (!Number.isFinite(value)) return DEFAULTS.font_scale
  // step 0.05：按两位小数保留，避免浮点尾巴（1.1500000000000001）显示难看。
  return Number(Math.min(1.5, Math.max(0.8, value)).toFixed(2))
}

function applySnapshot(snapshot: SettingsSnapshot | null | undefined): void {
  const values = snapshot?.values && typeof snapshot.values === 'object' ? snapshot.values : {}
  fingerprint.value = typeof snapshot?.fingerprint === 'string' ? snapshot.fingerprint : undefined

  // 后端当前不返回路径字段；若将来返回则展示真实值，否则回退固定文案。
  const rawPath = values.store_path ?? values.storage_path ?? values.path ?? snapshot?.store_path
  if (typeof rawPath === 'string' && rawPath.trim()) {
    storePath.value = rawPath.trim()
    hasReportedPath.value = true
  } else {
    storePath.value = 'config/notes/'
    hasReportedPath.value = false
  }

  const mb = Number(values.max_file_mb)
  maxFileMb.value = Number.isFinite(mb) ? clampInt(mb) : DEFAULTS.max_file_mb
  defaultView.value = values.default_view === 'list' ? 'list' : 'split'
  const scale = Number(values.font_scale)
  fontScale.value = Number.isFinite(scale) ? clampScale(scale) : DEFAULTS.font_scale
}

async function load(): Promise<void> {
  loading.value = true
  try {
    applySnapshot(await fetchSnapshot())
  } catch (error) {
    // 设置端点暂时不可用时仍展示默认表单，不让整个 Tab 变白。
    ElMessage.error(error instanceof Error ? error.message : '读取笔记设置失败')
  } finally {
    loading.value = false
  }
}

async function save(): Promise<void> {
  saving.value = true
  try {
    const patch = {
      max_file_mb: clampInt(Number(maxFileMb.value)),
      default_view: defaultView.value === 'list' ? 'list' : 'split',
      font_scale: clampScale(Number(fontScale.value)),
    }
    applySnapshot(await persist(patch, fingerprint.value))
    ElMessage.success('笔记设置已保存')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '保存笔记设置失败')
  } finally {
    saving.value = false
  }
}

async function resetDefaults(): Promise<void> {
  saving.value = true
  try {
    // 传 null 让 SettingsHub 回写 schema 默认值（无 schema 时等价于删掉用户值）。
    const snapshot = await persist(
      { max_file_mb: null, default_view: null, font_scale: null },
      fingerprint.value,
    )
    applySnapshot(snapshot)
    if (!snapshot?.values) applySnapshot(null)
    ElMessage.success('已恢复默认设置')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '恢复默认设置失败')
  } finally {
    saving.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <div class="page notes-settings-page">
    <PageHead title="笔记" sub="笔记插件的偏好设置：附件大小上限、默认视图与正文字号" />

    <Card title="存储位置" note="只读">
      <div class="notes-settings-path">
        <code class="notes-store-path" data-testid="notes-store-path">{{ storePath }}</code>
        <p class="field-hint" data-testid="notes-store-hint">
          {{
            hasReportedPath
              ? '由后端 host_paths 决定，修改请改宿主配置。'
              : '正文/附件存于 config/notes/，由后端 host_paths 决定'
          }}
        </p>
      </div>
    </Card>

    <Card title="偏好设置" note="保存后立即生效">
      <div class="notes-settings-form">
        <label class="field">
          <span class="field-label">单个附件上限（MB）</span>
          <input
            v-model.number="maxFileMb"
            class="input"
            type="number"
            min="1"
            max="50"
            step="1"
            data-testid="notes-max-file-mb"
          />
          <span class="field-hint">范围 1–50 MB，默认 20 MB；保存后新上传的附件立即按新上限校验。</span>
        </label>

        <label class="field">
          <span class="field-label">默认视图</span>
          <select v-model="defaultView" class="input" data-testid="notes-default-view">
            <option value="split">分栏（编辑 + 预览）</option>
            <option value="list">单栏（仅编辑）</option>
          </select>
          <span class="field-hint">打开笔记页时的初始视图；仍可在笔记页内按需切换。</span>
        </label>

        <label class="field">
          <span class="field-label">正文字号倍率</span>
          <input
            v-model.number="fontScale"
            class="input"
            type="number"
            min="0.8"
            max="1.5"
            step="0.05"
            data-testid="notes-font-scale"
          />
          <span class="field-hint">范围 0.8–1.5，默认 1；作用于编辑区与预览区正文。</span>
        </label>
      </div>

      <template #foot>
        <div class="notes-settings-actions">
          <button
            class="btn"
            type="button"
            :disabled="saving || loading"
            data-testid="notes-reset-settings"
            @click="resetDefaults"
          >
            恢复默认
          </button>
          <button
            class="btn btn-primary"
            type="button"
            :disabled="saving || loading"
            data-testid="notes-save-settings"
            @click="save"
          >
            保存
          </button>
        </div>
      </template>
    </Card>
  </div>
</template>

<style scoped>
.notes-settings-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.notes-settings-path {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.notes-store-path {
  align-self: flex-start;
  padding: 3px 8px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--surface-2, rgba(0, 0, 0, 0.03));
  font-size: 12px;
}

.notes-settings-form {
  display: grid;
  gap: 12px;
  max-width: 560px;
}

.notes-settings-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
