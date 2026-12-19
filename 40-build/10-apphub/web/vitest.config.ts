import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import fs from 'node:fs'
import { createRequire } from 'node:module'

const shared = path.resolve(__dirname, 'shared')
// 插件 web-tests 位于 ../plugins/<id>/web-tests，向上找不到 web/node_modules；
// 用 web/package.json 建 require，把裸包名硬解析到本工程安装的那一份。
const require = createRequire(path.resolve(__dirname, 'package.json'))

/** 取 web/node_modules 内包的 ESM 入口；exports 未暴露 package.json 时回退 require 入口。 */
function resolveEsmEntry(packageName: string): string {
  try {
    const pkgJsonPath = require.resolve(`${packageName}/package.json`)
    const pkg = JSON.parse(fs.readFileSync(pkgJsonPath, 'utf8')) as { module?: string }
    if (pkg.module) return path.resolve(path.dirname(pkgJsonPath), pkg.module)
  } catch {
    // 忽略并按 require 入口兜底
  }
  return require.resolve(packageName)
}

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: [
      { find: '@', replacement: path.resolve(__dirname, 'src') },
      { find: '@shared', replacement: shared },
      { find: '@apphub/sdk', replacement: path.resolve(__dirname, 'src/plugin-sdk/sdk-entry.ts') },
      // 精确匹配裸包名，避免误伤 `element-plus/dist/index.css` 等子路径。
      { find: /^vue$/, replacement: resolveEsmEntry('vue') },
      { find: /^element-plus$/, replacement: resolveEsmEntry('element-plus') },
      { find: /^marked$/, replacement: resolveEsmEntry('marked') },
      { find: /^@vue\/test-utils$/, replacement: resolveEsmEntry('@vue/test-utils') },
    ],
    dedupe: ['vue', 'element-plus'],
  },
  // 实测（Vitest 3.2.7 + Windows）：默认 workspace root 是 web/，位于 ../plugins 下的
  // web-tests 虽能被 include 收集，但加载时会被 Vite fs 边界拒绝并报「Does the file exist?」。
  // 测试运行器没有 dev server 的 server 段可继承，只能显式放行 apphub 根。
  server: {
    fs: {
      allow: [path.resolve(__dirname), path.resolve(__dirname, '..')],
    },
  },
  test: {
    // 纯函数与 store 都不碰 DOM，但 jsdom 让 document.visibilityState 与 fetch 桩可用。
    environment: 'jsdom',
    // 壳体测试与各插件 web-tests 一起收集；Fixture demo 的测试也走这条路径。
    include: ['tests/**/*.spec.ts', '../plugins/*/web-tests/**/*.spec.ts'],
    restoreMocks: true,
    unstubGlobals: true,
  },
})
