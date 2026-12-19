import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

/**
 * 壳入口产物断言（Task 6.3）：
 * - 业务屏已全部拆进插件 ESM，壳入口 chunk 不再内联任何业务屏；
 * - 入口 JS 仍 < 上一轮单体基线 583.36 kB（gzip 前），证明首屏只带壳；
 * - SDK shim 与 import map 产物存在。
 */
const WEB_ROOT = resolve(__dirname, '..')
// 前端产物随 Python 包分发，构建输出在 ../src/apphub/web/dist（见 vite.config.ts）。
const DIST = resolve(WEB_ROOT, '..', 'src', 'apphub', 'web', 'dist')

function entryChunk(): { file: string; source: string; size: number } {
  const assets = resolve(DIST, 'assets')
  expect(existsSync(assets)).toBe(true)
  const candidates = readdirSync(assets)
    .filter((name) => /^index-.*\.js$/.test(name))
    .map((name) => resolve(assets, name))
  expect(candidates.length).toBeGreaterThan(0)
  const file = candidates[0]
  const source = readFileSync(file, 'utf-8')
  return { file, source, size: statSync(file).size }
}

describe('壳构建产物：业务代码不进首屏', () => {
  it('入口 JS 不包含服务/应用/仓库/笔记/资源/事件屏的独有接口路径', () => {
    const { source } = entryChunk()
    for (const marker of [
      '/api/transfers',
      '/api/repositories',
      '/api/publishing',
      '/uninstall-preview',
      '/api/notes/',
      '/api/resource/config',
      '/api/admin/services',
      'uninstall-preview',
    ]) {
      expect(source, `壳入口不应内联业务标记 ${marker}`).not.toContain(marker)
    }
  })

  it('入口 chunk 小于原单体基线 583.36 kB（且不超过 500 kB 警告阈值）', () => {
    const { size } = entryChunk()
    expect(size).toBeLessThan(583_360)
    expect(size).toBeLessThan(500 * 1024)
  })

  it('dist 含 import map 与三份纯转发 SDK shim', () => {
    const html = readFileSync(resolve(DIST, 'index.html'), 'utf-8')
    expect(html).toContain('type="importmap"')
    expect(html).toContain('"@apphub/sdk":"./sdk/apphub-sdk.mjs"')
    for (const name of ['vue.mjs', 'element-plus.mjs', 'apphub-sdk.mjs']) {
      const file = resolve(DIST, 'sdk', name)
      expect(existsSync(file), file).toBe(true)
      expect(readFileSync(file, 'utf-8')).toContain('window.__APPHUB_SDK__')
    }
  })
})
