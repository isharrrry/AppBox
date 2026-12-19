import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, provide } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PLUGIN_CTX_KEY, configurePluginHost, createPluginContext, emitPluginEvent } from '@apphub/sdk'
import ThemeButton from '../web-src/ThemeButton.vue'
import {
  DARK_QUERY,
  DEFAULT_BRAND,
  LEGACY_THEME_KEY,
  THEME_KEY,
  THEME_LABEL,
  applyOverlay,
  clearOverlay,
  cycleThemeMode,
  disposeTheme,
  initTheme,
  nextThemeMode,
  normalizeThemeMode,
  readThemeMode,
  resolveTheme,
  resolvedTheme,
  setThemeMode,
  themeMode,
  themeView,
} from '../web-src/theme'

/**
 * 皮肤样式插件的主题三态行为契约（从旧壳 `web/tests/theme.spec.ts` 迁入）。
 *
 * 这里测的是「选择 → data-theme → localStorage」这条链与 auto 档跟随系统的时机；
 * 首帧内联脚本的键名核对由壳 `web/tests/theme-bootstrap.spec.ts` 承担，不在这里读 web/index.html。
 */

interface SystemStub {
  matches: boolean
  listeners: Array<() => void>
}

/** 造一个可切、可派发 change 的 matchMedia 桩：`matches` 是 getter，改它就是「系统换了主题」。 */
function stubSystem(dark: boolean): SystemStub {
  const stub: SystemStub = { matches: dark, listeners: [] }
  vi.stubGlobal('matchMedia', (query: string) => ({
    media: query,
    get matches() {
      return stub.matches
    },
    addEventListener: (_type: string, handler: () => void) => {
      stub.listeners.push(handler)
    },
    removeEventListener: (_type: string, handler: () => void) => {
      const at = stub.listeners.indexOf(handler)
      if (at >= 0) stub.listeners.splice(at, 1)
    },
  }))
  return stub
}

function systemChanged(stub: SystemStub): void {
  for (const handler of stub.listeners.slice()) handler()
}

beforeEach(() => {
  window.localStorage.clear()
  document.documentElement.removeAttribute('data-theme')
})

afterEach(() => {
  // 每个用例收尾都解绑监听并清覆盖层，避免监听器/样式节点漏到下一个用例。
  disposeTheme()
  configurePluginHost({})
})

describe('theme：选择与生效值', () => {
  it('没存过选择就是 auto；auto 不写回 localStorage', () => {
    stubSystem(false)
    expect(readThemeMode()).toBe('auto')
    expect(initTheme()).toBe('auto')
    expect(document.documentElement.dataset.theme).toBe('light')
    // 只是「没选过」，不该因此被记成「选过浅色」——否则以后系统换深色就不跟随了。
    expect(window.localStorage.getItem(THEME_KEY)).toBeNull()
  })

  it('兼容旧键 as.deployhub.theme：新键没存时读旧键', () => {
    stubSystem(false)
    window.localStorage.setItem(LEGACY_THEME_KEY, 'dark')
    expect(readThemeMode()).toBe('dark')
    expect(initTheme()).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')

    // 新键优先于旧键
    window.localStorage.setItem(THEME_KEY, 'light')
    expect(readThemeMode()).toBe('light')
  })

  it('存过的深色在启动时直接生效', () => {
    stubSystem(false)
    window.localStorage.setItem(THEME_KEY, 'dark')
    expect(initTheme()).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(themeMode.value).toBe('dark')
    expect(resolvedTheme.value).toBe('dark')
  })

  it('存了乱值按 auto 处理，不把界面锁在某一档', () => {
    stubSystem(true)
    window.localStorage.setItem(THEME_KEY, 'blue')
    expect(readThemeMode()).toBe('auto')
    expect(initTheme()).toBe('auto')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })

  it('显式选档同时写 data-theme 与 localStorage', () => {
    stubSystem(false)
    initTheme()

    setThemeMode('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('dark')

    setThemeMode('light')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('light')
  })

  it('auto 档跟随系统当前值', () => {
    const stub = stubSystem(false)
    initTheme()
    expect(document.documentElement.dataset.theme).toBe('light')

    // 系统换深色后重新初始化（等价于刷新页面）：auto 应该跟过去。
    stub.matches = true
    expect(initTheme()).toBe('auto')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})

describe('theme：auto 跟随系统的变化事件', () => {
  it('auto 档收到系统变化立即跟随', () => {
    const stub = stubSystem(false)
    initTheme()
    expect(document.documentElement.dataset.theme).toBe('light')

    stub.matches = true
    systemChanged(stub)
    expect(resolvedTheme.value).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')

    stub.matches = false
    systemChanged(stub)
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('显式选浅色后系统换深色不覆盖用户的选择', () => {
    const stub = stubSystem(false)
    initTheme()
    setThemeMode('light')

    stub.matches = true
    systemChanged(stub)
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(themeMode.value).toBe('light')
  })

  it('disposeTheme 移除系统监听并把 data-theme 恢复为浅色基线', () => {
    const stub = stubSystem(false)
    initTheme()
    setThemeMode('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(stub.listeners.length).toBeGreaterThan(0)

    disposeTheme()
    expect(stub.listeners).toHaveLength(0)
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(themeMode.value).toBe('auto')
    // 不删 localStorage：用户选择留给下次启用/首帧脚本
    expect(window.localStorage.getItem(THEME_KEY)).toBe('dark')
  })
})

describe('theme：三档轮转', () => {
  it('auto → light → dark → auto，每档都落盘', () => {
    stubSystem(false)
    initTheme()
    expect(themeMode.value).toBe('auto')

    expect(cycleThemeMode()).toBe('light')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('light')
    expect(cycleThemeMode()).toBe('dark')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('dark')
    expect(cycleThemeMode()).toBe('auto')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('auto')
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('轮转顺序与归一化是纯函数，与 DOM 无关', () => {
    expect(nextThemeMode('auto')).toBe('light')
    expect(nextThemeMode('light')).toBe('dark')
    expect(nextThemeMode('dark')).toBe('auto')
    expect(normalizeThemeMode('dark')).toBe('dark')
    expect(normalizeThemeMode(null)).toBe('auto')
    expect(normalizeThemeMode('DARK')).toBe('auto')
    expect(resolveTheme('auto', true)).toBe('dark')
    expect(resolveTheme('auto', false)).toBe('light')
    expect(resolveTheme('light', true)).toBe('light')
  })

  it('控件文案要说清「现在哪一档、点一下到哪一档」', () => {
    expect(THEME_LABEL).toEqual({ auto: '跟随系统', light: '浅色', dark: '深色' })
    expect(DARK_QUERY).toBe('(prefers-color-scheme: dark)')
    expect(THEME_KEY).toBe('as.apphub.theme')

    const autoDark = themeView('auto', 'dark')
    expect(autoDark.label).toBe('跟随系统')
    expect(autoDark.icon).toBe('disc')
    expect(autoDark.hint).toContain('当前系统为深色')
    expect(autoDark.hint).toContain('浅色')
    expect(autoDark.aria).toContain('跟随系统')

    const light = themeView('light', 'light')
    expect(light.label).toBe('浅色')
    expect(light.icon).toBe('sun')
    expect(light.hint).toContain('深色')

    const dark = themeView('dark', 'dark')
    expect(dark.label).toBe('深色')
    expect(dark.icon).toBe('moon')
    expect(dark.hint).toContain('跟随系统')
  })
})

describe('theme：皮肤与自定义变量覆盖层', () => {
  it('applyOverlay 合并皮肤变量与自定义变量，自定义在后覆盖；disposeTheme 清掉覆盖节点', () => {
    stubSystem(false)
    initTheme()
    applyOverlay(
      { id: 'night', name: '夜色', cssVariables: { '--color-bg': '#101418', '--radius': '6px' } },
      { '--color-bg': '#202830', '--bad': 'url(http://evil)' },
    )
    const style = document.getElementById('apphub-active-skin') as HTMLStyleElement | null
    expect(style !== null).toBe(true)
    const cssText = style?.textContent ?? ''
    expect(cssText).toContain('--color-bg: #202830;')
    expect(cssText).toContain('--radius: 6px;')
    // 危险值在前端兜底过滤阶段就被丢掉，不会拼进 <style>
    expect(cssText.includes('url(')).toBe(false)

    disposeTheme()
    expect(document.getElementById('apphub-active-skin')).toBeNull()
    clearOverlay()
  })

  it('applyOverlay 把自定义变量 style 放在皮肤样式表 link 之后（含先写变量后切皮肤）', () => {
    stubSystem(false)
    initTheme()
    // 先只有自定义变量：创建 <style>
    applyOverlay(null, { '--color-bg': '#222222' })
    const style = document.getElementById('apphub-active-skin') as HTMLStyleElement | null
    expect(style !== null).toBe(true)

    // 再应用带 cssUrl 的皮肤：<link> 追加到末尾后，函数必须把 <style> 移到 <link> 后面，
    // 否则同优先级的皮肤 :root 会反向覆盖用户自定义变量。
    applyOverlay(
      { id: 'skin', name: '皮肤', cssVariables: { '--color-bg': '#111111' }, cssUrl: './skin.css' },
      { '--color-bg': '#222222' },
    )
    const link = document.getElementById('apphub-skin-link') as HTMLLinkElement | null
    expect(link !== null).toBe(true)
    // DOCUMENT_POSITION_PRECEDING(2)：link 在 style 之前，即 style 在 link 之后
    expect((style!.compareDocumentPosition(link!) & Node.DOCUMENT_POSITION_PRECEDING) !== 0).toBe(true)

    disposeTheme()
  })
})

describe('ThemeButton：顶栏主题按钮', () => {
  const SETTINGS_ENVELOPE = {
    code: 0,
    message: 'ok',
    data: {
      pluginId: 'apphub-theme',
      revision: 0,
      fingerprint: 'fp-0',
      values: {
        app_title: '部署中枢',
        app_subtitle: 'apphub · 部署与运行保障',
        logo: '',
        theme_mode: 'auto',
        active_skin_id: '',
        custom_tokens: {},
      },
    },
  }

  function stubSettingsFetch() {
    const calls: Array<{ url: string; method: string }> = []
    const fetchMock = vi.fn(async (input: unknown, init?: { method?: string }) => {
      calls.push({ url: String(input), method: String(init?.method ?? 'GET').toUpperCase() })
      return {
        ok: true,
        status: 200,
        json: async () => SETTINGS_ENVELOPE,
      } as unknown as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    return calls
  }

  it('挂载读取插件设置并应用品牌；点一下切档写 localStorage，title/aria 带提示', async () => {
    stubSystem(false)
    const calls = stubSettingsFetch()
    const applyBrand = vi.fn()
    configurePluginHost({ applyBrand, resetBrand: vi.fn() })

    const ctx = createPluginContext('apphub-theme')
    const Host = defineComponent({
      setup() {
        provide(PLUGIN_CTX_KEY, ctx)
        return () => h(ThemeButton)
      },
    })
    const wrapper = mount(Host)
    await flushPromises()

    expect(calls[0]?.url).toContain('/api/plugins/apphub-theme/settings')
    expect(applyBrand).toHaveBeenCalledWith('apphub-theme', {
      title: DEFAULT_BRAND.title,
      subtitle: DEFAULT_BRAND.subtitle,
      logo: '',
    })

    const button = wrapper.find('.topbar-theme')
    expect(button.exists()).toBe(true)
    expect(button.text()).toContain('跟随系统')
    expect(button.attributes('title')).toContain('跟随系统')
    expect(button.attributes('title')).toContain('点击切到')
    expect(button.attributes('aria-label')).toContain('跟随系统')

    await button.trigger('click')
    await flushPromises()

    expect(document.documentElement.dataset.theme).toBe('light')
    expect(window.localStorage.getItem(THEME_KEY)).toBe('light')
    const after = wrapper.find('.topbar-theme')
    expect(after.text()).toContain('浅色')
    expect(after.attributes('title')).toContain('浅色')
    expect(after.attributes('aria-label')).toContain('浅色')
    // 顶栏点选也会尽力回写插件设置，避免下次挂载被旧值覆盖
    expect(
      calls.some(
        (call) => call.method === 'PUT' && call.url.includes('/api/plugins/apphub-theme/settings'),
      ),
    ).toBe(true)

    wrapper.unmount()
    ctx.dispose()
  })

  it('设置页保存后广播 theme:brand-changed：常驻顶栏按钮即时重应用品牌（替代旧 console 品牌广播）', async () => {
    stubSystem(false)
    stubSettingsFetch()
    const applyBrand = vi.fn()
    configurePluginHost({ applyBrand, resetBrand: vi.fn() })
    const ctx = createPluginContext('apphub-theme')
    const Host = defineComponent({
      setup() {
        provide(PLUGIN_CTX_KEY, ctx)
        return () => h(ThemeButton)
      },
    })
    const wrapper = mount(Host)
    await flushPromises()
    applyBrand.mockClear()

    emitPluginEvent('theme:brand-changed', {
      title: '运维中枢',
      subtitle: 'apphub · 一线',
      logo: 'data:image/png;base64,AAA',
    })
    await flushPromises()
    expect(applyBrand).toHaveBeenCalledWith('apphub-theme', {
      title: '运维中枢',
      subtitle: 'apphub · 一线',
      logo: 'data:image/png;base64,AAA',
    })

    wrapper.unmount()
    ctx.dispose()
  })

  it('其它插件广播 theme:appearance-changed 后重新读取设置并应用皮肤', async () => {
    stubSystem(false)
    let activeSkin = ''
    const fetchMock = vi.fn(async (input: unknown, init?: { method?: string }) => {
      const url = String(input)
      const method = String(init?.method ?? 'GET').toUpperCase()
      const body =
        method === 'GET' && url.includes('/api/plugins/apphub-theme/settings')
          ? {
              code: 0,
              message: 'ok',
              data: {
                pluginId: 'apphub-theme',
                revision: 0,
                fingerprint: 'fp-0',
                values: { ...SETTINGS_ENVELOPE.data.values, active_skin_id: activeSkin },
              },
            }
          : SETTINGS_ENVELOPE
      return { ok: true, status: 200, json: async () => body } as unknown as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    const ctx = createPluginContext('apphub-theme')
    const Host = defineComponent({
      setup() {
        provide(PLUGIN_CTX_KEY, ctx)
        return () => h(ThemeButton)
      },
    })
    const wrapper = mount(Host)
    await flushPromises()
    expect(document.getElementById('apphub-active-skin')).toBeNull()

    // 模拟皮肤插件注册皮肤、写入 active_skin_id 后广播刷新事件。
    activeSkin = 'demo-skin'
    ctx.theme.registerSkin({
      id: 'demo-skin',
      name: '示例皮肤',
      cssVariables: { '--r-card': '10px' },
      cssUrl: './demo-skin.css',
    })
    emitPluginEvent('theme:appearance-changed')
    await flushPromises()

    expect(document.getElementById('apphub-active-skin')?.textContent ?? '').toContain('--r-card: 10px;')
    expect(document.getElementById('apphub-skin-link')?.getAttribute('href')).toBe('./demo-skin.css')

    wrapper.unmount()
    ctx.dispose()
    disposeTheme()
  })
})
