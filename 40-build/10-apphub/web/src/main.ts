import { createApp } from 'vue'
import * as VueNS from 'vue'
import { ElConfigProvider, ElDrawer, ElMessage, ElMessageBox, ElSwitch, ElTooltip } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'

// 顺序有讲究：先组件库，再设计令牌与共用样式，最后本工程的变量映射与私有样式。
// 反过来会被 Element Plus 的默认色覆盖，深色主题也会失效。
import '@shared/tokens.css'
import '@shared/app.css'
// 共享脚本：0 延迟悬停提示由 ui.js 统一注册。
import '@shared/ui.js'
import '@/styles/element.css'
import '@/styles/layout.css'
import '@/styles/console.css'

import App from './App.vue'
import { router } from './router'
import { ensureRandomUUID } from '@/lib/random-uuid'
import * as sdkEntry from '@/plugin-sdk/sdk-entry'
import { configurePluginHost } from '@/plugin-sdk/ctx'
import {
  applyBrand,
  getThemeMode,
  installPluginRoutes,
  notifyPluginsChanged,
  refreshPlugins,
  registerSearchProvider,
  resetBrand,
  setThemeMode,
  startShellPolling,
} from '@/store/shell'

// 改名后的浏览器偏好迁移：旧 `as.deployhub.*` 键一次搬到新 `as.apphub.*` 键。
// 只做“新键不存在时复制”，不删除旧键——万一用户回退旧版本，偏好还在。
const LEGACY_STORAGE_KEYS: Array<[string, string]> = [
  ['as.deployhub.theme', 'as.apphub.theme'],
  ['as.deployhub.token', 'as.apphub.token'],
  ['as.deployhub.poll', 'as.apphub.poll'],
  ['as.deployhub.sidebar.collapsed', 'as.apphub.sidebar.collapsed'],
]
try {
  for (const [oldKey, newKey] of LEGACY_STORAGE_KEYS) {
    const oldValue = window.localStorage.getItem(oldKey)
    if (oldValue !== null && window.localStorage.getItem(newKey) === null) {
      window.localStorage.setItem(newKey, oldValue)
    }
  }
} catch {
  // 隐私模式/存储被禁：不影响使用，各模块本来就有读取兜底。
}

// 局域网用 http://IP 打开时 crypto.randomUUID 不存在，先补齐再挂载，
// 否则页面与浏览器插件的交互会在这里断掉。
ensureRandomUUID()

// 首帧主题由 index.html 内联脚本落到 <html data-theme>；主题三态控制器属于 apphub-theme 插件，
// 壳不再 import 旧 lib/theme.ts（计划 §4.8：未装主题插件时保持基线外观）。

/*
 * 插件共享运行时（§4.8）：插件 ESM 经 import map 解析到 ./sdk/*.mjs，
 * 那些 shim 只是静态转发自这里的 window.__APPHUB_SDK__，全页只有一份 Vue / Element Plus。
 * 必须在任何插件组件被加载之前填好，所以放在挂载之前。
 */
;(window as unknown as { __APPHUB_SDK__?: unknown }).__APPHUB_SDK__ = {
  vue: VueNS,
  elementPlus: {
    ElMessage,
    ElMessageBox,
    ElSwitch,
    ElDrawer,
    ElConfigProvider,
    ElTooltip,
  },
  sdk: sdkEntry,
}

// 宿主钩子：SDK 的 ctx 调 notifyPluginsChanged / registerSearchProvider / brand / theme 时落到壳 store。
// 这只注入回调，不在这里实例化插件；插件实例化由 PluginView 按需完成。
configurePluginHost({
  notifyPluginsChanged,
  registerSearchProvider,
  applyBrand,
  resetBrand,
  getThemeMode,
  setThemeMode,
})

/**
 * 壳启动顺序：先拿到插件快照并挂好动态路由，再挂 Vue 应用。
 *
 * 这样做的好处：
 * - 首次渲染就带着正确的导航/首页（插件认领 `/` 或通用架子欢迎页），不会先闪一下默认屏；
 * - 即使 `/api/plugins` 失败（后端暂时没起），也要照常挂载：壳自己显示断连横幅，
 *   后续 5s 心跳发现 `plugins_revision` 变化会自动补拉并重算路由。
 */
async function bootstrap(): Promise<void> {
  try {
    await refreshPlugins()
    // refreshPlugins 成功时内部已调用过一次；这里再调一次是幂等的，
    // 也保证「失败后保留旧快照」时初始路由仍处于已安装状态。
    installPluginRoutes()
  } catch (error) {
    // refreshPlugins 内部已消化常规错误并写入 shellState.loadError；这里只兜底保证壳能挂载。
    console.error('[apphub] 初始化插件路由失败，仍继续挂载壳', error)
  }

  // 组件按需注册：全量 use(ElementPlus) 会把整套组件打进产物（实测单块 2.4MB）。
  // 提示类（ElMessage / ElMessageBox）是函数式 API，由调用方直接 import，不在这里注册；
  // 中文文案靠 App.vue 里的 ElConfigProvider 提供（抽屉关闭按钮的 aria-label 也走它）。
  const app = createApp(App)
  app.use(router)
  app.use(ElConfigProvider)
  app.use(ElSwitch)
  app.use(ElDrawer)
  // ElTooltip 也会被插件通过共享运行时使用，壳侧一并注册，减少插件自己漏注册导致的警告。
  app.use(ElTooltip)
  app.mount('#app')

  // 5s 心跳：发现后端 plugins_revision 变化即重拉 /api/plugins（跨标签页/后台部署最迟 5s 同步）。
  startShellPolling()
}

void bootstrap()
