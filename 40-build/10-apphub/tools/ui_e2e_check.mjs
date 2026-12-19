// 无头浏览器端到端验收（Task 7.3 / E1/E3 的界面侧实证）。
//
// 用法（工作目录 apphub 根，先 `node tools/build_plugins.mjs` 与 `cd web && npm run build`）：
//   node tools/ui_e2e_check.mjs                 # 自动起临时后端，依次跑 full（6 插件）与 bare（空架子）
//   node tools/ui_e2e_check.mjs --url http://127.0.0.1:5110 --mode full
//
// 原理：零依赖最小 CDP 客户端，驱动本机 Edge/Chrome 无头实例：
// - 记录实际发出的静态资源 URL，断言「未进入页面时不请求该插件 ESM，进入后才请求」；
// - 断言 8 个设置 Tab、6 个插件设置组件、插件管理、主题三档切换与 bare 欢迎页；
// - 全程收集 console error / 未捕获异常 / >=400 响应，任一失败退出码非 0。
// 截图输出在 `.tmp/ui_shots/`（gitignore），供人工目测视觉回归。
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const APP_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const args = process.argv.slice(2)
function arg(name, fallback = '') {
  const at = args.indexOf(`--${name}`)
  return at >= 0 && args[at + 1] ? args[at + 1] : fallback
}
const EDGE_CANDIDATES = [
  process.env.BROWSER,
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
].filter(Boolean)
const EDGE = EDGE_CANDIDATES.find((p) => fs.existsSync(p))
if (!EDGE) {
  console.error('未找到 Edge/Chrome，可用环境变量 BROWSER 指定')
  process.exit(2)
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function waitHttp(url, timeoutMs = 20000) {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    try {
      const res = await fetch(url)
      if (res.ok) return true
    } catch {
      /* retry */
    }
    await sleep(200)
  }
  return false
}

function prepareDir(mode, port) {
  // 每次用独立临时目录：Windows 上旧后端/浏览器句柄尚未释放时不会互相抢目录。
  const base = path.join(APP_ROOT, '.tmp', `ui-${mode}-${Date.now()}`)
  fs.mkdirSync(path.join(base, 'config'), { recursive: true })
  fs.mkdirSync(path.join(base, 'data'), { recursive: true })
  if (mode === 'full') {
    for (const name of ['services.yaml', 'services.local.yaml']) {
      const src = path.join(APP_ROOT, 'config', name)
      if (fs.existsSync(src)) fs.copyFileSync(src, path.join(base, 'config', name))
    }
  }
  // 把已构建的 packages/ 摊到临时目录旁，让壳 seed/一键安装能发现
  const packages = path.join(APP_ROOT, 'packages')
  if (!fs.existsSync(packages)) throw new Error('缺少 packages/：请先运行 node tools/build_plugins.mjs')
  fs.mkdirSync(path.join(base, 'packages'), { recursive: true })
  for (const entry of fs.readdirSync(packages)) {
    if (!entry.includes('@')) continue
    fs.cpSync(path.join(packages, entry), path.join(base, 'packages', entry), {
      recursive: true,
      filter: (src) => !src.includes('__pycache__'),
    })
  }
  return base
}

function startBackend(mode, port, base) {
  const venvRoots = [APP_ROOT, path.resolve(APP_ROOT, '..', '..')]
  let python = ''
  for (const base of venvRoots) {
    const candidate =
      process.platform === 'win32'
        ? path.join(base, '.venv', 'Scripts', 'python.exe')
        : path.join(base, '.venv', 'bin', 'python')
    if (fs.existsSync(candidate)) {
      python = candidate
      break
    }
  }
  const child = spawn(python === '' || !fs.existsSync(python) ? 'python' : python, ['-m', 'apphub.host.main'], {
    cwd: APP_ROOT,
    env: {
      ...process.env,
      APPHUB_PROFILE: mode === 'full' ? 'standard' : 'bare',
      APPHUB_CONFIG: path.join(base, 'config', 'services.yaml'),
      APPHUB_PORT: String(port),
      APPHUB_HOST: '127.0.0.1',
      APPHUB_WATCHDOG: '0',
      APPHUB_LOG_DIR: path.join(base, 'logs'),
      APPHUB_MCP: '',
    },
    stdio: 'ignore',
  })
  return child
}

async function runBrowser(mode, baseUrl, cdpPort) {
  const out = path.join(APP_ROOT, '.tmp', 'ui_shots')
  fs.mkdirSync(out, { recursive: true })
  const profile = path.join(APP_ROOT, '.tmp', `edge-e2e-${mode}-${Date.now()}`)
  const edge = spawn(
    EDGE,
    [
      '--headless=new',
      '--disable-gpu',
      '--no-sandbox',
      '--no-first-run',
      '--disable-extensions',
      '--window-size=1440,960',
      `--remote-debugging-port=${cdpPort}`,
      `--user-data-dir=${profile}`,
      'about:blank',
    ],
    { stdio: 'ignore' },
  )
  let cdp
  try {
    if (!(await waitHttp(`http://127.0.0.1:${cdpPort}/json/version`, 15000))) throw new Error('Edge CDP 未就绪')
    const created = await (await fetch(`http://127.0.0.1:${cdpPort}/json/new?about:blank`, { method: 'PUT' })).json()
    cdp = await connectCdp(created.webSocketDebuggerUrl)
    const { send, on, evaluate, waitFor, shot, clickSel, textOf, requests, errors } = cdp
    on('Runtime.consoleAPICalled', (p) => {
      if (p.type === 'error') errors.console.push((p.args || []).map((a) => a.value ?? a.description ?? '').join(' '))
    })
    on('Runtime.exceptionThrown', (p) => errors.exceptions.push(p.exceptionDetails?.exception?.description || p.exceptionDetails?.text || 'exception'))
    on('Network.requestWillBeSent', (p) => requests.add(p.request.url))
    on('Network.responseReceived', (p) => {
      if (p.response.status >= 400) errors.http.push(`${p.response.status} ${p.response.url}`)
    })
    await send('Page.enable')
    await send('Runtime.enable')
    await send('Network.enable')
    await send('Page.navigate', { url: `${baseUrl}/` })
    await sleep(2600)

    const checks = []
    const mark = (name, ok, detail = '') => {
      checks.push({ name, ok: Boolean(ok), detail })
      console.log(`${ok ? 'PASS' : 'FAIL'} [${mode}] ${name}${detail ? ' :: ' + detail : ''}`)
    }

    if (mode === 'bare') {
      const body = await textOf('body')
      mark('通用架子欢迎页', /通用架子|尚未安装/.test(body), body.slice(0, 80))
      await shot('bare_welcome.png')
      await evaluate(`location.hash = '#/settings'`)
      await waitFor(`document.querySelectorAll('.settings-tab').length > 0`, 8000)
      const tabs = await evaluate(`[...document.querySelectorAll('.settings-tab')].map(e => e.textContent.trim())`)
      mark('设置仅 2 个固定 Tab', Array.isArray(tabs) && tabs.length === 2, JSON.stringify(tabs))
      await shot('bare_settings.png')
    } else {
      const home = await evaluate(`({
        pageTitle: (document.querySelector('.page-title') || {}).textContent || '',
        tabs: [...document.querySelectorAll('.asl-tab-title')].map(e => e.textContent.trim()),
        rows: document.querySelectorAll('.svc-row').length,
        themeBtn: Boolean(document.querySelector('.topbar-theme')),
        pill: (document.querySelector('.topbar-status .pill') || {}).textContent || '',
      })`)
      mark('服务插件认领首页并渲染条目', /服务/.test(home.pageTitle) && home.rows > 0, `rows=${home.rows}`)
      mark(
        '导航顺序与仓库未解锁隐藏',
        JSON.stringify(home.tabs) === JSON.stringify(['服务', '应用', '进程', '事件', '资源', '笔记', '设置']),
        JSON.stringify(home.tabs),
      )
      mark('顶栏槽位挂载（状态药丸 + 主题按钮）', home.themeBtn && Boolean(home.pill), home.pill)
      await shot('home_light.png')
      const bootAssets = [...requests].filter((u) => u.includes('/plugin-assets/'))
      const unvisited = ['apphub-notes@', 'apphub-resource@', 'apphub-apps@', 'apphub-events@']
      mark('首屏未预加载未访问插件 ESM', bootAssets.every((u) => !unvisited.some((m) => u.includes(m))), bootAssets.length + ' assets')

      await clickSel('.topbar-theme')
      await sleep(500)
      const t1 = await evaluate(`({ ds: document.documentElement.dataset.theme, ls: localStorage.getItem('as.apphub.theme') })`)
      await clickSel('.topbar-theme')
      await sleep(500)
      const t2 = await evaluate(`({ ds: document.documentElement.dataset.theme, ls: localStorage.getItem('as.apphub.theme') })`)
      await shot('home_dark.png')
      mark('主题三档切换生效', t1.ls === 'light' && t1.ds === 'light' && t2.ls === 'dark' && t2.ds === 'dark')
      await clickSel('.topbar-theme')

      const routes = [
        ['#/notes', '笔记', 'apphub-notes@', 'notes.png'],
        ['#/resource', '资源', 'apphub-resource@', 'resource.png'],
        ['#/events', '事件', 'apphub-events@', 'events.png'],
        ['#/apps', '应用', 'apphub-apps@', 'apps.png'],
        ['#/ports', '进程', '', 'ports.png'],
        ['#/repositories', '仓库', '', 'repositories.png'],
      ]
      for (const [hash, title, marker, shotName] of routes) {
        await evaluate(`location.hash = ${JSON.stringify(hash)}`)
        const ok = await waitFor(`(document.querySelector('.page-title') || {}).textContent?.includes(${JSON.stringify(title)})`, 9000)
        // 资源页首帧是 loading，等探针/配置加载出仪表后再截图，避免验收图看起来像空态。
        if (hash === '#/resource') {
          await waitFor(`Boolean(document.querySelector('.res-gauges'))`, 9000)
        }
        await sleep(300)
        mark(`路由 ${hash} 渲染「${title}」`, ok)
        await shot(shotName)
        if (marker) {
          mark(`首次进入 ${hash} 才请求 ${marker}`, [...requests].some((u) => u.includes('/plugin-assets/') && u.includes(marker)))
        }
      }

      await evaluate(`location.hash = '#/settings'`)
      await waitFor(`document.querySelectorAll('.settings-tab').length >= 8`, 9000)
      const tabs = await evaluate(`[...document.querySelectorAll('.settings-tab')].map(e => e.dataset.settingsTab)`)
      mark('设置页 8 个顶层 Tab', tabs.length === 8 && tabs[0] === 'general' && tabs[1] === 'plugin-manager', tabs.join(','))
      await shot('settings_general.png')
      await clickSel('[data-settings-tab="plugin-manager"]')
      await waitFor(`document.querySelector('[data-tab-panel="plugin-manager"]')?.innerText.includes('apphub-services')`, 8000)
      const manager = await textOf('[data-tab-panel="plugin-manager"]')
      mark('插件管理列出 6 个官方插件', ['apphub-services', 'apphub-events', 'apphub-resource', 'apphub-notes', 'apphub-apps', 'apphub-theme'].every((id) => manager.includes(id)))
      await shot('settings_plugin_manager.png')
      const pluginTabs = [
        ['apphub-theme', ['应用标题']],
        ['apphub-services', ['端口来源标签']],
        ['apphub-events', ['缓冲条数']],
        ['apphub-resource', ['上报']],
        ['apphub-notes', ['附件上限']],
        ['apphub-apps', ['资源源']],
      ]
      for (const [tabId, keywords] of pluginTabs) {
        await clickSel(`[data-settings-tab="${tabId}"]`)
        const ok = await waitFor(
          `(() => { const el = document.querySelector('[data-tab-panel="${tabId}"]'); return el && ${JSON.stringify(keywords)}.some(k => el.innerText.includes(k)) })()`,
          9000,
        )
        mark(`插件设置 Tab ${tabId} 加载`, ok)
        await shot(`settings_${tabId}.png`)
      }
    }
    mark('浏览器 console 无错误', errors.console.length === 0, errors.console.slice(0, 2).join(' | '))
    mark('无未捕获 JS 异常', errors.exceptions.length === 0, errors.exceptions.slice(0, 2).join(' | '))
    mark('无 >=400 响应', errors.http.length === 0, errors.http.slice(0, 2).join(' | '))
    const failed = checks.filter((c) => !c.ok)
    console.log(`[${mode}] ${failed.length ? `FAILED ${failed.length}` : 'ALL PASS'} (${checks.length} checks)`)
    return failed.length === 0
  } finally {
    try {
      cdp?.close()
    } catch {
      /* ignore */
    }
    edge.kill()
    try {
      fs.rmSync(profile, { recursive: true, force: true })
    } catch {
      // Windows 上无头浏览器退出后句柄可能短暂占用 profile 目录：留给 .tmp 后续清理
    }
  }
}

async function connectCdp(wsUrl) {
  const ws = new WebSocket(wsUrl)
  await new Promise((resolve, reject) => {
    ws.addEventListener('open', () => resolve())
    ws.addEventListener('error', () => reject(new Error('CDP WebSocket 连接失败')))
  })
  let seq = 0
  const pending = new Map()
  const handlers = new Map()
  const requests = new Set()
  const errors = { console: [], exceptions: [], http: [] }
  ws.addEventListener('message', (event) => {
    const msg = JSON.parse(String(event.data))
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id)
      pending.delete(msg.id)
      if (msg.error) reject(new Error(msg.error.message))
      else resolve(msg.result)
      return
    }
    if (msg.method) for (const h of handlers.get(msg.method) || []) h(msg.params)
  })
  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = ++seq
      pending.set(id, { resolve, reject })
      ws.send(JSON.stringify({ id, method, params }))
    })
  const on = (method, handler) => {
    const list = handlers.get(method) || []
    list.push(handler)
    handlers.set(method, list)
  }
  const evaluate = async (expression) => {
    const res = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
    if (res.exceptionDetails) throw new Error(`evaluate 失败：${res.exceptionDetails.text}`)
    return res.result?.value
  }
  const waitFor = async (expression, timeoutMs = 9000) => {
    const start = Date.now()
    while (Date.now() - start < timeoutMs) {
      const ok = await evaluate(`(() => { try { return Boolean(${expression}) } catch { return false } })()`)
      if (ok) return true
      await sleep(150)
    }
    return false
  }
  const shot = async (name) => {
    const res = await send('Page.captureScreenshot', { format: 'png' })
    const dir = path.join(APP_ROOT, '.tmp', 'ui_shots')
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(path.join(dir, name), Buffer.from(res.data, 'base64'))
  }
  const clickSel = async (selector) => {
    const ok = await evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return false; el.click(); return true })()`)
    if (!ok) throw new Error(`找不到可点击元素 ${selector}`)
    await sleep(400)
  }
  const textOf = (selector) =>
    evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); return el ? (el.textContent || '').replace(/\\s+/g, ' ').trim() : '' })()`)
  return { send, on, evaluate, waitFor, shot, clickSel, textOf, requests, errors, close: () => ws.close() }
}

async function main() {
  const explicitUrl = arg('url')
  const explicitMode = arg('mode')
  let ok = true
  if (explicitUrl) {
    ok = await runBrowser(explicitMode || 'full', explicitUrl, Number(arg('cdp-port', '9345')))
  } else {
    const webDist = path.join(APP_ROOT, 'src', 'apphub', 'web', 'dist', 'index.html')
    if (!fs.existsSync(webDist)) {
      throw new Error('缺少 src/apphub/web/dist：请先在 web 目录执行 npm run build')
    }
    const plans = [
      ['full', 5120, 9347],
      ['bare', 5121, 9348],
    ]
    for (const [mode, port, cdpPort] of plans) {
      const base = prepareDir(mode, port)
      const backend = startBackend(mode, port, base)
      try {
        if (!(await waitHttp(`http://127.0.0.1:${port}/api/health`, 25000))) throw new Error(`${mode} 后端未启动`)
        const passed = await runBrowser(mode, `http://127.0.0.1:${port}`, cdpPort)
        ok = ok && passed
      } finally {
        backend.kill()
        await sleep(400)
      }
    }
  }
  process.exit(ok ? 0 : 1)
}

main().catch((e) => {
  console.error('UI E2E CRASH', e)
  process.exit(2)
})
