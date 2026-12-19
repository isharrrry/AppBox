<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import {
  ApiError,
  Card,
  Icon,
  PageHead,
  listRegisteredSkins,
  usePluginCtx,
  type PluginSkinDef,
} from '@apphub/sdk'
import {
  DEFAULT_BRAND,
  THEME_LABEL,
  applyOverlay,
  initTheme,
  normalizeThemeMode,
  setThemeMode,
  type ThemeMode,
} from './theme'

/**
 * 皮肤样式设置 Tab（settingsTabs id=apphub-theme）。
 *
 * 保留旧「界面与外观」卡的能力：品牌标题/副标题/页签图标；并承接主题三档、皮肤选择与
 * 自定义 CSS 变量。所有读取与保存都走 `/api/plugins/apphub-theme/settings`（ctx.settings），
 * 保存成功后同步 localStorage 首帧键、页面覆盖层与品牌，并广播给顶栏按钮组件。
 */

// 用 type 而非 interface：保存补丁要按 Record<string, unknown> 传给 ctx.settings.save，
// 对象类型别名带隐式索引签名，interface 不会（TS 的已知差异）。
type ThemeSettings = {
  app_title: string
  app_subtitle: string
  logo: string
  theme_mode: ThemeMode
  active_skin_id: string
  custom_tokens: Record<string, string>
}

interface TokenRow {
  key: string
  value: string
}

const MAX_LOGO_BYTES = 200 * 1024

const DEFAULTS: ThemeSettings = {
  app_title: DEFAULT_BRAND.title,
  app_subtitle: DEFAULT_BRAND.subtitle,
  logo: DEFAULT_BRAND.logo,
  theme_mode: 'auto',
  active_skin_id: '',
  custom_tokens: {},
}

const THEME_OPTIONS: Array<{ mode: ThemeMode; label: string; icon: string }> = [
  { mode: 'auto', label: THEME_LABEL.auto, icon: 'disc' },
  { mode: 'light', label: THEME_LABEL.light, icon: 'sun' },
  { mode: 'dark', label: THEME_LABEL.dark, icon: 'moon' },
]

const ctx = usePluginCtx()

const form = reactive<ThemeSettings>({ ...DEFAULTS, custom_tokens: {} })
const tokenRows = ref<TokenRow[]>([])
const skins = ref<PluginSkinDef[]>([])
const fingerprint = ref<string | undefined>(undefined)
const logoInput = ref<HTMLInputElement | null>(null)
const logoFileName = ref('未选择文件')
const lastSaved = ref<ThemeSettings>(cloneSettings(DEFAULTS))
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const message = ref('')

const skinOptions = computed(() => [
  { id: '', name: '默认皮肤' },
  ...skins.value.map((skin) => ({ id: skin.id, name: skin.name || skin.id })),
])

let offAppearance: (() => void) | null = null

function cloneSettings(value: ThemeSettings): ThemeSettings {
  return { ...value, custom_tokens: { ...value.custom_tokens } }
}

function refreshSkins(): void {
  // 皮肤由其它插件通过 ctx.theme.registerSkin 登记到宿主注册表，这里每次读取时刷新一份快照。
  skins.value = listRegisteredSkins()
}

function skinById(id: string): PluginSkinDef | null {
  if (!id) return null
  return skins.value.find((item) => item.id === id) ?? listRegisteredSkins().find((item) => item.id === id) ?? null
}

function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message || `保存失败（${err.code}）`
  return err instanceof Error ? err.message : String(err)
}

function sizeText(bytes: number): string {
  return bytes >= 1024 ? `${Math.round(bytes / 1024)} KB` : `${bytes} B`
}

/** 把后端 values（可能缺字段）规整进表单与变量行，返回规整后的完整设置。 */
function applyValues(raw: Record<string, any> | undefined): ThemeSettings {
  const values = raw ?? {}
  const tokenSource =
    values.custom_tokens && typeof values.custom_tokens === 'object' && !Array.isArray(values.custom_tokens)
      ? (values.custom_tokens as Record<string, unknown>)
      : {}
  const customTokens: Record<string, string> = {}
  for (const [key, value] of Object.entries(tokenSource)) {
    if (typeof value === 'string') customTokens[key] = value
  }
  const next: ThemeSettings = {
    app_title: typeof values.app_title === 'string' ? values.app_title : DEFAULTS.app_title,
    app_subtitle: typeof values.app_subtitle === 'string' ? values.app_subtitle : DEFAULTS.app_subtitle,
    logo: typeof values.logo === 'string' ? values.logo : DEFAULTS.logo,
    theme_mode: normalizeThemeMode(values.theme_mode),
    active_skin_id: typeof values.active_skin_id === 'string' ? values.active_skin_id : '',
    custom_tokens: customTokens,
  }
  form.app_title = next.app_title
  form.app_subtitle = next.app_subtitle
  form.logo = next.logo
  form.theme_mode = next.theme_mode
  form.active_skin_id = next.active_skin_id
  form.custom_tokens = { ...customTokens }
  tokenRows.value = Object.entries(customTokens).map(([key, value]) => ({ key, value }))
  lastSaved.value = cloneSettings(next)
  return next
}

function snapshotForm(): ThemeSettings {
  return cloneSettings({
    app_title: form.app_title,
    app_subtitle: form.app_subtitle,
    logo: form.logo,
    theme_mode: normalizeThemeMode(form.theme_mode),
    active_skin_id: form.active_skin_id,
    custom_tokens: form.custom_tokens,
  })
}

/** 只同步主题档位与覆盖层（页面加载/预览用，不触发品牌广播）。 */
function syncThemeAndOverlay(next: ThemeSettings): void {
  // localStorage['as.apphub.theme'] 是首帧脚本唯一认的键，必须与设置值保持一致。
  setThemeMode(next.theme_mode)
  applyOverlay(skinById(next.active_skin_id), next.custom_tokens)
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const snapshot = await ctx.settings.get()
    const next = applyValues(snapshot?.values ?? {})
    fingerprint.value = snapshot?.fingerprint
    refreshSkins()
    syncThemeAndOverlay(next)
  } catch (err) {
    error.value = `读取皮肤样式设置失败：${errorMessage(err)}`
  } finally {
    loading.value = false
  }
}

function buildCustomTokens(): Record<string, string> | string {
  const out: Record<string, string> = {}
  for (let index = 0; index < tokenRows.value.length; index += 1) {
    const row = tokenRows.value[index]
    const key = row.key.trim()
    const value = row.value.trim()
    // 整行为空视为「占位行」，直接忽略；只填一半则提示用户补全。
    if (!key && !value) continue
    if (!key || !value) return `自定义变量第 ${index + 1} 行需要同时填写变量名和值`
    if (!/^--[a-z0-9-]+$/.test(key)) {
      return `自定义变量名「${key}」不合法：必须以 -- 开头，且只含小写字母、数字与连字符`
    }
    // 危险片段前端先挡一次；颜色/长度/字体族的完整白名单由后端保存时校验并给出报错。
    if (/(url\(|expression\(|javascript:|[;{}<>\\]|@import)/i.test(value)) {
      return `自定义变量「${key}」的值包含不允许的片段`
    }
    out[key] = value
  }
  return out
}

async function savePatch(patch: Record<string, unknown>, okMessage: string): Promise<void> {
  saving.value = true
  error.value = ''
  message.value = ''
  try {
    const result = await ctx.settings.save(patch, fingerprint.value)
    const next = applyValues(result?.values ?? { ...snapshotForm(), ...patch })
    if (result?.fingerprint !== undefined) fingerprint.value = result.fingerprint
    // 保存成功：同步首帧键 + 覆盖层 + 品牌，并广播给顶栏按钮（它负责更新状态）。
    syncThemeAndOverlay(next)
    const brand = { title: next.app_title, subtitle: next.app_subtitle, logo: next.logo }
      // 品牌只在常驻的顶栏 ThemeButton 上下文里应用（它随插件 active 常驻）；
      // 这里若也调 ctx.brand.apply，离开设置 Tab 卸载本组件时会把品牌重置掉。
      ctx.events.emit('theme:brand-changed', brand)
    message.value = okMessage
    ctx.ui.toast(okMessage, 'success')
  } catch (err) {
    if (err instanceof ApiError && err.code === 6035) {
      const conflict = '设置已被其他窗口或标签页修改，正在重新载入；请确认最新内容后再保存'
      ctx.ui.toast(conflict, 'error')
      // 指纹冲突：重新 get 最新值与指纹，避免用户反复对着过期草稿保存失败。
      await load()
      // load() 开头会清空旧错误；若重新读取成功，把冲突提示留在页面上直到下一次操作。
      if (!error.value) error.value = conflict
      return
    }
    error.value = errorMessage(err)
    ctx.ui.toast(error.value, 'error')
  } finally {
    saving.value = false
  }
}

async function onSave(): Promise<void> {
  const tokens = buildCustomTokens()
  if (typeof tokens === 'string') {
    error.value = tokens
    ctx.ui.toast(tokens, 'error')
    return
  }
  const title = form.app_title.trim()
  const subtitle = form.app_subtitle.trim()
  const patch: ThemeSettings = {
    // 空标题沿用上次保存值：保持旧卡「空标题会被后端忽略并保留原值」的语义。
    app_title: title || lastSaved.value.app_title || DEFAULTS.app_title,
    app_subtitle: subtitle,
    logo: form.logo,
    theme_mode: normalizeThemeMode(form.theme_mode),
    active_skin_id: form.active_skin_id,
    custom_tokens: tokens,
  }
  await savePatch(patch, '皮肤样式设置已保存')
}

async function onResetDefaults(): Promise<void> {
  Object.assign(form, DEFAULTS, { custom_tokens: {} })
  tokenRows.value = []
  await savePatch(cloneSettings(DEFAULTS), '已恢复皮肤样式默认设置')
}

function onPickTheme(mode: ThemeMode): void {
  form.theme_mode = mode
  // 点选即预览：立刻改 <html data-theme> 与首帧键；是否落盘仍以「保存」为准。
  setThemeMode(mode)
}

function onPickLogo(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return

  if (!file.type.startsWith('image/')) {
    ctx.ui.toast(`只接受图片文件（这个是 ${file.type || '未知类型'}）`, 'error')
    logoFileName.value = '未选择文件'
    input.value = ''
    return
  }
  if (file.size > MAX_LOGO_BYTES) {
    ctx.ui.toast(`页签图标不能超过 200 KB（这个 ${sizeText(file.size)}）`, 'error')
    logoFileName.value = '未选择文件'
    input.value = ''
    return
  }

  logoFileName.value = file.name
  const reader = new FileReader()
  reader.onload = () => {
    form.logo = String(reader.result ?? '')
  }
  reader.onerror = () => ctx.ui.toast('这个文件读不出来，换一张图片试试', 'error')
  reader.readAsDataURL(file)
  // 清掉选择框，否则再选同一个文件不会触发 change。
  input.value = ''
}

function onClearLogo(): void {
  form.logo = ''
  logoFileName.value = '未选择文件'
  if (logoInput.value) logoInput.value.value = ''
}

function onRestoreDefaultLogo(): void {
  // 内置页签图标对应「logo 为空串」；保存后壳按空串恢复 index.html 里的默认图标。
  form.logo = ''
  logoFileName.value = '未选择文件'
  if (logoInput.value) logoInput.value.value = ''
}

function pickLogoFile(): void {
  logoInput.value?.click()
}

function addTokenRow(): void {
  tokenRows.value.push({ key: '', value: '' })
}

function removeTokenRow(index: number): void {
  tokenRows.value.splice(index, 1)
}

onMounted(() => {
  initTheme()
  void load()
  // 其它插件的皮肤注册可能晚于本设置页首轮读取：收到
  // 外观刷新事件时重新扫描皮肤注册表，保证「当前皮肤」下拉能及时列出新皮肤。
  offAppearance = ctx.events.on('theme:appearance-changed', () => {
    refreshSkins()
  })
})

onBeforeUnmount(() => {
  offAppearance?.()
  offAppearance = null
})
</script>

<template>
  <div class="page">
    <PageHead
      title="皮肤样式"
      sub="应用标题、页签图标、主题三档、皮肤与自定义 CSS 变量；保存后立即生效"
    >
      <template #actions>
        <button
          class="btn"
          type="button"
          :disabled="loading || saving"
          data-testid="theme-settings-reload"
          @click="load"
        >
          <Icon name="refresh" :size="14" />{{ loading ? '读取中…' : '刷新' }}
        </button>
      </template>
    </PageHead>

    <div v-if="error" class="finding bad" data-testid="theme-settings-error">
      <Icon name="alert" :size="14" />{{ error }}
    </div>
    <div v-if="message" class="finding ok" data-testid="theme-settings-message">
      <Icon name="check" :size="14" />{{ message }}
    </div>

    <Card title="界面与外观" note="改完立即生效；浏览器页签的标题与图标同步更新">
      <div class="form-row">
        <label class="field">
          <span class="field-label">应用标题</span>
          <input
            v-model="form.app_title"
            class="input"
            type="text"
            maxlength="60"
            aria-label="应用标题"
            data-testid="theme-app-title"
          />
          <span class="field-hint">空标题会被后端忽略并保留原值</span>
        </label>
        <label class="field">
          <span class="field-label">应用副标题</span>
          <input
            v-model="form.app_subtitle"
            class="input"
            type="text"
            maxlength="80"
            aria-label="应用副标题"
            data-testid="theme-app-subtitle"
          />
          <span class="field-hint">显示在标题旁边的小字，可以留空</span>
        </label>
      </div>

      <div class="set-logo">
        <div class="set-logo-preview">
          <img v-if="form.logo" class="set-logo-img" :src="form.logo" alt="页签图标预览" />
          <Icon v-else name="disc" :size="22" />
        </div>
        <label class="field">
          <span class="field-label">页签图标</span>
          <div class="set-file-row">
            <input
              ref="logoInput"
              class="set-file-input"
              type="file"
              accept="image/*"
              aria-label="页签图标文件"
              data-testid="theme-logo-file"
              @change="onPickLogo"
            />
            <button
              type="button"
              class="btn"
              data-testid="theme-logo-pick"
              @click="pickLogoFile"
            >
              选择文件
            </button>
            <span class="set-file-name dim" data-testid="theme-logo-name">{{ logoFileName }}</span>
          </div>
          <span class="field-hint">
            只接受不超过 200 KB 的图片，读成 data URI 存进设置；空串表示用内置图标
          </span>
        </label>
        <button
          class="btn btn-text"
          type="button"
          :disabled="!form.logo"
          data-testid="theme-logo-clear"
          @click="onClearLogo"
        >
          <Icon name="x" :size="14" />清除自定义图标
        </button>
        <button
          class="btn btn-text"
          type="button"
          :disabled="!form.logo"
          data-testid="theme-logo-restore"
          @click="onRestoreDefaultLogo"
        >
          <Icon name="refresh" :size="14" />恢复默认图标
        </button>
      </div>
    </Card>

    <Card title="主题模式" note="点选即时预览；保存后写入插件设置并同步首帧防闪白键">
      <div class="theme-picks" role="group" aria-label="主题模式">
        <button
          v-for="option in THEME_OPTIONS"
          :key="option.mode"
          class="theme-pick"
          :class="{ 'is-active': form.theme_mode === option.mode }"
          type="button"
          :aria-pressed="form.theme_mode === option.mode"
          :data-testid="`theme-mode-${option.mode}`"
          @click="onPickTheme(option.mode)"
        >
          <Icon :name="option.icon" :size="16" />
          <span>{{ option.label }}</span>
        </button>
      </div>
      <p class="set-note">
        <Icon name="info" :size="14" />
        <span>三档轮转：跟随系统 / 浅色 / 深色；顶栏按钮点一下按同样顺序切换。</span>
      </p>
    </Card>

    <Card title="皮肤" note="皮肤由其它插件通过注册表提供；未选择时使用壳默认皮肤">
      <div class="form-row">
        <label class="field">
          <span class="field-label">当前皮肤</span>
          <select
            v-model="form.active_skin_id"
            class="input"
            aria-label="当前皮肤"
            data-testid="theme-skin-select"
          >
            <option v-for="skin in skinOptions" :key="skin.id" :value="skin.id">{{ skin.name }}</option>
          </select>
          <span v-if="skins.length" class="field-hint">
            已注册 {{ skins.length }} 套皮肤；切换后保存生效
          </span>
          <span v-else class="field-hint">当前没有其它插件注册皮肤，使用默认皮肤即可</span>
        </label>
      </div>
    </Card>

    <Card
      title="自定义 CSS 变量"
      note="只允许颜色（#hex / rgb / rgba / hsl / hsla）、长度或数值、字体族；保存时后端会再次校验，危险片段一律拒绝"
    >
      <div class="token-list">
        <div v-for="(row, index) in tokenRows" :key="index" class="token-row">
          <input
            v-model="row.key"
            class="input mono"
            type="text"
            spellcheck="false"
            placeholder="--color-bg"
            :aria-label="`第 ${index + 1} 个变量名`"
            data-testid="theme-token-key"
          />
          <input
            v-model="row.value"
            class="input mono"
            type="text"
            spellcheck="false"
            placeholder="#ffffff 或 8px"
            :aria-label="`第 ${index + 1} 个变量值`"
            data-testid="theme-token-value"
          />
          <button
            class="btn btn-text"
            type="button"
            :title="`删除第 ${index + 1} 个变量`"
            :aria-label="`删除第 ${index + 1} 个变量`"
            @click="removeTokenRow(index)"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <p v-if="!tokenRows.length" class="dim token-empty">
          还没有自定义变量：点下面「添加变量」增加一行，例如
          <span class="mono">--color-bg = #f7f9fb</span>。
        </p>
      </div>
      <div class="token-actions">
        <button class="btn" type="button" data-testid="theme-token-add" @click="addTokenRow">
          <Icon name="plus" :size="14" />添加变量
        </button>
      </div>
    </Card>

    <div class="set-actions">
      <button
        class="btn btn-primary"
        type="button"
        :disabled="saving || loading"
        data-testid="theme-settings-save"
        @click="onSave"
      >
        <Icon name="check" :size="14" />{{ saving ? '保存中…' : '保存' }}
      </button>
      <button
        class="btn"
        type="button"
        :disabled="saving || loading"
        data-testid="theme-settings-reset"
        @click="onResetDefaults"
      >
        <Icon name="refresh" :size="14" />恢复默认
      </button>
    </div>
  </div>
</template>

<style scoped>
.set-note {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 10px 0 0;
  font-size: 11px;
  color: var(--faint);
}

.set-logo {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  align-items: flex-end;
  margin-top: 16px;
}

.set-logo-preview {
  flex: none;
  width: 52px;
  height: 52px;
  display: grid;
  place-items: center;
  border: 1px solid var(--control);
  border-radius: var(--r-control);
  background: var(--raised);
  color: var(--faint);
  overflow: hidden;
}

.set-logo-img {
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.set-logo .field {
  flex: 1;
  min-width: 220px;
}

.set-file-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 34px;
}

.set-file-input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}

.set-file-name {
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 220px;
}

.set-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  padding: 2px 2px 8px;
}

.theme-picks {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.theme-pick {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 12px;
  border: 1px solid var(--control);
  border-radius: var(--r-control);
  background: var(--raised);
  color: inherit;
  font-size: 13px;
  cursor: pointer;
}

.theme-pick.is-active {
  border-color: var(--accent, #1b6c80);
  color: var(--accent, #1b6c80);
  font-weight: 600;
}

.token-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.token-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.token-row .input {
  flex: 1;
  min-width: 0;
}

.token-row .input:first-child {
  max-width: 260px;
}

.token-empty {
  margin: 4px 0 0;
  font-size: 12px;
}

.token-actions {
  margin-top: 10px;
}
</style>
