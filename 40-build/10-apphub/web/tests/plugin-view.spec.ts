import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import PluginView from '@/ui/PluginView.vue'
import { emitPluginEvent, usePluginCtx } from '@/plugin-sdk/ctx'

/**
 * PluginView 的加载契约：
 * - component 模式：动态加载模块 → 取导出组件 → provide(PLUGIN_CTX_KEY, ctx) 后渲染；
 * - mount 模式：调 mount(el, ctx) 并保存 dispose；
 * - 加载失败画 .plugin-view-error 占位（含 pluginId 与重试）；
 * - 卸载时调 ctx.dispose + mount dispose 并清空容器、移除插件 CSS。
 *
 * 测试一律通过 `__APPHUB_PLUGIN_LOADER__` 注入模块，绝不在 jsdom 里真实 import('/plugin-assets/...')。
 */

const ENTRY = '/plugin-assets/demo@1.0.0/index.mjs'

function setLoader(loader: (url: string) => unknown): void {
  vi.stubGlobal('__APPHUB_PLUGIN_LOADER__', loader)
}

function probeComponent(text: string) {
  return defineComponent({
    name: 'ProbeComponent',
    setup() {
      return () => h('div', { class: 'probe' }, text)
    },
  })
}

beforeEach(() => {
  document.head.querySelectorAll('link[data-plugin-css]').forEach((node) => node.remove())
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.head.querySelectorAll('link[data-plugin-css]').forEach((node) => node.remove())
})

describe('PluginView：component 模式', () => {
  it('加载模块、渲染导出组件，并通过 provide 注入本实例 ctx', async () => {
    const loader = vi.fn(async () => ({
      default: defineComponent({
        name: 'CtxProbe',
        setup() {
          const ctx = usePluginCtx()
          // pluginId 与默认主题档位都经 ctx 取得，证明 provide 的是真实插件上下文。
          return () => h('div', { class: 'probe' }, `${ctx.pluginId}:${ctx.theme.getMode()}`)
        },
      }),
    }))
    setLoader(loader)

    const wrapper = mount(PluginView, {
      props: { pluginId: 'demo-plugin', entryUrl: ENTRY, mode: 'component' },
    })
    await flushPromises()

    expect(loader).toHaveBeenCalledTimes(1)
    expect(loader).toHaveBeenCalledWith(ENTRY)
    expect(wrapper.find('.probe').text()).toBe('demo-plugin:auto')
    wrapper.unmount()
  })

  it('指定 componentExport 时取命名导出而不是 default', async () => {
    setLoader(async () => ({
      default: probeComponent('from-default'),
      MainPanel: probeComponent('from-named'),
    }))
    const wrapper = mount(PluginView, {
      props: {
        pluginId: 'named-plugin',
        entryUrl: ENTRY,
        mode: 'component',
        componentExport: 'MainPanel',
      },
    })
    await flushPromises()
    expect(wrapper.find('.probe').text()).toBe('from-named')
    wrapper.unmount()
  })

  it('缺少组件导出时渲染错误占位', async () => {
    setLoader(async () => ({}))
    const wrapper = mount(PluginView, {
      props: { pluginId: 'empty-module', entryUrl: ENTRY },
    })
    await flushPromises()
    expect(wrapper.find('.plugin-view-error').exists()).toBe(true)
    expect(wrapper.find('.plugin-view-error').text()).toContain('empty-module')
    wrapper.unmount()
  })

  it('卸载时调用 ctx.dispose，插件注册的事件监听随之退订', async () => {
    const seen: string[] = []
    setLoader(async () => ({
      default: defineComponent({
        name: 'ListenerProbe',
        setup() {
          const ctx = usePluginCtx()
          ctx.events.on('ping', (payload: string) => seen.push(payload))
          return () => h('div', { class: 'probe' }, 'listening')
        },
      }),
    }))

    const wrapper = mount(PluginView, {
      props: { pluginId: 'ctx-plugin', entryUrl: ENTRY },
    })
    await flushPromises()
    emitPluginEvent('ping', 'before-unmount')
    expect(seen).toEqual(['before-unmount'])

    wrapper.unmount()
    emitPluginEvent('ping', 'after-unmount')
    // dispose 已清掉总线监听：卸载后的广播不再进入插件
    expect(seen).toEqual(['before-unmount'])
  })

  it('webCssUrl 追加带 data-plugin-css 的 link，卸载时移除', async () => {
    setLoader(async () => ({ default: probeComponent('styled') }))
    const wrapper = mount(PluginView, {
      props: {
        pluginId: 'css-plugin',
        entryUrl: ENTRY,
        webCssUrl: '/plugin-assets/demo@1.0.0/style.css',
      },
    })
    await flushPromises()
    const links = document.head.querySelectorAll('link[data-plugin-css]')
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toBe('/plugin-assets/demo@1.0.0/style.css')

    wrapper.unmount()
    expect(document.head.querySelectorAll('link[data-plugin-css]')).toHaveLength(0)
  })
})

describe('PluginView：mount 模式', () => {
  it('调用 mount(el, ctx) 渲染内容，卸载时调 dispose 并清空容器', async () => {
    // 用对象持有引用：回调里的赋值不会改变 TS 对局部变量的控制流收窄
    const captured: { el: HTMLElement | null } = { el: null }
    const dispose = vi.fn()
    const mountFn = vi.fn((el: HTMLElement, ctx: { pluginId: string }) => {
      captured.el = el
      el.innerHTML = `<span class="mounted-node">${ctx.pluginId}</span>`
      return dispose
    })
    setLoader(async () => ({ mount: mountFn }))

    const wrapper = mount(PluginView, {
      props: { pluginId: 'mount-plugin', entryUrl: ENTRY, mode: 'mount' },
    })
    await flushPromises()

    expect(mountFn).toHaveBeenCalledTimes(1)
    expect(captured.el).not.toBeNull()
    // 第二个参数是插件上下文，pluginId 与当前实例一致
    expect((mountFn.mock.calls[0][1] as { pluginId: string }).pluginId).toBe('mount-plugin')
    expect(wrapper.find('.mounted-node').text()).toBe('mount-plugin')

    wrapper.unmount()
    expect(dispose).toHaveBeenCalledTimes(1)
    expect(captured.el?.innerHTML).toBe('')
  })

  it('mount 导出缺失时进入错误占位', async () => {
    setLoader(async () => ({ mount: 'not-a-function' }))
    const wrapper = mount(PluginView, {
      props: { pluginId: 'bad-mount', entryUrl: ENTRY, mode: 'mount' },
    })
    await flushPromises()
    expect(wrapper.find('.plugin-view-error').exists()).toBe(true)
    expect(wrapper.find('.plugin-view-error').text()).toContain('bad-mount')
    wrapper.unmount()
  })
})

describe('PluginView：失败占位与兜底', () => {
  it('加载失败渲染 .plugin-view-error（含 pluginId/错误文案/重试），点重试后可恢复', async () => {
    const loader = vi
      .fn()
      .mockRejectedValueOnce(new Error('模块下载失败'))
      .mockResolvedValueOnce({ default: probeComponent('recovered') })
    setLoader(loader)

    const wrapper = mount(PluginView, {
      props: { pluginId: 'broken-plugin', entryUrl: ENTRY },
    })
    await flushPromises()

    const box = wrapper.find('.plugin-view-error')
    expect(box.exists()).toBe(true)
    expect(box.text()).toContain('broken-plugin')
    expect(box.text()).toContain('模块下载失败')

    const retry = box.find('button')
    expect(retry.text()).toContain('重试')
    await retry.trigger('click')
    await flushPromises()

    expect(wrapper.find('.plugin-view-error').exists()).toBe(false)
    expect(wrapper.find('.probe').text()).toBe('recovered')
    expect(loader).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('无 entryUrl（on-demand 未激活/纯后端插件）只安静占位，不调用 loader 也不报错', async () => {
    const loader = vi.fn()
    setLoader(loader)
    const wrapper = mount(PluginView, {
      props: { pluginId: 'dormant-plugin', entryUrl: '' },
    })
    await flushPromises()

    expect(loader).not.toHaveBeenCalled()
    expect(wrapper.find('.plugin-view-error').exists()).toBe(false)
    expect(wrapper.find('.plugin-view-inactive').exists()).toBe(true)
    wrapper.unmount()
  })

  it('pluginEpoch 变化时重新加载并销毁旧实例', async () => {
    const dispose = vi.fn()
    const loader = vi.fn(async (url: string) => ({
      mount: (el: HTMLElement) => {
        el.innerHTML = `<span class="epoch-node">${url}</span>`
        return dispose
      },
    }))
    setLoader(loader)

    const wrapper = mount(PluginView, {
      props: { pluginId: 'epoch-plugin', entryUrl: '/v1.mjs', mode: 'mount', pluginEpoch: 1 },
    })
    await flushPromises()
    expect(loader).toHaveBeenCalledTimes(1)

    await wrapper.setProps({ entryUrl: '/v2.mjs', pluginEpoch: 2 })
    await flushPromises()
    expect(loader).toHaveBeenCalledTimes(2)
    expect(loader).toHaveBeenLastCalledWith('/v2.mjs')
    expect(dispose).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.epoch-node').text()).toBe('/v2.mjs')
    wrapper.unmount()
  })
})
