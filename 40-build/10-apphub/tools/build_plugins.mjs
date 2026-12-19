#!/usr/bin/env node
/**
 * AppHub 插件构建管线（Node ESM）。
 *
 * 单个插件的构建流程：
 *   1. 校验 plugins/<id>/manifest.json（id/version/entries，id 必须等于目录名）；
 *   2. 若存在 web-src/：vue-tsc --noEmit → Vite lib 构建（external: vue/element-plus/@apphub/sdk）
 *      → 输出到 packages/<id>@<version>/web/，并同步到 plugins/<id>/web/；
 *   3. 否则若存在 web/index.mjs：原样复制到 packages/<id>@<version>/web/；
 *   4. 复制 py/（排除 tests、test_*.py、__pycache__、*.pyc）；
 *   5. 写标准包 manifest.json（去掉 format 字段），核对 manifest.entries.web；
 *   6. 调用 tools/pack_plugin_zip.py 生成 packages/<id>-<version>.zip。
 *
 * 用法：
 *   node tools/build_plugins.mjs
 *   node tools/build_plugins.mjs --only fixture-demo
 *   node tools/build_plugins.mjs --only apphub-notes,apphub-events
 */

import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { fileURLToPath, pathToFileURL } from 'node:url'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const ROOT = path.resolve(__dirname, '..')
const PLUGINS_DIR = path.join(ROOT, 'plugins')
const PACKAGES_DIR = path.join(ROOT, 'packages')
const WEB_DIR = path.join(ROOT, 'web')
const SHARED_WEB_DIR = path.resolve(ROOT, 'web', 'shared') // 随仓库自带的共享样式与图标
const VUE_TSC_JS = path.join(WEB_DIR, 'node_modules', 'vue-tsc', 'bin', 'vue-tsc.js')
const PACK_SCRIPT = path.join(ROOT, 'tools', 'pack_plugin_zip.py')

const PLUGIN_ID_RE = /^[a-z][a-z0-9]*(-[a-z0-9]+)*$/
const SEMVER_RE = /^\d+\.\d+\.\d+(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?$/
const SKIP_BY_DEFAULT = new Set(['fixture-demo'])

function log(message) {
  console.log(`[build-plugins] ${message}`)
}

function warn(message) {
  console.warn(`[build-plugins] ${message}`)
}

function fail(message) {
  console.error(`[build-plugins] ${message}`)
}

function relativeToRoot(target) {
  return path.relative(ROOT, target).replace(/\\/g, '/')
}

function parseArgs(argv) {
  const only = new Set()
  let sawOnly = false

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--help' || arg === '-h') {
      console.log('用法: node tools/build_plugins.mjs [--only <pluginId>[,<pluginId>...]]...')
      process.exit(0)
    }
    if (arg === '--only') {
      sawOnly = true
      const value = argv[i + 1]
      if (!value || value.startsWith('--')) {
        throw new Error('--only 需要一个插件 ID')
      }
      i += 1
      for (const part of value.split(',')) {
        const id = part.trim()
        if (id) only.add(id)
      }
      continue
    }
    if (arg.startsWith('--only=')) {
      sawOnly = true
      const value = arg.slice('--only='.length)
      for (const part of value.split(',')) {
        const id = part.trim()
        if (id) only.add(id)
      }
      continue
    }
    throw new Error(`未知参数：${arg}`)
  }

  if (sawOnly && only.size === 0) {
    throw new Error('--only 至少需要一个非空插件 ID')
  }
  return { only }
}

function discoverPlugins(only) {
  const allDirs = fs.existsSync(PLUGINS_DIR)
    ? fs
        .readdirSync(PLUGINS_DIR, { withFileTypes: true })
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name)
        .sort()
    : []

  if (only.size > 0) {
    const targets = []
    for (const id of only) {
      const pluginDir = path.join(PLUGINS_DIR, id)
      if (!fs.existsSync(pluginDir) || !fs.statSync(pluginDir).isDirectory()) {
        throw new Error(`指定的插件目录不存在：plugins/${id}`)
      }
      if (!fs.existsSync(path.join(pluginDir, 'manifest.json'))) {
        throw new Error(`指定的插件缺少 manifest.json：plugins/${id}/manifest.json`)
      }
      targets.push(id)
    }
    return targets
  }

  const targets = []
  for (const id of allDirs) {
    if (!fs.existsSync(path.join(PLUGINS_DIR, id, 'manifest.json'))) {
      warn(`跳过无 manifest.json 的目录：plugins/${id}`)
      continue
    }
    if (SKIP_BY_DEFAULT.has(id)) {
      log(`默认跳过 fixture 插件 ${id}（需要时用 --only ${id} 显式构建）`)
      continue
    }
    targets.push(id)
  }
  return targets
}

function readManifest(pluginId) {
  const pluginDir = path.join(PLUGINS_DIR, pluginId)
  const manifestPath = path.join(pluginDir, 'manifest.json')
  let manifest
  try {
    const text = fs.readFileSync(manifestPath, 'utf8').replace(/^\uFEFF/, '')
    manifest = JSON.parse(text)
  } catch (error) {
    throw new Error(`${pluginId}: manifest.json 解析失败：${error.message}`)
  }
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) {
    throw new Error(`${pluginId}: manifest.json 根必须是对象`)
  }

  const { id, version, entries } = manifest
  if (typeof id !== 'string' || !id.trim()) {
    throw new Error(`${pluginId}: manifest.id 必须是非空字符串`)
  }
  if (id !== pluginId) {
    throw new Error(`${pluginId}: manifest.id（${id}）与目录名不一致`)
  }
  if (!PLUGIN_ID_RE.test(id)) {
    throw new Error(`${pluginId}: manifest.id 不合法：${id}`)
  }
  if (typeof version !== 'string' || !version.trim()) {
    throw new Error(`${pluginId}: manifest.version 必须是非空字符串`)
  }
  if (!SEMVER_RE.test(version)) {
    throw new Error(`${pluginId}: manifest.version 不是合法 semver：${version}`)
  }
  if (!entries || typeof entries !== 'object' || Array.isArray(entries)) {
    throw new Error(`${pluginId}: manifest.entries 必须是对象`)
  }
  if (entries.web === undefined && entries.python === undefined) {
    throw new Error(`${pluginId}: manifest.entries 至少需要 web 或 python`)
  }
  for (const key of ['web', 'python']) {
    if (entries[key] !== undefined && (typeof entries[key] !== 'string' || !entries[key].trim())) {
      throw new Error(`${pluginId}: manifest.entries.${key} 必须是非空字符串`)
    }
  }
  return { pluginDir, manifest }
}

/**
 * 复制目录树，并按回调过滤子项。
 * skipFn(item) 返回 true 表示跳过该项（目录返回 true 时整棵子树都不复制）。
 */
function copyTree(srcDir, destDir, skipFn) {
  fs.mkdirSync(destDir, { recursive: true })
  for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
    const srcPath = path.join(srcDir, entry.name)
    const destPath = path.join(destDir, entry.name)
    const isDirectory = entry.isDirectory()
    if (skipFn({ name: entry.name, path: srcPath, isDirectory })) continue
    if (isDirectory) {
      copyTree(srcPath, destPath, skipFn)
    } else if (entry.isFile()) {
      fs.copyFileSync(srcPath, destPath)
    }
  }
}

function copyPythonTree(srcDir, destDir) {
  copyTree(srcDir, destDir, ({ name, isDirectory }) => {
    if (isDirectory) {
      return name === 'tests' || name === '__pycache__'
    }
    if (name === '.DS_Store' || name.endsWith('.pyc')) return true
    if (name === 'conftest.py') return true
    return name.startsWith('test_') && name.endsWith('.py')
  })
}

function resolvePython() {
  // 仓库根（40-build/10-apphub 的 ../..）放共享 .venv，兼容旧布局下 app 根自带 .venv。
  const roots = [ROOT, path.resolve(ROOT, '..', '..')]
  for (const base of roots) {
    const venvWin = path.join(base, '.venv', 'Scripts', 'python.exe')
    if (fs.existsSync(venvWin)) return venvWin
    const venvNix = path.join(base, '.venv', 'bin', 'python')
    if (fs.existsSync(venvNix)) return venvNix
  }
  return 'python'
}

function runVueTsc(pluginId, tsconfigPath) {
  if (!fs.existsSync(VUE_TSC_JS)) {
    throw new Error(`${pluginId}: 找不到 web/node_modules/vue-tsc/bin/vue-tsc.js`)
  }
  log(`${pluginId}: vue-tsc -p ${relativeToRoot(tsconfigPath)} --noEmit`)
  const result = spawnSync(process.execPath, [VUE_TSC_JS, '-p', path.resolve(tsconfigPath), '--noEmit'], {
    cwd: WEB_DIR,
    stdio: 'inherit',
  })
  if (result.error) {
    throw new Error(`${pluginId}: 无法运行 vue-tsc：${result.error.message}`)
  }
  if (result.status !== 0) {
    throw new Error(`${pluginId}: vue-tsc 类型检查失败（exit ${result.status}）`)
  }
}

async function runViteLibBuild(pluginId, webSrcDir, entryFile, pkgWebDir) {
  const webRequire = createRequire(path.join(WEB_DIR, 'package.json'))
  const viteEntry = webRequire.resolve('vite')
  const vuePluginEntry = webRequire.resolve('@vitejs/plugin-vue')

  // 从 web/node_modules 解析 Vite / plugin-vue：脚本位于 tools/，不能靠向上查找 node_modules。
  const viteModule = await import(pathToFileURL(viteEntry).href)
  const vuePluginModule = await import(pathToFileURL(vuePluginEntry).href)
  const build = viteModule.build
  const vue = vuePluginModule.default ?? vuePluginModule

  if (typeof build !== 'function') {
    throw new Error(`${pluginId}: 从 web/node_modules 解析到的 vite 不导出 build()`)
  }
  if (typeof vue !== 'function') {
    throw new Error(`${pluginId}: 从 web/node_modules 解析到的 @vitejs/plugin-vue 不是函数`)
  }

  log(`${pluginId}: vite build（lib ES，entry=${relativeToRoot(entryFile)}）`)
  await build({
    configFile: false,
    root: webSrcDir,
    logLevel: 'warn',
    plugins: [vue()],
    resolve: {
      alias: {
        '@': webSrcDir,
        '@shared': SHARED_WEB_DIR,
        // 插件专属 npm 依赖（如 apphub-notes 的 marked）也要从 web/node_modules 解析：
        // 插件 web-src 在 plugins/<id>/ 下，向上找不到 web/node_modules，必须显式别名到真实入口。
        marked: webRequire.resolve('marked'),
      },
      dedupe: ['vue', 'element-plus'],
    },
    build: {
      outDir: pkgWebDir,
      emptyOutDir: true,
      cssCodeSplit: false,
      sourcemap: false,
      lib: {
        entry: entryFile,
        // root 是插件 web-src（没有 package.json#name），Vite 6 必须显式给 CSS 文件名，
        // 否则会在 css-post 阶段报 “Name in package.json is required ...”。
        cssFileName: 'style',
        formats: ['es'],
        fileName: () => 'index.mjs',
      },
      rollupOptions: {
        // 这三个裸导入由宿主 import map 接管；构建产物里只保留 import 语句，不打包运行时。
        external: ['vue', 'element-plus', '@apphub/sdk'],
      },
    },
  })
}

function syncBuiltWebToPlugin(pluginId, pkgWebDir, pluginWebDir) {
  // 计划约定插件目录下的 web/ 也是构建输出（被 .gitignore 忽略），构建后同步一份方便排查与后端 dev 托管。
  if (path.resolve(pkgWebDir) === path.resolve(pluginWebDir)) return
  fs.rmSync(pluginWebDir, { recursive: true, force: true })
  fs.mkdirSync(path.dirname(pluginWebDir), { recursive: true })
  fs.cpSync(pkgWebDir, pluginWebDir, { recursive: true })
}

function verifyWebEntry(pluginId, pkgDir, manifest) {
  const webEntry = manifest.entries?.web
  if (webEntry === undefined) return
  const normalized = String(webEntry).replace(/\\/g, '/')
  const parts = normalized.split('/')
  if (
    !normalized ||
    normalized.startsWith('/') ||
    parts.includes('..') ||
    !normalized.startsWith('web/')
  ) {
    throw new Error(`${pluginId}: manifest.entries.web 必须位于 web/ 子树内：${webEntry}`)
  }
  const pkgRoot = path.resolve(pkgDir)
  const target = path.resolve(pkgDir, normalized)
  if (!target.startsWith(pkgRoot + path.sep)) {
    throw new Error(`${pluginId}: manifest.entries.web 越出插件包：${webEntry}`)
  }
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
    throw new Error(`${pluginId}: manifest.entries.web 指向的构建产物不存在：${normalized}`)
  }
}

async function buildPlugin(pluginId) {
  const { pluginDir, manifest } = readManifest(pluginId)
  const version = manifest.version
  const pkgDirName = `${pluginId}@${version}`
  const pkgDir = path.resolve(PACKAGES_DIR, pkgDirName)
  const packagesRoot = path.resolve(PACKAGES_DIR)
  if (!pkgDir.startsWith(packagesRoot + path.sep)) {
    throw new Error(`${pluginId}: 包输出目录越出 packages/：${pkgDir}`)
  }

  const zipPath = path.join(PACKAGES_DIR, `${pluginId}-${version}.zip`)
  fs.mkdirSync(PACKAGES_DIR, { recursive: true })
  // 每次重新构建都从干净目录开始，避免上一次构建残留旧文件造成假成功。
  fs.rmSync(pkgDir, { recursive: true, force: true })
  fs.rmSync(zipPath, { force: true })
  fs.mkdirSync(pkgDir, { recursive: true })

  const webSrcDir = path.join(pluginDir, 'web-src')
  const pluginWebDir = path.join(pluginDir, 'web')
  const pkgWebDir = path.join(pkgDir, 'web')
  let webMode = 'none'

  if (fs.existsSync(webSrcDir) && fs.statSync(webSrcDir).isDirectory()) {
    const tsconfigPath = path.join(webSrcDir, 'tsconfig.json')
    if (!fs.existsSync(tsconfigPath)) {
      throw new Error(`${pluginId}: 存在 web-src/ 但缺少 web-src/tsconfig.json`)
    }
    runVueTsc(pluginId, tsconfigPath)

    const entryTs = path.join(webSrcDir, 'entry.ts')
    const indexTs = path.join(webSrcDir, 'index.ts')
    let entryFile = null
    if (fs.existsSync(entryTs)) {
      entryFile = entryTs
    } else if (fs.existsSync(indexTs)) {
      entryFile = indexTs
    }
    if (!entryFile) {
      throw new Error(`${pluginId}: web-src/ 下既没有 entry.ts 也没有 index.ts`)
    }

    await runViteLibBuild(pluginId, webSrcDir, entryFile, pkgWebDir)
    if (!fs.existsSync(path.join(pkgWebDir, 'index.mjs'))) {
      throw new Error(`${pluginId}: Vite 构建未产出 web/index.mjs`)
    }
    syncBuiltWebToPlugin(pluginId, pkgWebDir, pluginWebDir)
    webMode = 'built'
  } else if (fs.existsSync(path.join(pluginWebDir, 'index.mjs'))) {
    // 已有手写/预构建 web 产物的插件：原样复制，不再跑 Vite。
    fs.mkdirSync(pkgDir, { recursive: true })
    fs.cpSync(pluginWebDir, pkgWebDir, { recursive: true })
    webMode = 'copied'
  }

  let pyCopied = false
  const pySrcDir = path.join(pluginDir, 'py')
  if (fs.existsSync(pySrcDir) && fs.statSync(pySrcDir).isDirectory()) {
    copyPythonTree(pySrcDir, path.join(pkgDir, 'py'))
    pyCopied = true
  }

  // 标准包 manifest：去掉仅用于源目录/开发期的 format 字段，其余字段原样保留。
  const standardManifest = { ...manifest }
  delete standardManifest.format
  fs.writeFileSync(
    path.join(pkgDir, 'manifest.json'),
    `${JSON.stringify(standardManifest, null, 2)}\n`,
    'utf8',
  )

  verifyWebEntry(pluginId, pkgDir, manifest)

  const pythonBin = resolvePython()
  log(`${pluginId}: pack_plugin_zip.py -> ${relativeToRoot(zipPath)}`)
  const zipResult = spawnSync(
    pythonBin,
    [PACK_SCRIPT, '--src', pkgDir, '--out', zipPath],
    { cwd: ROOT, stdio: 'inherit' },
  )
  if (zipResult.error) {
    throw new Error(`${pluginId}: 无法调用 Python 打包：${zipResult.error.message}`)
  }
  if (zipResult.status !== 0) {
    throw new Error(`${pluginId}: pack_plugin_zip.py 失败（exit ${zipResult.status}）`)
  }
  if (!fs.existsSync(zipPath)) {
    throw new Error(`${pluginId}: 未生成 zip：${relativeToRoot(zipPath)}`)
  }

  return {
    id: pluginId,
    version,
    webMode,
    pyCopied,
    pkgDir,
    zipPath,
  }
}

async function main() {
  let only
  try {
    only = parseArgs(process.argv.slice(2)).only
  } catch (error) {
    fail(error.message)
    return 2
  }

  let targets
  try {
    targets = discoverPlugins(only)
  } catch (error) {
    fail(error.message)
    return 2
  }

  if (targets.length === 0) {
    log('没有可构建的插件（fixture-demo 默认跳过；可用 --only fixture-demo 显式构建）')
    return 0
  }

  const successes = []
  const failures = []
  for (const pluginId of targets) {
    const started = Date.now()
    log(`开始构建 ${pluginId}`)
    try {
      const summary = await buildPlugin(pluginId)
      successes.push(summary)
      log(
        `完成 ${pluginId}：web=${summary.webMode}，py=${summary.pyCopied ? '已复制' : '无'}，` +
          `包=${relativeToRoot(summary.pkgDir)}，zip=${relativeToRoot(summary.zipPath)}（${Date.now() - started} ms）`,
      )
    } catch (error) {
      failures.push({ id: pluginId, message: error?.message || String(error) })
      fail(`失败 ${pluginId}：${error?.stack || error?.message || String(error)}`)
    }
  }

  console.log('\n========== 插件构建结果 ==========')
  for (const item of successes) {
    console.log(
      `[OK] ${item.id}@${item.version} | web=${item.webMode} | py=${item.pyCopied ? 'yes' : 'no'} | ` +
        `${relativeToRoot(item.pkgDir)} | ${relativeToRoot(item.zipPath)}`,
    )
  }
  for (const item of failures) {
    console.log(`[FAILED] ${item.id} | ${item.message}`)
  }
  console.log(`共 ${targets.length} 个插件：成功 ${successes.length}，失败 ${failures.length}`)

  return failures.length > 0 ? 1 : 0
}

main()
  .then((code) => {
    process.exitCode = code
  })
  .catch((error) => {
    fail(error?.stack || error?.message || String(error))
    process.exitCode = 1
  })
