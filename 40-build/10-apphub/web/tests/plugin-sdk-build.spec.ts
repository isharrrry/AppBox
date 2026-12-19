import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
// @ts-ignore 构建期 Node ESM 工具没有独立类型声明，这里直接按运行时模块导入
import { ELEMENT_PLUS_EXPORT_NAMES, generateSdkFiles, IMPORT_MAP, SDK_EXPORT_NAMES } from '../tools/apphub-plugin-sdk-vite.mjs'

const testDir = path.dirname(fileURLToPath(import.meta.url))
const webDir = path.resolve(testDir, '..')
const rootDir = path.resolve(webDir, '..')
const sdkEntryPath = path.join(webDir, 'src', 'plugin-sdk', 'sdk-entry.ts')
const distDir = path.join(rootDir, 'src', 'apphub', 'web', 'dist')
const distIndexPath = path.join(distDir, 'index.html')

/**
 * 从 sdk-entry.ts 静态文本中提取“运行时导出名”（排除 export type / 内联 type 项）。
 * 不跑 TS 编译器，避免测试本身依赖额外的编译步骤；sdk-entry.ts 的导出语句形态稳定：
 *   export { A, B, type C } from '...'
 *   export { default as D } from '...'
 *   export const E = ...
 */
function extractRuntimeExportNames(source: string): string[] {
  const names = new Set<string>()
  // 注释里的内容不能算导出，先清掉块注释与整行注释。
  const cleaned = source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')

  // export type { ... } 整体跳过（`(?!type\b)` 负向前瞻）。
  const reExportRe = /export\s+(?!type\b)\{([\s\S]*?)\}\s*(?:from\s+['"][^'"]+['"])?/g
  let match: RegExpExecArray | null
  while ((match = reExportRe.exec(cleaned))) {
    for (const raw of match[1].split(',')) {
      const part = raw.trim()
      if (!part || /^type\s+/.test(part)) continue
      const asMatch = part.match(/\bas\s+([A-Za-z_$][\w$]*)$/)
      const name = asMatch ? asMatch[1] : part
      if (/^[A-Za-z_$][\w$]*$/.test(name)) names.add(name)
    }
  }

  const declRe = /export\s+(?:declare\s+)?(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)/g
  while ((match = declRe.exec(cleaned))) names.add(match[1])

  return [...names]
}

describe('插件 SDK 共享运行时', () => {
  it('generateSdkFiles 生成三份纯转发 shim', () => {
    const files = generateSdkFiles()
    expect(Object.keys(files).sort()).toEqual(['apphub-sdk.mjs', 'element-plus.mjs', 'vue.mjs'])

    const vueShim = files['vue.mjs']
    expect(vueShim.split('\n')[0]).toContain('window.__APPHUB_SDK__')
    expect(Buffer.byteLength(vueShim, 'utf8')).toBeLessThan(30 * 1024)
    expect(vueShim).toContain('export const ref = window.__APPHUB_SDK__.vue.ref')
    expect(vueShim).toContain(
      'export default window.__APPHUB_SDK__.vue.default ?? window.__APPHUB_SDK__.vue',
    )
    // 纯转发：不能混入 Vue 实现；default 不能生成非法的 `export const default`。
    expect(vueShim).not.toContain('function createApp')
    expect(vueShim).not.toContain('export const default =')

    const elementPlusShim = files['element-plus.mjs']
    expect(elementPlusShim).toContain(
      'export const ElMessage = window.__APPHUB_SDK__.elementPlus.ElMessage',
    )
    const epExportNames = [...elementPlusShim.matchAll(/^export const (\w+) = /gm)].map((m) => m[1])
    expect(epExportNames.length).toBeGreaterThan(0)
    expect(epExportNames.every((name) => ELEMENT_PLUS_EXPORT_NAMES.includes(name))).toBe(true)
    expect(elementPlusShim).not.toContain('window.__APPHUB_SDK__.element-plus')

    const sdkShim = files['apphub-sdk.mjs']
    for (const name of SDK_EXPORT_NAMES) {
      expect(sdkShim).toContain(`export const ${name} = window.__APPHUB_SDK__.sdk.${name}`)
    }
  })

  it('SDK_EXPORT_NAMES 与 sdk-entry.ts 的运行时导出名一致（防漂移）', () => {
    const source = fs.readFileSync(sdkEntryPath, 'utf8')
    const fromSdkEntry = extractRuntimeExportNames(source).sort()
    const fromShim = [...SDK_EXPORT_NAMES].sort()

    expect(new Set(SDK_EXPORT_NAMES).size).toBe(SDK_EXPORT_NAMES.length)
    expect(fromShim).toEqual(fromSdkEntry)
  })

  it('import map 映射到 ./sdk/ 相对路径', () => {
    expect(IMPORT_MAP.imports).toEqual({
      vue: './sdk/vue.mjs',
      'element-plus': './sdk/element-plus.mjs',
      '@apphub/sdk': './sdk/apphub-sdk.mjs',
    })
  })

  it('Vitest 配置收集插件 web-tests，且 fixture-demo 测试文件存在', () => {
    const vitestConfig = fs.readFileSync(path.join(webDir, 'vitest.config.ts'), 'utf8')
    expect(vitestConfig).toContain('../plugins/*/web-tests/**/*.spec.ts')
    expect(fs.existsSync(path.join(rootDir, 'plugins', 'fixture-demo', 'web-tests', 'demo.spec.ts'))).toBe(
      true,
    )
  })

  // 以下断言依赖 npm run build 的产物；dist 不存在时跳过，build 后重跑会真正核对。
  it.skipIf(!fs.existsSync(distIndexPath))('dist/index.html 含 importmap 且排在 module 脚本之前', () => {
    const html = fs.readFileSync(distIndexPath, 'utf8')
    const importMapMatch = html.match(
      /<script\b[^>]*type=["']importmap["'][^>]*>([\s\S]*?)<\/script>/i,
    )
    expect(importMapMatch, 'dist/index.html 应包含 importmap').not.toBeNull()

    const importMap = JSON.parse(importMapMatch![1])
    expect(importMap.imports).toEqual({
      vue: './sdk/vue.mjs',
      'element-plus': './sdk/element-plus.mjs',
      '@apphub/sdk': './sdk/apphub-sdk.mjs',
    })

    const importMapIndex = html.indexOf(importMapMatch![0])
    const firstModuleScriptIndex = html.search(/<script\b[^>]*\btype=["']module["']/i)
    expect(firstModuleScriptIndex, 'dist/index.html 应包含入口 module 脚本').toBeGreaterThan(-1)
    expect(importMapIndex).toBeLessThan(firstModuleScriptIndex)
  })

  it.skipIf(!fs.existsSync(distIndexPath))(
    'dist/sdk/*.mjs 存在，vue.mjs 为小于 30kB 的纯转发',
    () => {
      const expected = generateSdkFiles()
      const vuePath = path.join(distDir, 'sdk', 'vue.mjs')
      expect(fs.existsSync(vuePath)).toBe(true)
      const vueText = fs.readFileSync(vuePath, 'utf8')
      expect(Buffer.byteLength(vueText, 'utf8')).toBeLessThan(30 * 1024)
      expect(vueText.split('\n')[0]).toContain('window.__APPHUB_SDK__')

      for (const [name, content] of Object.entries(expected)) {
        const filePath = path.join(distDir, 'sdk', name)
        expect(fs.existsSync(filePath), `${name} 应存在`).toBe(true)
        expect(fs.readFileSync(filePath, 'utf8')).toBe(content)
      }
    },
  )
})
