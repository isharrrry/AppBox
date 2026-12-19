<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted } from 'vue'
import { Icon, listRegisteredSkins, usePluginCtx } from '@apphub/sdk'
import {
  DEFAULT_BRAND,
  applyOverlay,
  cycleThemeMode,
  disposeTheme,
  initTheme,
  normalizeThemeMode,
  resolvedTheme,
  setThemeMode,
  themeMode,
  themeView,
} from './theme'

/**
 * 顶栏主题按钮（槽位 `shell.topbar.actions`，优先级 10）。
 *
 * 保留旧 Shell 中 `.topbar-theme` 按钮的 DOM/类/提示：点一下按 auto → light → dark 轮转，
 * 文案用 themeView 的 label，title/aria-label 用 hint/aria。
 * 挂载时负责三件事：`initTheme()` 先用本机偏好落一次主题；读取插件设置后以保存值为准
 * 设置主题模式并应用品牌；监听 `theme:brand-changed` 让设置页保存后即时联动。
 */

const ctx = usePluginCtx()

const theme = computed(() => themeView(themeMode.value, resolvedTheme.value))

let offBrand: (() => void) | null = null
let offAppearance: (() => void) | null = null
let disposed = false
let appearanceSeq = 0

function brandFromValues(values: Record<string, any>) {
  return {
    title: typeof values.app_title === 'string' ? values.app_title : DEFAULT_BRAND.title,
    subtitle: typeof values.app_subtitle === 'string' ? values.app_subtitle : DEFAULT_BRAND.subtitle,
    logo: typeof values.logo === 'string' ? values.logo : DEFAULT_BRAND.logo,
  }
}

function applyAppearance(values: Record<string, any>): void {
  if (values.theme_mode !== undefined) {
    // 插件设置是保存后的权威值；setThemeMode 会同时写 localStorage 供首帧内联脚本读取。
    setThemeMode(normalizeThemeMode(values.theme_mode))
  }
  const skinId = typeof values.active_skin_id === 'string' ? values.active_skin_id : ''
  const skin = skinId ? listRegisteredSkins().find((item) => item.id === skinId) ?? null : null
  const tokens =
    values.custom_tokens && typeof values.custom_tokens === 'object' && !Array.isArray(values.custom_tokens)
      ? (values.custom_tokens as Record<string, string>)
      : {}
  applyOverlay(skin, tokens)
}

/**
 * 其它插件写入皮肤设置后会广播 theme:appearance-changed：
 * 这里重新读取 apphub-theme 设置并应用覆盖层，避免要求用户刷新整页。
 */
async function refreshAppearance(): Promise<void> {
  const seq = ++appearanceSeq
  try {
    const snapshot = await ctx.settings.get()
    // 卸载或已有更新的刷新请求：丢弃过期响应，避免卸载后重新写回覆盖层、
    // 或旧设置覆盖刚到达的新设置。
    if (disposed || seq !== appearanceSeq) return
    applyAppearance(snapshot?.values ?? {})
  } catch {
    // 读取失败保持当前外观，不打扰用户。
  }
}

onMounted(async () => {
  // 先用 localStorage / 系统偏好落一次，避免等设置请求期间页面没有 data-theme。
  initTheme()

  // 保存后的品牌变更由设置页广播过来；这里只做 apply，不反复在 watch 里注册清理项。
  offBrand = ctx.events.on('theme:brand-changed', (brand) => {
    if (brand && typeof brand === 'object') ctx.brand.apply(brand)
  })
  offAppearance = ctx.events.on('theme:appearance-changed', () => {
    void refreshAppearance()
  })

  try {
    const seq = ++appearanceSeq
    const snapshot = await ctx.settings.get()
    if (disposed) return
    const values = snapshot?.values ?? {}
    // 首次读取也纳入 appearanceSeq：若事件触发的 refreshAppearance 已经先返回并应用了
    // 新皮肤，晚到的旧响应不能再用旧 active_skin_id 把皮肤覆盖/移除。
    if (seq === appearanceSeq) applyAppearance(values)
    // 只在这里 apply 一次：ctx.brand.apply 每次都会登记一条 resetBrand 清理，绝不放进 watch 反复调用。
    ctx.brand.apply(brandFromValues(values))
  } catch {
    // 后端未就绪/未授权：保留 initTheme 恢复的档位与壳默认品牌，由登录遮罩/离线横幅说明原因。
  }
})

onBeforeUnmount(() => {
  disposed = true
  appearanceSeq += 1
  offBrand?.()
  offBrand = null
  offAppearance?.()
  offAppearance = null
  // 不主动 resetBrand：ctx.dispose 时由 ctx.brand.apply 登记的清理自动恢复默认品牌。
  // 但系统深浅色监听必须移除，否则插件停用后还占着 matchMedia 监听。
  disposeTheme()
})

function onClick(): void {
  const next = cycleThemeMode() // 三档轮转并写 localStorage['as.apphub.theme']
  // 顶栏点选也尽力回写 settings.json：否则下次挂载时后端旧的 theme_mode 会把刚选的档位覆盖回去。
  // 失败不打断本机切换（离线/未授权时先保证当前页面可用）。
  void ctx.settings.save({ theme_mode: next }).catch(() => undefined)
}
</script>

<template>
  <button
    class="theme-btn topbar-theme"
    type="button"
    :title="theme.hint"
    :aria-label="theme.aria"
    :data-theme-mode="theme.mode"
    @click="onClick"
  >
    <Icon :name="theme.icon" :size="14" />
    <span class="theme-label">{{ theme.label }}</span>
  </button>
</template>

<style scoped>
/* 全局 app.css 的 .theme-btn 是给侧栏写的（flex:1 占满一行），放进顶栏必须定宽。
   scoped 选择器带属性选择器、优先级更高，插件独立渲染时也不用依赖壳的 .topbar 后代选择器。 */
.theme-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
  height: 30px;
  padding: 0 10px;
  border: 1px solid var(--control, #d9e2e8);
  border-radius: 999px;
  background: transparent;
  color: inherit;
  font-size: 12px;
  cursor: pointer;
}

.theme-btn:hover {
  background: var(--hover, rgba(0, 0, 0, 0.04));
}

/* 窄屏只留图标：当前档位靠 title / aria-label 说明，顶栏宽度优先给面包屑。 */
@media (max-width: 1100px) {
  .topbar-theme {
    width: 30px;
    padding: 0;
    justify-content: center;
  }

  .topbar-theme .theme-label {
    display: none;
  }
}
</style>
