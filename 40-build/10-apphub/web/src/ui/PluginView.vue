<script lang="ts">
/**
 * 插件样式表的全局引用计数。
 *
 * 同一个插件可能同时出现在多个槽位/路由里，各自都带同一个 `webCssUrl`：
 * 直接 append 会插入多份 `<link>`；卸载其中一个就把 link 删掉，又会让另一个区域掉样式。
 * 用引用计数按 href 合并成一份 link，最后一个使用者卸载时再移除。
 */
const cssRefs = new Map<string, { el: HTMLLinkElement; count: number }>()

function acquirePluginCss(href: string, pluginId: string): string | null {
  const url = String(href ?? '').trim()
  if (!url || typeof document === 'undefined') return null
  const existing = cssRefs.get(url)
  if (existing) {
    existing.count += 1
    return url
  }
  const link = document.createElement('link')
  link.rel = 'stylesheet'
  link.setAttribute('data-plugin-css', pluginId || '')
  link.href = url
  document.head.appendChild(link)
  cssRefs.set(url, { el: link, count: 1 })
  return url
}

function releasePluginCss(href: string | null): void {
  if (!href) return
  const entry = cssRefs.get(href)
  if (!entry) return
  entry.count -= 1
  if (entry.count > 0) return
  entry.el.remove()
  cssRefs.delete(href)
}
</script>

<script setup lang="ts">
import {
  defineComponent,
  h,
  nextTick,
  onBeforeUnmount,
  onErrorCaptured,
  onMounted,
  provide,
  ref,
  shallowRef,
  watch,
  type Component,
} from 'vue'
import { createPluginContext, PLUGIN_CTX_KEY, type PluginCtx } from '@/plugin-sdk/ctx'

/**
 * 插件前端宿主组件（路由屏、设置 Tab、槽位项共用）。
 *
 * 两种加载形态（与 manifest `mode` + `componentExport` 对齐）：
 * - `component`：取 `mod[componentExport] || mod.default`，用一层包装组件
 *   `provide(PLUGIN_CTX_KEY, ctx)` 后渲染，插件组件内可用 `usePluginCtx()`；
 * - `mount`：调 `mod[componentExport](el, ctx)`（默认导出名 `mount`），
 *   保存返回值里的 dispose，卸载时先调它再回收 ctx 与容器。
 *
 * 任何失败（动态 import 失败、导出缺失、插件组件渲染抛错）都只落在本区域内：
 * 画 `.plugin-view-error` 占位（含 pluginId、错误文案与「重试」），不连累其他屏/槽位。
 * `:key` 由父层控制，保证插件版本/状态变化时旧实例整块销毁重建。
 */

const props = withDefaults(
  defineProps<{
    pluginId: string
    entryUrl: string
    mode?: 'component' | 'mount'
    componentExport?: string
    pluginVersion?: string
    pluginEpoch?: number
    webCssUrl?: string
  }>(),
  {
    mode: 'component',
    componentExport: '',
    pluginVersion: '',
    pluginEpoch: 0,
    webCssUrl: '',
  },
)

type ViewState = 'loading' | 'ready' | 'error' | 'inactive'

const state = ref<ViewState>('loading')
const errorMessage = ref('')
const inactiveMessage = ref('')
// 组件定义本身不需要深层响应式：用 shallowRef 避免 Vue 把 defineComponent 结果包成 reactive 对象（会告警）。
const hostComponent = shallowRef<Component | null>(null)
const mountEl = ref<HTMLElement | null>(null)

let currentCtx: PluginCtx | null = null
let mountDispose: (() => void) | null = null
let cssHref: string | null = null
/** 递增令牌：卸载或重载后，旧动态 import 的回包一律作废，不再写状态。 */
let loadToken = 0
let mounted = false

function errorText(error: unknown): string {
  if (error instanceof Error && error.message) return error.message
  if (typeof error === 'string' && error) return error
  try {
    const text = String(error ?? '')
    if (text && text !== '[object Object]') return text
  } catch {
    // 忽略不可字符串化的异常值。
  }
  return '未知错误'
}

/** 测试注入钩子优先；生产走浏览器原生动态 import（URL 由后端下发，前端不拼路径）。 */
async function loadPluginModule(entryUrl: string): Promise<any> {
  const hook = (globalThis as any).__APPHUB_PLUGIN_LOADER__
  if (typeof hook === 'function') {
    return await hook(entryUrl)
  }
  return await import(/* @vite-ignore */ entryUrl)
}

/** 从模块命名空间取导出；兼容测试里 loader 返回 `{ default: {...} }` 的包装形态。 */
function pickExport(mod: any, name: string): any {
  if (!mod) return undefined
  if (typeof mod === 'object' && name in mod) return mod[name]
  if (mod.default && typeof mod.default === 'object' && name in mod.default) {
    return mod.default[name]
  }
  return undefined
}

/** 组件模式的内层包装：把本实例的 ctx 注入插件组件树（provide 必须在 setup 内同步调用）。 */
function buildHostComponent(component: Component, ctx: PluginCtx): Component {
  return defineComponent({
    name: 'PluginComponentHost',
    setup() {
      provide(PLUGIN_CTX_KEY, ctx)
      return () => h(component)
    },
  })
}

function releaseCss(): void {
  if (cssHref) {
    releasePluginCss(cssHref)
    cssHref = null
  }
}

/** 回收 mount 实例、容器内容与 ctx（顺序：先插件自清理，再宿主上下文，最后清 DOM）。 */
function disposeHost(): void {
  if (mountDispose) {
    const dispose = mountDispose
    mountDispose = null
    try {
      dispose()
    } catch {
      // 单插件 dispose 失败不能阻断卸载流程。
    }
  }
  if (mountEl.value) {
    try {
      mountEl.value.innerHTML = ''
    } catch {
      // 极端情况下节点已脱离文档：忽略。
    }
  }
  if (currentCtx) {
    const ctx = currentCtx
    currentCtx = null
    try {
      ctx.dispose()
    } catch {
      // 同上：清理尽力而为。
    }
  }
}

function teardown(): void {
  hostComponent.value = null
  disposeHost()
  releaseCss()
}

function fail(error: unknown): void {
  teardown()
  errorMessage.value = errorText(error)
  state.value = 'error'
}

async function init(): Promise<void> {
  const token = ++loadToken
  teardown()
  errorMessage.value = ''
  inactiveMessage.value = ''
  state.value = 'loading'

  // 没有 web 入口（纯后端插件、on-demand 尚未激活的插件）：安静占位，不算错误、不抛异常。
  if (!props.entryUrl) {
    inactiveMessage.value = '插件前端尚未就绪或未提供前端入口'
    state.value = 'inactive'
    return
  }

  const ctx = createPluginContext(props.pluginId)
  currentCtx = ctx
  const mode = props.mode === 'mount' ? 'mount' : 'component'
  const exportName = props.componentExport || (mode === 'mount' ? 'mount' : 'default')

  try {
    const mod = await loadPluginModule(props.entryUrl)
    if (token !== loadToken) return

    if (mode === 'mount') {
      const mountFn =
        pickExport(mod, exportName) ?? (typeof mod?.default === 'function' ? mod.default : undefined)
      if (typeof mountFn !== 'function') {
        throw new Error(`插件模块缺少挂载函数导出「${exportName}」`)
      }
      cssHref = acquirePluginCss(props.webCssUrl, props.pluginId)
      state.value = 'ready'
      // 等 DOM 把挂载容器真正渲染出来，再交给插件 mount。
      await nextTick()
      if (token !== loadToken) return
      const el = mountEl.value
      if (!el) throw new Error('插件挂载容器尚未就绪')
      const result = await mountFn(el, ctx)
      if (token !== loadToken) {
        // mount 期间组件已卸载/重载：立刻回收异步返回的 dispose，避免泄漏。
        if (typeof result === 'function') {
          try {
            result()
          } catch {
            // 忽略迟到的 dispose 异常。
          }
        }
        return
      }
      if (typeof result === 'function') mountDispose = result
      return
    }

    const component = pickExport(mod, exportName) ?? mod?.default
    if (!component) {
      throw new Error(`插件模块缺少组件导出「${exportName}」`)
    }
    cssHref = acquirePluginCss(props.webCssUrl, props.pluginId)
    hostComponent.value = buildHostComponent(component, ctx)
    state.value = 'ready'
  } catch (error) {
    if (token !== loadToken) return
    fail(error)
  }
}

async function reload(): Promise<void> {
  await init()
}

onMounted(() => {
  mounted = true
  void init()
})

onBeforeUnmount(() => {
  mounted = false
  loadToken += 1
  teardown()
})

onErrorCaptured((error) => {
  // 插件组件渲染/生命周期抛错：收拢到本区域占位，不影响工作区其余部分。
  loadToken += 1
  fail(error)
  return false
})

// 父层未用 :key 强制重建时，epoch/入口变化也要重载（清掉旧实例与 ctx 订阅）。
watch(
  () =>
    [
      props.pluginId,
      props.entryUrl,
      props.mode,
      props.componentExport,
      props.pluginEpoch,
    ] as const,
  (next, prev) => {
    if (!mounted || !prev) return
    if (next.every((value, index) => value === prev[index])) return
    void init()
  },
  { flush: 'post' },
)

defineExpose({ reload })
</script>

<template>
  <div class="plugin-view" :data-plugin-id="pluginId" :data-mode="mode">
    <div v-if="state === 'error'" class="plugin-view-error" role="alert">
      <div class="plugin-view-error-title">此插件区域加载失败</div>
      <div class="plugin-view-error-meta">插件：<code>{{ pluginId }}</code></div>
      <div class="plugin-view-error-msg">{{ errorMessage }}</div>
      <button class="btn plugin-view-retry" type="button" @click="reload">重试</button>
    </div>
    <div v-else-if="state === 'inactive'" class="plugin-view-inactive">{{ inactiveMessage }}</div>
    <div v-else-if="state === 'loading'" class="plugin-view-loading">正在加载插件…</div>
    <template v-else>
      <div v-if="mode === 'mount'" ref="mountEl" class="plugin-view-mount" />
      <component :is="hostComponent" v-else-if="hostComponent" />
    </template>
  </div>
</template>

<style scoped>
/* display: contents 让插件根节点直接参与槽位父容器的 flex/grid 布局，壳不额外加一层盒子。 */
.plugin-view {
  display: contents;
}

.plugin-view-loading,
.plugin-view-inactive {
  color: var(--muted);
  font-size: 12px;
  padding: 4px 2px;
}

.plugin-view-error {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--fault);
  border-radius: var(--r-card);
  background: var(--fault-bg);
  color: var(--fault-ink);
  font-size: 13px;
}

.plugin-view-error-title {
  font-weight: 600;
}

.plugin-view-error-meta,
.plugin-view-error-msg {
  font-size: 12px;
  word-break: break-word;
}

.plugin-view-retry {
  align-self: flex-start;
  margin-top: 4px;
}

</style>
