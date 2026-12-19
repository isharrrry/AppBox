/**
 * AppHub 插件共享运行时注入插件（Vite 构建期工具）。
 *
 * 目标：插件用 Vite lib 模式构建，`vue` / `element-plus` / `@apphub/sdk` 全部作为 external；
 * 浏览器里插件 ESM 通过 import map 把这些裸导入解析到 `./sdk/*.mjs`。
 * `./sdk/*.mjs` 不是第二份运行时，而是一行行静态 export，直接转发到壳挂载前写入的
 * `window.__APPHUB_SDK__`（见壳 `main.ts`），从而保证插件与壳共享同一个 Vue/Element Plus/SDK 实例。
 */

import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const WEB_DIR = path.resolve(__dirname, '..')
const webRequire = createRequire(path.resolve(WEB_DIR, 'package.json'))

/** 合法 JS 标识符：只有这些导出名才能用 `export const <name>` 点号转发。 */
const IDENTIFIER_RE = /^[A-Za-z_$][\w$]*$/

/**
 * JS 保留字：即使满足标识符正则，也不能作为 `export const` 的绑定名。
 * Vue 目前没有导出这些名字；过滤掉是为了避免依赖升级后生成非法语法。
 */
const RESERVED_WORDS = new Set([
  'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'debugger', 'default',
  'delete', 'do', 'else', 'enum', 'export', 'extends', 'false', 'finally', 'for', 'function',
  'if', 'implements', 'import', 'in', 'instanceof', 'interface', 'let', 'new', 'null',
  'package', 'private', 'protected', 'public', 'return', 'static', 'super', 'switch', 'this',
  'throw', 'true', 'try', 'typeof', 'var', 'void', 'while', 'with', 'yield',
])

/**
 * Element Plus 只转发插件实际用到的组件/函数式 API。
 * 全量 Element Plus 有 500+ 导出，全部写 shim 既臃肿也容易把内部实现名暴露给插件。
 * 这里按计划白名单维护；构建时若某个键在当前版本不存在，直接跳过，不让旧版本拖死构建。
 */
export const ELEMENT_PLUS_EXPORT_NAMES = [
  'ElMessage',
  'ElMessageBox',
  'ElSwitch',
  'ElDrawer',
  'ElConfigProvider',
  'ElTooltip',
]

/**
 * `@apphub/sdk` 的运行时导出名，必须与 `web/src/plugin-sdk/sdk-entry.ts` 的真实导出名一致。
 *
 * 为什么不能在构建期直接解析 `sdk-entry.ts`：
 * - 它是 TypeScript 源码，里面混有 `export type` 与路径别名 `@/...`，Node 的 require 读不了；
 * - 因此这里维护静态数组，`web/tests/plugin-sdk-build.spec.ts` 用 fs 读取 sdk-entry.ts
 *   的静态文本并逐名比对，任何一侧新增/删除导出都会让测试立刻失败，防止两边漂移。
 */
export const SDK_EXPORT_NAMES = [
  // ctx.ts
  'PLUGIN_CTX_KEY',
  'usePluginCtx',
  'createPluginContext',
  'configurePluginHost',
  'emitPluginEvent',
  'listRegisteredSkins',
  'registeredSkinMap',
  // api/http.ts
  'request',
  'uploadForm',
  'describeError',
  'getToken',
  'setToken',
  'apiStatus',
  'toUrl',
  'ApiError',
  'TimeoutError',
  'OfflineError',
  'UnauthorizedError',
  'CODE_UNAUTHORIZED',
  'DEFAULT_TIMEOUT_MS',
  'UPLOAD_TIMEOUT_MS',
  'TOKEN_STORAGE_KEY',
  // lib/format.ts
  'formatClock',
  'formatUptime',
  'formatRelative',
  'formatPorts',
  // ui/*.vue
  'Icon',
  'Card',
  'StatusPill',
  'PageHead',
  // 壳版本
  'SDK_VERSION',
]

export const SDK_FILE_NAMES = ['vue.mjs', 'element-plus.mjs', 'apphub-sdk.mjs']

/** import map 的固定内容；`./sdk/...` 相对 index.html 所在目录解析，兼容 `base: './'`。 */
export const IMPORT_MAP = {
  imports: {
    vue: './sdk/vue.mjs',
    'element-plus': './sdk/element-plus.mjs',
    '@apphub/sdk': './sdk/apphub-sdk.mjs',
  },
}

export const IMPORT_MAP_TAG = `<script type="importmap">${JSON.stringify(IMPORT_MAP)}</script>`

function generateVueShim() {
  const vue = webRequire('vue')
  const names = Object.keys(vue)
    .filter((name) => name !== 'default' && IDENTIFIER_RE.test(name) && !RESERVED_WORDS.has(name))
    .sort()

  // 首行就带 `window.__APPHUB_SDK__`，既方便排查，也便于产物测试做轻量断言。
  const lines = ['// 自动生成：纯转发宿主 window.__APPHUB_SDK__.vue，不包含第二份 Vue 运行时。']
  for (const name of names) {
    lines.push(`export const ${name} = window.__APPHUB_SDK__.vue.${name}`)
  }
  // Vue 包没有 default 导出，但插件侧有时会 `import Vue from 'vue'`；没有 default 时回退到命名空间对象。
  lines.push('export default window.__APPHUB_SDK__.vue.default ?? window.__APPHUB_SDK__.vue')
  return `${lines.join('\n')}\n`
}

function generateElementPlusShim() {
  const elementPlus = webRequire('element-plus')
  const available = ELEMENT_PLUS_EXPORT_NAMES.filter((name) =>
    Object.prototype.hasOwnProperty.call(elementPlus, name),
  )

  const lines = ['// 自动生成：纯转发宿主 window.__APPHUB_SDK__.elementPlus（仅白名单组件/API）。']
  for (const name of available) {
    lines.push(`export const ${name} = window.__APPHUB_SDK__.elementPlus.${name}`)
  }
  return `${lines.join('\n')}\n`
}

function generateApphubSdkShim() {
  const lines = ['// 自动生成：纯转发宿主 window.__APPHUB_SDK__.sdk（与 sdk-entry.ts 导出名一致）。']
  for (const name of SDK_EXPORT_NAMES) {
    lines.push(`export const ${name} = window.__APPHUB_SDK__.sdk.${name}`)
  }
  return `${lines.join('\n')}\n`
}

/**
 * 生成三份纯转发 shim 的文本内容。
 * 返回普通对象，key 是文件名（不含 `/sdk/` 前缀），value 是 UTF-8 文本。
 * dev/preview 中间件与构建产物写入共用这一份结果，避免 dev 与 prod 漂移。
 */
export function generateSdkFiles() {
  return {
    'vue.mjs': generateVueShim(),
    'element-plus.mjs': generateElementPlusShim(),
    'apphub-sdk.mjs': generateApphubSdkShim(),
  }
}

/**
 * 在 `<head>` 末尾注入 import map。
 * 必须位于任何 module 脚本之前；壳的 `main.ts` 脚本在 body 里，因此放进 head 一定早于它。
 * 已有 importmap 时幂等返回，避免 dev 热更新或多次 transform 重复注入。
 */
export function injectImportMap(html) {
  if (typeof html !== 'string' || !html) return html
  if (/<script\b[^>]*\btype=["']importmap["'][^>]*>/i.test(html)) return html

  const tag = `    ${IMPORT_MAP_TAG}\n`
  // 优先紧跟在 `<head>` 开始标签后：dev 下 Vite 会把 `/@vite/client` 等 module 脚本注入 head，
  // import map 必须排在所有 module 脚本之前，放在 head 最前面最稳妥。
  if (/<head[^>]*>/i.test(html)) {
    return html.replace(/<head[^>]*>/i, (match) => `${match}\n${tag}`)
  }
  if (/<\/head>/i.test(html)) {
    return html.replace(/<\/head>/i, `${tag}  </head>`)
  }
  // 没有 head 的片段（极少见）也要保证 import map 在最前面。
  return `${tag}${html}`
}

/** 生成 dev / preview 共用的 `/sdk/*.mjs` 中间件。 */
function createSdkMiddleware(getFiles) {
  return (req, res, next) => {
    const requestPath = String(req.url || '').split('?')[0]
    const prefix = '/sdk/'
    if (!requestPath.startsWith(prefix)) {
      next()
      return
    }
    const fileName = requestPath.slice(prefix.length)
    const files = getFiles()
    if (!Object.prototype.hasOwnProperty.call(files, fileName)) {
      next()
      return
    }
    res.statusCode = 200
    res.setHeader('Content-Type', 'text/javascript; charset=utf-8')
    res.setHeader('Cache-Control', 'no-store')
    res.end(files[fileName])
  }
}

/**
 * Vite 插件工厂：接入 `vite.config.ts` 的 `plugins` 数组。
 *
 * 负责四件事：
 * 1. dev/preview：中间件响应 `/sdk/{vue,element-plus,apphub-sdk}.mjs`；
 * 2. dev/build：`transformIndexHtml` 注入 import map；
 * 3. build：`writeBundle` 把三份 shim 写入输出目录的 `sdk/`；
 * 4. 所有阶段复用同一份生成结果，file 内容与 dev 完全一致。
 */
export function apphubPluginSdk() {
  let cachedFiles = null
  let resolvedOutDir = null

  const getFiles = () => {
    if (!cachedFiles) cachedFiles = generateSdkFiles()
    return cachedFiles
  }

  return {
    name: 'apphub-plugin-sdk',
    // 提前于 Vite 内置 HTML 插件与静态服务中间件执行，保证 importmap 与 /sdk/* 拦截顺序正确。
    enforce: 'pre',
    configResolved(config) {
      resolvedOutDir = path.resolve(config.root, config.build.outDir)
    },
    transformIndexHtml(html) {
      return injectImportMap(html)
    },
    configureServer(server) {
      server.middlewares.use(createSdkMiddleware(getFiles))
    },
    configurePreviewServer(server) {
      server.middlewares.use(createSdkMiddleware(getFiles))
    },
    writeBundle(options) {
      const outDir = options && options.dir ? path.resolve(options.dir) : resolvedOutDir
      if (!outDir) return
      const sdkDir = path.join(outDir, 'sdk')
      fs.mkdirSync(sdkDir, { recursive: true })
      const files = getFiles()
      for (const fileName of SDK_FILE_NAMES) {
        fs.writeFileSync(path.join(sdkDir, fileName), files[fileName], 'utf8')
      }
    },
  }
}

export default apphubPluginSdk
