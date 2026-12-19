import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import fs from 'node:fs'
import { createRequire } from 'node:module'
// @ts-ignore 构建期 Node ESM 工具没有独立类型声明；Vite 加载配置时由 Node 解析
import { apphubPluginSdk } from './tools/apphub-plugin-sdk-vite.mjs'

// 共享视觉层（令牌、通用样式、图标与工作区工具）随仓库放在 web/shared。
const shared = path.resolve(__dirname, 'shared')
// 精确解析依赖到 web/node_modules：插件源码在 plugins/<id>/web-src 下，向上找不到本工程的 node_modules。
const require = createRequire(path.resolve(__dirname, 'package.json'))

/**
 * 用 web/package.json 的 require 定位包，再取其真实 ESM 入口（package.json#module）。
 *
 * 为什么不能直接 alias 到 require.resolve(pkg)：
 * - require.resolve 按 `require` 条件会落到 CJS 入口（element-plus/lib/index.js），
 *   Vite 会把 500+ 组件全量打进壳包（实测入口块 2MB+），失去作用域裁剪与 tree-shaking；
 * - 取 ESM 入口（es/index.mjs、vue.runtime.esm-bundler.js）既仍是 web/node_modules 下的真实文件，
 *   又能让壳只打进实际用到的组件。
 */
function resolveEsmEntry(packageName: string): string {
  try {
    const pkgJsonPath = require.resolve(`${packageName}/package.json`)
    const pkg = JSON.parse(fs.readFileSync(pkgJsonPath, 'utf8')) as { module?: string }
    if (pkg.module) return path.resolve(path.dirname(pkgJsonPath), pkg.module)
  } catch {
    // 包的 exports 没暴露 package.json 时回退到 require 入口。
  }
  return require.resolve(packageName)
}

export default defineConfig({
  plugins: [vue(), apphubPluginSdk()],
  resolve: {
    alias: [
      { find: '@', replacement: path.resolve(__dirname, 'src') },
      { find: '@shared', replacement: shared },
      { find: '@apphub/sdk', replacement: path.resolve(__dirname, 'src/plugin-sdk/sdk-entry.ts') },
      // 精确匹配裸包名，避免把 `element-plus/dist/index.css` 这类子路径也改写成 lib/index.js/...
      { find: /^vue$/, replacement: resolveEsmEntry('vue') },
      { find: /^element-plus$/, replacement: resolveEsmEntry('element-plus') },
      { find: /^marked$/, replacement: resolveEsmEntry('marked') },
    ],
    // 同一页面只允许一份 Vue / Element Plus 运行时，避免插件与壳各拿一份实例。
    dedupe: ['vue', 'element-plus'],
  },
  // 相对基址：构建产物可由后端同源 HTTP 托管，也可挂在任意静态前缀下。
  // 拆成多文件 ESM 后浏览器在 file:// 下会拦截跨文件动态 import，不再承诺双击 dist/index.html。
  base: './',
  server: {
    // 5101 是本控制台前端的固定口；5100 是后端，5085/5087/5098/5099/8008/5097 已被各模块占用。
    port: 5101,
    // dev 也必须显式绑 127.0.0.1：Vite 缺省 host 是 localhost，本机 localhost 首解 ::1，
    // 于是 npm run dev 只绑 [::1]，README 里的 http://127.0.0.1:5101 打不开。
    host: '127.0.0.1',
    fs: {
      // Vite 默认只允许工程根；共享令牌与图标在工程外、插件源码在 apphub 根下，必须显式放行。
      allow: [path.resolve(__dirname), shared, path.resolve(__dirname, '..')],
    },
    // 走代理而不是直连：浏览器同源，省掉 CORS 预检，也让「页面能不能用」只取决于后端是否在跑。
    proxy: {
      '/api': { target: 'http://127.0.0.1:5100', changeOrigin: true },
      // 插件静态资源也由后端托管：把动态 import('/plugin-assets/...') 转发给 5100，避免拿到 SPA HTML。
      '/plugin-assets': { target: 'http://127.0.0.1:5100', changeOrigin: true },
    },
  },
  // preview 必须显式绑 127.0.0.1：默认只监听 localhost（IPv6 的 ::1），
  // 于是 http://127.0.0.1:5101 打不开、而 http://localhost:5101 能开——同一个端口两种结果。
  preview: { port: 5101, host: '127.0.0.1' },
  // 前端产物直接落到 Python 包内（apphub/web/dist），既供后端同源托管，
  // 也会随 wheel 的 package-data 一起发布，避免 pip 安装后只有 API 没有界面。
  build: {
    outDir: path.resolve(__dirname, '../src/apphub/web/dist'),
    emptyOutDir: true,
    sourcemap: false,
  },
})
