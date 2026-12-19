import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import PluginSlot from '@/ui/PluginSlot.vue'
import { apiStatus } from '@/api/http'
import { router } from '@/router'
import {
  __resetShellStoreForTests,
  refreshPlugins,
  shellState,
  slotEntries,
} from '@/store/shell'
import type { PluginContributions, PluginInfo, PluginsPayload } from '@/plugin-sdk/types'

/**
 * 路由主用（route_overrides / replaces）与槽位条目映射测试。
 *
 * 后端口径：`GET /api/plugins` 直接给出每条路由的 `effective` 与 `mountPath`，
 * 前端只消费结果——主用切换时旧路由必须被移除、新路由挂到目标 path；取消主用后恢复默认。
 *
 * 槽位则要盯住两个同名不同义的字段：
 * - `mode`（append/prepend/replace/block/hide）是槽位注入方式，绝不能传给 PluginView；
 * - `entryMode`（component/mount）才是 PluginView 的 `mode`。
 */

const envelope = (data: unknown) => ({
  status: 200,
  json: async () => ({ code: 0, message: 'ok', data, trace_id: 't' }),
})

function makePlugin(
  id: string,
  contributes: Partial<PluginContributions> = {},
  extra: Partial<PluginInfo> = {},
): PluginInfo {
  return {
    id,
    name: id,
    version: '1.0.0',
    apiVersion: '1',
    status: 'active',
    enabled: true,
    activation: 'startup',
    origin: 'seed',
    pinned: false,
    consent_digest: null,
    consent: null,
    error: null,
    diagnostics: [],
    permissions: [],
    permission_labels: {},
    webBaseUrl: `/plugin-assets/${id}@1.0.0/`,
    entryUrl: `/plugin-assets/${id}@1.0.0/index.mjs`,
    webCssUrl: '',
    contributes: {
      nav: [],
      routes: [],
      settingsTabs: [],
      slots: [],
      capabilities: [],
      ...contributes,
    },
    ...extra,
  }
}

function makePayload(plugins: PluginInfo[], extra: Partial<PluginsPayload> = {}): PluginsPayload {
  return {
    revision: 1,
    root_claimed: false,
    profile: 'bare',
    safe_mode: false,
    route_overrides: {},
    preferred_providers: {},
    diagnostics: [],
    plugins,
    ...extra,
  }
}

let payload: PluginsPayload

function installFetchMock(): void {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      const path = String(url)
      if (path.startsWith('/api/plugins/available')) return envelope([])
      if (path.startsWith('/api/plugins')) return envelope(payload)
      if (path.startsWith('/api/health')) {
        return envelope({
          status: 'ok',
          uptime_s: 1,
          watchdog: { running: false, interval_s: 0 },
          server_time: '2026-12-23T00:00:00',
          plugins_revision: payload.revision,
        })
      }
      if (path.startsWith('/api/auth/status')) return envelope({ required: false })
      if (path.startsWith('/api/console/settings')) return envelope({})
      return envelope({})
    }),
  )
}

function eventPlugin(effective: boolean): PluginInfo {
  return makePlugin('apphub-events', {
    routes: [
      {
        pluginId: 'apphub-events',
        path: '/events',
        title: '事件',
        keywords: ['日志'],
        mode: 'component',
        componentExport: 'default',
        effective,
        entryUrl: '/plugin-assets/apphub-events@1.0.0/index.mjs',
      },
      {
        pluginId: 'apphub-events',
        path: '/home',
        title: '首页',
        mode: 'component',
        componentExport: 'default',
        effective: true,
        entryUrl: '/plugin-assets/apphub-events@1.0.0/index.mjs',
      },
    ],
  })
}

function replacementPlugin(effective: boolean): PluginInfo {
  return makePlugin('replacement', {
    routes: [
      {
        pluginId: 'replacement',
        path: '/events',
        // 后端在生效时会把 mountPath 设为 replaces 指向的 '/events'；未生效时为空。
        mountPath: effective ? '/events' : '',
        replaces: '/events',
        title: '替换事件',
        keywords: ['替换'],
        mode: 'component',
        componentExport: 'ReplacementEvents',
        effective,
        entryUrl: '/plugin-assets/replacement@1.0.0/index.mjs',
      },
    ],
  })
}

beforeEach(() => {
  __resetShellStoreForTests()
  apiStatus.backendDown = false
  apiStatus.unauthorized = false
  payload = makePayload([])
  installFetchMock()
})

afterEach(() => {
  __resetShellStoreForTests()
  vi.unstubAllGlobals()
})

describe('route_overrides：替换路由生效与还原', () => {
  it('route_overrides 切换使替换实现接管 /events，取消后恢复默认提供者且无残留路由', async () => {
    // 初始：没有主用覆盖，默认 apphub-events 生效，replacement 的 effective=false 不挂载
    payload = makePayload([eventPlugin(true), replacementPlugin(false)], { revision: 1 })
    await refreshPlugins()

    expect(router.hasRoute('plugin:apphub-events:/events')).toBe(true)
    expect(router.hasRoute('plugin:replacement:/events')).toBe(false)
    await router.push('/events')
    expect(router.currentRoute.value.name).toBe('plugin:apphub-events:/events')
    expect(router.currentRoute.value.meta.title).toBe('事件')

    // 用户把 apphub-events 的 /events 设为主用给 replacement：
    // 后端重算 effective/mountPath 后，前端重算路由必须移除旧实现、挂上新实现
    payload = makePayload([eventPlugin(false), replacementPlugin(true)], {
      revision: 2,
      route_overrides: { '/events': 'replacement' },
    })
    await refreshPlugins()

    expect(router.hasRoute('plugin:apphub-events:/events')).toBe(false)
    expect(router.hasRoute('plugin:replacement:/events')).toBe(true)
    await router.push('/home')
    await router.push('/events')
    expect(router.currentRoute.value.name).toBe('plugin:replacement:/events')
    expect(router.currentRoute.value.meta.title).toBe('替换事件')
    expect(router.currentRoute.value.meta.pluginId).toBe('replacement')

    // 取消主用：还原默认事件页，替换插件的路由一条不剩
    payload = makePayload([eventPlugin(true), replacementPlugin(false)], {
      revision: 3,
      route_overrides: {},
    })
    await refreshPlugins()

    expect(router.hasRoute('plugin:replacement:/events')).toBe(false)
    expect(router.hasRoute('plugin:apphub-events:/events')).toBe(true)
    const leftover = router
      .getRoutes()
      .filter((record) => String(record.name ?? '').startsWith('plugin:replacement:'))
    expect(leftover).toHaveLength(0)

    await router.push('/home')
    await router.push('/events')
    expect(router.currentRoute.value.name).toBe('plugin:apphub-events:/events')
    expect(router.currentRoute.value.meta.title).toBe('事件')
  })
})

describe('slotEntries 与 PluginSlot：entryMode 不与注入 mode 混淆', () => {
  function slottyPlugin(version = '2.1.0'): PluginInfo {
    return makePlugin(
      'slotty',
      {
        slots: [
          {
            pluginId: 'slotty',
            slot: 'shell.topbar.actions',
            mode: 'replace', // 槽位注入方式
            priority: 20,
            entryMode: 'mount', // 组件形态 → 应映射为 PluginView 的 mode
            componentExport: 'TopAction',
            entryUrl: `/plugin-assets/slotty@${version}/actions.mjs`,
          },
          {
            pluginId: 'slotty',
            slot: 'shell.topbar.status',
            mode: 'append',
            priority: 10,
            entryMode: 'component',
            componentExport: 'StatusPill',
            entryUrl: `/plugin-assets/slotty@${version}/status.mjs`,
          },
          {
            pluginId: 'slotty',
            slot: 'shell.topbar.status',
            mode: 'hide', // 隐藏项不渲染
            priority: 1,
          },
          {
            pluginId: 'slotty',
            slot: 'shell.demo.defaults',
            mode: 'append',
            priority: 50,
          },
        ],
      },
      { version, webCssUrl: `/plugin-assets/slotty@${version}/style.css` },
    )
  }

  it('slotEntries 返回 entryMode/componentExport/entryUrl/webCssUrl/pluginEpoch，且不暴露注入 mode', async () => {
    payload = makePayload([slottyPlugin('2.1.0')])
    await refreshPlugins()

    const actions = slotEntries('shell.topbar.actions')
    expect(actions).toHaveLength(1)
    expect(actions[0]).toMatchObject({
      pluginId: 'slotty',
      version: '2.1.0',
      slot: 'shell.topbar.actions',
      entryMode: 'mount',
      componentExport: 'TopAction',
      entryUrl: '/plugin-assets/slotty@2.1.0/actions.mjs',
      webCssUrl: '/plugin-assets/slotty@2.1.0/style.css',
    })
    expect(actions[0].pluginEpoch).toBeGreaterThan(0)
    // 契约里 slotEntries 返回对象没有 `mode` 字段：注入方式不会被误传给 PluginView
    expect((actions[0] as unknown as Record<string, unknown>).mode).toBeUndefined()

    const status = slotEntries('shell.topbar.status')
    expect(status).toHaveLength(1)
    expect(status[0].entryMode).toBe('component')
    expect(status[0].componentExport).toBe('StatusPill')

    // 未给 entryMode/componentExport 时按契约补默认值
    const defaults = slotEntries('shell.demo.defaults')
    expect(defaults).toHaveLength(1)
    expect(defaults[0].entryMode).toBe('component')
    expect(defaults[0].componentExport).toBe('default')
  })

  it('插件版本变化时 slotEntries 的 pluginEpoch 递增', async () => {
    payload = makePayload([slottyPlugin('2.1.0')], { revision: 1 })
    await refreshPlugins()
    const before = slotEntries('shell.topbar.actions')[0]

    payload = makePayload([slottyPlugin('2.2.0')], { revision: 2 })
    await refreshPlugins()
    const after = slotEntries('shell.topbar.actions')[0]

    expect(after.version).toBe('2.2.0')
    expect(after.pluginEpoch).toBe(before.pluginEpoch + 1)
    expect(before.pluginEpoch).toBeGreaterThan(0)
  })

  it('PluginSlot 把 entryMode 传给 PluginView 的 mode（不是槽位注入 mode），无条目时渲染 empty 插槽', async () => {
    payload = makePayload([slottyPlugin('2.1.0')])
    await refreshPlugins()

    const PluginViewStub = defineComponent({
      name: 'PluginView',
      props: {
        pluginId: { type: String, default: '' },
        entryUrl: { type: String, default: '' },
        mode: { type: String, default: '' },
        componentExport: { type: String, default: '' },
        pluginVersion: { type: String, default: '' },
        pluginEpoch: { type: Number, default: 0 },
        webCssUrl: { type: String, default: '' },
      },
      setup(props) {
        return () =>
          h('div', {
            class: 'pv-probe',
            'data-plugin': props.pluginId,
            'data-mode': props.mode,
            'data-export': props.componentExport,
            'data-entry-url': props.entryUrl,
            'data-css-url': props.webCssUrl,
          })
      },
    })

    const wrapper = mount(PluginSlot, {
      props: { slot: 'shell.topbar.actions' },
      global: { stubs: { PluginView: PluginViewStub } },
    })

    const probe = wrapper.find('.pv-probe')
    expect(probe.exists()).toBe(true)
    expect(probe.attributes('data-plugin')).toBe('slotty')
    // 注入方式是 replace，但 PluginView 收到的必须是 entryMode=mount
    expect(probe.attributes('data-mode')).toBe('mount')
    expect(probe.attributes('data-export')).toBe('TopAction')
    expect(probe.attributes('data-entry-url')).toBe('/plugin-assets/slotty@2.1.0/actions.mjs')
    expect(probe.attributes('data-css-url')).toBe('/plugin-assets/slotty@2.1.0/style.css')
    wrapper.unmount()

    const emptyWrapper = mount(PluginSlot, {
      props: { slot: 'shell.nonexistent.slot' },
      slots: { empty: '<span class="empty-probe">无槽位条目</span>' },
      global: { stubs: { PluginView: PluginViewStub } },
    })
    expect(emptyWrapper.find('.pv-probe').exists()).toBe(false)
    expect(emptyWrapper.find('.empty-probe').text()).toBe('无槽位条目')
    emptyWrapper.unmount()
  })
})
