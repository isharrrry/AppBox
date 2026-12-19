<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import Card from '@/ui/Card.vue'
import Icon from '@/ui/Icon.vue'
import { ApiError, describeError, request } from '@/api/http'
import { notifyPluginsChanged } from '@/store/shell'

/**
 * 纯 schema 插件设置表单。
 *
 * 适用于「只声明 schema、不提供自定义设置组件」的插件 Tab：按字段类型自动渲染简单输入，
 * 走统一的 `GET/PUT /api/plugins/{id}/settings` 通道（SettingsHub），并在保存时带 fingerprint：
 * - 只提交改动过的字段；secret 字段留空表示不改；
 * - 保存遇 6035（外部修改导致指纹不符）时提示重新载入，绝不覆盖别人的修改；
 * - 「恢复默认」按 schema 默认值整包提交，secret 字段不动。
 */

const props = defineProps<{
  pluginId: string
  schema?: Record<string, unknown> | null
}>()

/** 设置文件被外部修改时 SettingsHub 返回的业务码（§4.7）。 */
const CODE_PLUGIN_CONFIG_CONFLICT = 6035

interface SchemaFieldSpec {
  type?: string
  label?: string
  default?: unknown
  min?: number
  max?: number
  step?: number
  maxLength?: number
  max_length?: number
  options?: unknown[]
  enum?: unknown[]
  placeholder?: string
  help?: string
  description?: string
  [key: string]: unknown
}

interface SettingsSnapshot {
  pluginId?: string
  revision?: number
  fingerprint?: string
  values?: Record<string, unknown>
  secrets?: Record<string, boolean>
  schemaDef?: Record<string, SchemaFieldSpec> | null
}

const snapshot = ref<SettingsSnapshot | null>(null)
const loading = ref(false)
const saving = ref(false)
const resetting = ref(false)
const loadError = ref('')
const formError = ref('')
const conflict = ref(false)

const form = reactive<Record<string, any>>({})
const baselineValues = reactive<Record<string, unknown>>({})
const secretSet = reactive<Record<string, boolean>>({})

/** 把 manifest 的 `{fields: {...}}` 与 SettingsHub 的扁平 `{field: spec}` 归一成同一种形状。 */
function normalizeFields(raw: unknown): Record<string, SchemaFieldSpec> {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {}
  const obj = raw as Record<string, unknown>
  const source =
    obj.fields && typeof obj.fields === 'object' && !Array.isArray(obj.fields)
      ? (obj.fields as Record<string, unknown>)
      : obj
  const out: Record<string, SchemaFieldSpec> = {}
  for (const [key, value] of Object.entries(source)) {
    if (key === 'fields') continue
    if (!value || typeof value !== 'object' || Array.isArray(value)) continue
    out[key] = value as SchemaFieldSpec
  }
  return out
}

const fields = computed<Record<string, SchemaFieldSpec>>(() => {
  const runtimeDef = snapshot.value?.schemaDef
  if (runtimeDef && typeof runtimeDef === 'object' && Object.keys(runtimeDef).length) {
    return normalizeFields(runtimeDef)
  }
  return normalizeFields(props.schema)
})

const fieldEntries = computed(() => Object.entries(fields.value))

function fieldType(spec: SchemaFieldSpec): string {
  const raw = String(spec.type ?? 'string').toLowerCase()
  if (raw === 'int' || raw === 'long') return 'integer'
  if (
    raw === 'text' ||
    raw === 'secret' ||
    raw === 'number' ||
    raw === 'integer' ||
    raw === 'boolean' ||
    raw === 'select' ||
    raw === 'object' ||
    raw === 'array'
  ) {
    return raw
  }
  return 'string'
}

/** 与 SettingsHub 一致：type=secret 或键名含 password/passwd/secret/token 都按 secret 处理。 */
function isSecretField(key: string, spec: SchemaFieldSpec): boolean {
  if (spec.type === 'secret') return true
  return /(password|passwd|secret|token)/i.test(key)
}

function optionList(spec: SchemaFieldSpec): Array<{ label: string; value: unknown }> {
  const raw = Array.isArray(spec.options) ? spec.options : Array.isArray(spec.enum) ? spec.enum : []
  return raw.map((item) => {
    if (item && typeof item === 'object' && !Array.isArray(item)) {
      const obj = item as Record<string, unknown>
      const value = 'value' in obj ? obj.value : 'id' in obj ? obj.id : obj
      return { label: String(obj.label ?? obj.name ?? value ?? ''), value }
    }
    return { label: String(item), value: item }
  })
}

function fieldLabel(key: string, spec: SchemaFieldSpec): string {
  return spec.label || key
}

function fieldHelp(spec: SchemaFieldSpec): string {
  return spec.help || spec.description || ''
}

function deepClone<T>(value: T): T {
  if (value === undefined || value === null) return value
  try {
    return JSON.parse(JSON.stringify(value)) as T
  } catch {
    return value
  }
}

/** 从 schema 取默认值的实际类型；没有 default 时按字段类型给空值。 */
function actualDefault(spec: SchemaFieldSpec): unknown {
  if ('default' in spec && spec.default !== undefined) return deepClone(spec.default)
  const type = fieldType(spec)
  if (type === 'boolean') return false
  if (type === 'number' || type === 'integer') return ''
  if (type === 'object') return {}
  if (type === 'array') return []
  if (type === 'select') return optionList(spec)[0]?.value ?? ''
  return ''
}

/** schema 实际值 → 表单编辑值（object/array 用 JSON 文本编辑，方便不引入复杂子表单）。 */
function toFormValue(key: string, spec: SchemaFieldSpec, value: unknown): unknown {
  const type = fieldType(spec)
  if (isSecretField(key, spec)) return ''
  if (type === 'boolean') return Boolean(value)
  if (type === 'number' || type === 'integer') {
    if (value === undefined || value === null || value === '') return ''
    const num = Number(value)
    return Number.isFinite(num) ? num : ''
  }
  if (type === 'object' || type === 'array') {
    const fallback = type === 'object' ? {} : []
    const actual = value === undefined || value === null ? fallback : value
    try {
      return JSON.stringify(actual, null, 2)
    } catch {
      return type === 'object' ? '{}' : '[]'
    }
  }
  if (type === 'select') return value === undefined || value === null ? '' : value
  return value === undefined || value === null ? '' : String(value)
}

function applySnapshot(next: SettingsSnapshot): void {
  snapshot.value = next && typeof next === 'object' ? next : {}
  const values =
    next?.values && typeof next.values === 'object' && !Array.isArray(next.values)
      ? next.values
      : {}
  const secrets =
    next?.secrets && typeof next.secrets === 'object' && !Array.isArray(next.secrets)
      ? next.secrets
      : {}

  // 清掉已不在 schema 里的旧键，避免插件更新后残留脏字段。
  const validKeys = new Set(Object.keys(fields.value))
  for (const key of Object.keys(form)) {
    if (!validKeys.has(key)) {
      delete form[key]
      delete baselineValues[key]
      delete secretSet[key]
    }
  }

  for (const [key, spec] of Object.entries(fields.value)) {
    secretSet[key] = Boolean(secrets[key])
    if (isSecretField(key, spec)) {
      form[key] = ''
      baselineValues[key] = ''
      continue
    }
    const actual = key in values ? deepClone(values[key]) : actualDefault(spec)
    baselineValues[key] = deepClone(actual)
    form[key] = toFormValue(key, spec, actual)
  }
}

let loadSeq = 0
async function load(): Promise<void> {
  const seq = ++loadSeq
  loading.value = true
  try {
    const data = await request<SettingsSnapshot>(
      `/api/plugins/${encodeURIComponent(props.pluginId)}/settings`,
    )
    if (seq !== loadSeq) return
    applySnapshot(data ?? {})
    loadError.value = ''
    formError.value = ''
    conflict.value = false
  } catch (error) {
    if (seq !== loadSeq) return
    loadError.value = describeError(error)
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

onMounted(() => {
  void load()
})

watch(
  () => props.pluginId,
  (next, prev) => {
    if (next && next !== prev) void load()
  },
)

function valuesEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (a && b && typeof a === 'object' && typeof b === 'object') {
    try {
      return JSON.stringify(a) === JSON.stringify(b)
    } catch {
      return false
    }
  }
  return false
}

/** 把表单值校验并转回 schema 类型；只返回与 baseline 不同的字段。 */
function buildPatch(): { patch: Record<string, unknown> } | { error: string } {
  const patch: Record<string, unknown> = {}
  for (const [key, spec] of Object.entries(fields.value)) {
    const label = fieldLabel(key, spec)
    const type = fieldType(spec)

    if (isSecretField(key, spec)) {
      const raw = String(form[key] ?? '')
      if (raw !== '') {
        if (raw.trim() !== raw) return { error: `字段「${label}」首尾不能有空白字符` }
        patch[key] = raw
      }
      continue
    }

    const current = form[key]
    let parsed: unknown
    if (type === 'number' || type === 'integer') {
      if (current === '' || current === null || current === undefined) {
        if (baselineValues[key] !== '') return { error: `字段「${label}」不能为空` }
        parsed = ''
      } else {
        const num = Number(current)
        if (!Number.isFinite(num)) return { error: `字段「${label}」必须是数字` }
        if (type === 'integer' && !Number.isInteger(num)) {
          return { error: `字段「${label}」必须是整数` }
        }
        if (spec.min !== undefined && num < Number(spec.min)) {
          return { error: `字段「${label}」不能小于 ${spec.min}` }
        }
        if (spec.max !== undefined && num > Number(spec.max)) {
          return { error: `字段「${label}」不能大于 ${spec.max}` }
        }
        parsed = num
      }
    } else if (type === 'object' || type === 'array') {
      const text = String(current ?? '').trim()
      if (!text) {
        parsed = type === 'object' ? {} : []
      } else {
        try {
          parsed = JSON.parse(text)
        } catch {
          return { error: `字段「${label}」不是合法 JSON` }
        }
      }
      if (type === 'object' && (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed))) {
        return { error: `字段「${label}」必须是 JSON 对象` }
      }
      if (type === 'array' && !Array.isArray(parsed)) {
        return { error: `字段「${label}」必须是 JSON 数组` }
      }
    } else if (type === 'boolean') {
      parsed = Boolean(current)
    } else if (type === 'select') {
      const matched = optionList(spec).find((item) => String(item.value) === String(current))
      parsed = matched ? matched.value : current
      const options = optionList(spec)
      if (options.length && !matched && !options.some((item) => Object.is(item.value, current))) {
        return { error: `字段「${label}」取值不在允许列表内` }
      }
    } else {
      const text = String(current ?? '')
      parsed = text
      const maxLen = spec.maxLength ?? spec.max_length
      if (typeof maxLen === 'number' && text.length > maxLen) {
        return { error: `字段「${label}」超过最大长度 ${maxLen}` }
      }
    }

    if (!valuesEqual(parsed, baselineValues[key])) patch[key] = parsed
  }
  return { patch }
}

async function putSettings(patch: Record<string, unknown>): Promise<SettingsSnapshot> {
  const saved = await request<SettingsSnapshot>(
    `/api/plugins/${encodeURIComponent(props.pluginId)}/settings`,
    {
      method: 'PUT',
      body: { patch, fingerprint: snapshot.value?.fingerprint },
    },
  )
  return saved && typeof saved === 'object' ? saved : {}
}

function handleSaveError(error: unknown): void {
  if (error instanceof ApiError && error.code === CODE_PLUGIN_CONFIG_CONFLICT) {
    conflict.value = true
    ElMessage.warning('插件设置文件已被外部修改（6035），请重新载入后再保存')
    return
  }
  ElMessage.error(describeError(error))
}

async function onSave(): Promise<void> {
  const built = buildPatch()
  if ('error' in built) {
    formError.value = built.error
    ElMessage.warning(built.error)
    return
  }
  formError.value = ''
  if (Object.keys(built.patch).length === 0) {
    ElMessage.info('没有需要保存的改动')
    return
  }

  saving.value = true
  try {
    const saved = await putSettings(built.patch)
    applySnapshot(saved)
    conflict.value = false
    notifyPluginsChanged()
    ElMessage.success('已保存插件设置')
  } catch (error) {
    handleSaveError(error)
  } finally {
    saving.value = false
  }
}

/** 恢复默认：非 secret 字段发送 schema 默认值（无默认值时发 null 让 SettingsHub 删掉显式值）。 */
async function onResetDefault(): Promise<void> {
  const patch: Record<string, unknown> = {}
  for (const [key, spec] of Object.entries(fields.value)) {
    if (isSecretField(key, spec)) continue
    patch[key] = 'default' in spec && spec.default !== undefined ? deepClone(spec.default) : null
  }
  if (!Object.keys(patch).length) {
    ElMessage.info('没有可恢复默认的设置项')
    return
  }

  resetting.value = true
  try {
    const saved = await putSettings(patch)
    applySnapshot(saved)
    conflict.value = false
    notifyPluginsChanged()
    ElMessage.success('已恢复默认设置')
  } catch (error) {
    handleSaveError(error)
  } finally {
    resetting.value = false
  }
}
</script>

<template>
  <Card title="插件设置" :note="`${pluginId} · 按插件声明的 schema 自动生成`">
    <template #head>
      <button class="btn schema-reload" type="button" :disabled="loading" @click="load">
        <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '重新载入' }}
      </button>
    </template>

    <div v-if="loadError" class="finding bad">
      <Icon name="alert" :size="14" />读取插件设置失败：{{ loadError }}
    </div>

    <div v-if="conflict" class="schema-conflict" role="alert">
      <span>设置文件已被外部修改（指纹不符，6035），请重新载入后再保存。</span>
      <button class="btn schema-conflict-reload" type="button" @click="load">重新载入</button>
    </div>

    <div v-if="loading && !snapshot" class="dim">正在读取插件设置…</div>

    <form v-else-if="snapshot" class="schema-form" @submit.prevent="onSave">
      <p v-if="!fieldEntries.length" class="dim">该插件没有声明可编辑的设置项。</p>

      <div v-for="[key, spec] in fieldEntries" :key="key" class="schema-field" :data-field="key">
        <template v-if="fieldType(spec) === 'boolean'">
          <label class="app-inline-check schema-check">
            <input v-model="form[key]" type="checkbox" :aria-label="fieldLabel(key, spec)" />
            <span>{{ fieldLabel(key, spec) }}</span>
            <code class="schema-key">{{ key }}</code>
          </label>
        </template>

        <label v-else class="field">
          <span class="field-label">
            {{ fieldLabel(key, spec) }}
            <code class="schema-key">{{ key }}</code>
            <em v-if="isSecretField(key, spec) && secretSet[key]" class="dim">已设置，留空表示不改</em>
          </span>

          <select
            v-if="fieldType(spec) === 'select'"
            v-model="form[key]"
            class="select"
            :aria-label="fieldLabel(key, spec)"
          >
            <option v-for="opt in optionList(spec)" :key="String(opt.value)" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>

          <textarea
            v-else-if="
              fieldType(spec) === 'object' || fieldType(spec) === 'array' || fieldType(spec) === 'text'
            "
            v-model="form[key]"
            class="input schema-json mono"
            :rows="fieldType(spec) === 'text' ? 4 : 5"
            spellcheck="false"
            :aria-label="fieldLabel(key, spec)"
            :placeholder="fieldType(spec) === 'object' ? '{}' : fieldType(spec) === 'array' ? '[]' : ''"
          />

          <input
            v-else-if="fieldType(spec) === 'number' || fieldType(spec) === 'integer'"
            v-model.number="form[key]"
            class="input"
            type="number"
            :min="spec.min"
            :max="spec.max"
            :step="fieldType(spec) === 'integer' ? 1 : (spec.step ?? 'any')"
            :aria-label="fieldLabel(key, spec)"
          />

          <input
            v-else-if="isSecretField(key, spec)"
            v-model="form[key]"
            class="input"
            type="password"
            autocomplete="new-password"
            :aria-label="fieldLabel(key, spec)"
            :placeholder="secretSet[key] ? '已设置，留空表示不改' : '请输入'"
          />

          <input
            v-else
            v-model="form[key]"
            class="input"
            type="text"
            :maxlength="spec.maxLength ?? spec.max_length"
            :placeholder="spec.placeholder"
            :aria-label="fieldLabel(key, spec)"
          />

          <span v-if="fieldHelp(spec)" class="field-hint">{{ fieldHelp(spec) }}</span>
        </label>

        <span v-if="fieldType(spec) === 'boolean' && fieldHelp(spec)" class="field-hint">
          {{ fieldHelp(spec) }}
        </span>
      </div>

      <div class="set-actions schema-actions">
        <!-- 显式 onClick：jsdom 与部分嵌入环境里点击 submit 按钮不一定派发 form submit，直接调用更稳。 -->
        <button
          class="btn btn-primary schema-save"
          type="button"
          :disabled="saving || resetting"
          @click="onSave"
        >
          <Icon name="check" :size="14" />{{ saving ? '保存中…' : '保存' }}
        </button>
        <button
          class="btn schema-reset"
          type="button"
          :disabled="saving || resetting"
          @click="onResetDefault"
        >
          <Icon name="refresh" :size="14" />{{ resetting ? '恢复中…' : '恢复默认' }}
        </button>
        <span v-if="formError" class="field-error">{{ formError }}</span>
        <span v-else class="field-hint">只提交改动过的字段；secret 字段留空表示不改</span>
      </div>
    </form>
  </Card>
</template>
