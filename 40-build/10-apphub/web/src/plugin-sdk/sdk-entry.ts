/**
 * `@apphub/sdk` 的“壳侧真实入口”（Vitest / shell 构建用）。
 *
 * 浏览器里插件 ESM 通过 import map 解析到 `./sdk/apphub-sdk.mjs`，
 * 后者由 `web/tools/apphub-plugin-sdk-vite.mjs` 生成，静态转发自 `window.__APPHUB_SDK__.sdk`。
 * 两个入口必须导出完全相同的名字（build_plugins.mjs / 测试会核对）。
 */

export {
  PLUGIN_CTX_KEY,
  usePluginCtx,
  createPluginContext,
  configurePluginHost,
  emitPluginEvent,
  listRegisteredSkins,
  registeredSkinMap,
  type PluginCtx,
  type PluginBrand,
  type PluginSkinDef,
  type PluginSearchHit,
  type PluginSearchProvider,
  type PluginHostHooks,
} from './ctx'

export {
  request,
  uploadForm,
  describeError,
  getToken,
  setToken,
  apiStatus,
  toUrl,
  ApiError,
  TimeoutError,
  OfflineError,
  UnauthorizedError,
  CODE_UNAUTHORIZED,
  DEFAULT_TIMEOUT_MS,
  UPLOAD_TIMEOUT_MS,
  TOKEN_STORAGE_KEY,
  type Envelope,
  type RequestOptions,
} from '../api/http'

export { formatClock, formatUptime, formatRelative, formatPorts } from '../lib/format'

export { default as Icon } from '../ui/Icon.vue'
export { default as Card } from '../ui/Card.vue'
export { default as StatusPill } from '../ui/StatusPill.vue'
export { default as PageHead } from '../ui/PageHead.vue'

export type Tone = 'normal' | 'warn' | 'fault' | 'off' | 'plain' | 'tag' | 'proc'

/** 壳版本（诊断/设置 Tab 展示用）。 */
export const SDK_VERSION = '1.0.0'
