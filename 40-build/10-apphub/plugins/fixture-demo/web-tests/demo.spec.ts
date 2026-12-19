import { mount } from '@vue/test-utils'
import { defineComponent, h, provide } from 'vue'
import { describe, expect, it } from 'vitest'
import { PLUGIN_CTX_KEY, createPluginContext } from '@apphub/sdk'
import DemoPage from '../web-src/DemoPage.vue'

// 模拟 PluginView：通过 provide 注入插件上下文，再挂载插件页面组件。
const Host = defineComponent({
  setup() {
    provide(PLUGIN_CTX_KEY, createPluginContext('fixture-demo'))
    return () => h(DemoPage)
  },
})

describe('fixture-demo', () => {
  it('DemoPage 通过 PageHead 渲染插件标题', () => {
    const wrapper = mount(Host)
    expect(wrapper.find('.page-title').text()).toBe('演示插件')
    expect(wrapper.text()).toContain('fixture-demo')
  })
})
