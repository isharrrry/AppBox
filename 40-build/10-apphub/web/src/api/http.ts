import { reactive } from 'vue'

/**
 * 同源 HTTP 传输层（本前端接 apphub 后端的第一层）。
 *
 * 契约来自 `src/apphub/adapters/http_api.py`：
 * - 所有响应都是 `{code, message, data, trace_id}`，业务失败仍是 HTTP 200，靠 code 区分；
 * - 所以「HTTP 通了」不等于「请求成功」，解包必须看 code，不能看 status。
 *
 * 三类异常分开抛，因为界面要给出三种完全不同的反馈：
 * - `ApiError`：后端答了但业务拒绝（端口冲突 6006、已在运行 6003 等），
 *   message 是给人看的，屏幕原样 toast；
 * - `TimeoutError`：8 秒到了我们自己 abort 的，**不是**后端不可达——起停可能已经在后端完成，
 *   只是回包没赶回来。所以它不点亮「后端未连接」横幅，也不提示去查后端进程；
 * - `OfflineError`：压根没连上（后端没起、代理没配），
 *   这时整屏应切到「后端未连接」，而不是把每个条目都标成失败。
 */

/** 同源部署时留空：开发期由 vite 代理 /api 到 5100，生产由后端托管页面。 */
export const API_BASE = String(import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '')

/** 起停一个进程、扫一遍端口都可能慢，8 秒是本机开发场景下的容忍上限。 */
export const DEFAULT_TIMEOUT_MS = 8000

/** 访问令牌的本地存储键：与主题键分开，清主题不该把登录态一起清掉。 */
export const TOKEN_STORAGE_KEY = 'as.apphub.token'

/** 后端「未授权」的业务码（`CODE_UNAUTHORIZED`）；值一旦发布就是契约。 */
export const CODE_UNAUTHORIZED = 6013

/** 后端可达性由外壳统一显示：任一请求判定「后端不可达」就亮，成功一次即灭。 */
export const apiStatus = reactive({
  backendDown: false,
  // 令牌缺失或错误：整屏切到登录遮罩，轮询暂停，否则每 2 秒刷一次红条。
  unauthorized: false,
})

/** 读出当前令牌；没有就返回空串（后端据此回 6013）。 */
export function getToken(): string {
  if (typeof localStorage === 'undefined') return ''
  return localStorage.getItem(TOKEN_STORAGE_KEY) ?? ''
}

export function setToken(token: string): void {
  if (typeof localStorage === 'undefined') return
  if (token) localStorage.setItem(TOKEN_STORAGE_KEY, token)
  else localStorage.removeItem(TOKEN_STORAGE_KEY)
  apiStatus.unauthorized = false
}

export interface Envelope<T> {
  code: number
  message: string
  data: T
  trace_id?: string
}

export class ApiError extends Error {
  readonly code: number
  readonly http: number

  constructor(code: number, message: string, http: number) {
    super(message)
    this.name = 'ApiError'
    this.code = code
    this.http = http
  }
}

/**
 * 请求超时（AbortError）：请求发出去了、我们等不住了，后端可能已经做完。
 *
 * 与 `OfflineError` 的关键区别：这条**不**说明后端不可达，界面只提示「可能已完成」，
 * 由用户刷新一眼核对，而不是亮起「后端未连接」把人引去查进程。
 */
export class TimeoutError extends Error {
  constructor(message = '请求超时（动作可能已在后端完成）') {
    super(message)
    this.name = 'TimeoutError'
  }
}

export class OfflineError extends Error {
  constructor(message = '后端未连接') {
    super(message)
    this.name = 'OfflineError'
  }
}

/**
 * 未授权（后端设了访问令牌，本次请求没带或带错）。
 *
 * 与 `ApiError` 分开是因为处置完全不同：别的业务错误只 toast 一次，
 * 这条要整屏切登录、并停掉轮询——继续轮询只会每 2 秒再撞一次门。
 */
export class UnauthorizedError extends ApiError {
  constructor(message = '未授权：缺少或错误的访问令牌') {
    super(CODE_UNAUTHORIZED, message, 200)
    this.name = 'UnauthorizedError'
  }
}

/** 把相对 API 基址拼成可 fetch 的地址；绝对基址（跨域联调）原样保留。 */
export function toUrl(path: string): string {
  return API_BASE ? `${API_BASE}${path}` : path
}

export interface RequestOptions {
  /**
   * `PUT` 只给资源上报配置用（`PUT /api/resource/config` 是「只改给了的字段」语义）；
   * `PATCH` 用于应用条目改名/改分类等局部更新。
   */
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  timeoutMs?: number
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, timeoutMs = DEFAULT_TIMEOUT_MS } = options
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  const headers: Record<string, string> = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  // 令牌随每个请求带上：后端设了令牌时，这一行是唯一能过门的东西。
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token

  let response: Response
  try {
    response = await fetch(toUrl(path), {
      method,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
      headers,
    })
  } catch {
    // 超时是我们自己 abort 的（AbortError）：后端可能已经把动作做完、只是回包没赶上。
    // 这里不置 backendDown —— 一次超时不能把整屏说成「后端未连接」。
    if (controller.signal.aborted) throw new TimeoutError()
    // 其余都算真不可达：DNS 失败、连接被拒、代理没起。能重试的只有「后端起来」。
    apiStatus.backendDown = true
    throw new OfflineError('后端未连接')
  } finally {
    clearTimeout(timer)
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    // 答不出 JSON 等价于「对面不是这个后端」（例如代理返回的 502/404 页面）。
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是 JSON（HTTP ${response.status}），对面不是 apphub 后端`)
  }

  if (!payload || typeof payload !== 'object' || !('code' in payload)) {
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是统一信封（HTTP ${response.status}）`)
  }

  const envelope = payload as Envelope<T>
  apiStatus.backendDown = false
  if (envelope.code === CODE_UNAUTHORIZED) {
    // 不清令牌：可能是用户刚在别处改的令牌，清掉会让人以为「进去过」。
    // 只把整屏切到登录，由用户自己重新输入。
    apiStatus.unauthorized = true
    throw new UnauthorizedError(envelope.message || '未授权')
  }
  if (envelope.code !== 0) {
    throw new ApiError(envelope.code ?? -1, envelope.message || `HTTP ${response.status}`, response.status)
  }
  apiStatus.unauthorized = false
  return envelope.data
}

/** 统一的错误文案：屏幕只管 toast，不必各自写 instanceof 分支。 */
export function describeError(error: unknown): string {
  if (error instanceof UnauthorizedError) return '未授权：请填写访问令牌'
  if (error instanceof ApiError) return `${error.message}（${error.code}）`
  // 超时自带「可能已在后端完成」的说明，不能再拼「确认后端已启动」——那会把人引向错误方向。
  if (error instanceof TimeoutError) return error.message
  if (error instanceof OfflineError) return `${error.message}：确认后端已在 127.0.0.1:5100 启动`
  return error instanceof Error ? error.message : '未预期的错误'
}

/** 上传（multipart）的默认超时：几十 MB 的安装包，8 秒不够。 */
export const UPLOAD_TIMEOUT_MS = 60_000

/**
 * multipart 上传。与 `request` 共用同一套信封解包与三类异常语义，
 * 唯一区别是 body 交给浏览器自己编码（不能手写 Content-Type，否则 boundary 会丢）。
 */
export async function uploadForm<T>(path: string, form: FormData, timeoutMs = UPLOAD_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  const headers: Record<string, string> = {}
  const token = getToken()
  if (token) headers['X-AppHub-Token'] = token

  let response: Response
  try {
    response = await fetch(toUrl(path), {
      method: 'POST',
      body: form,
      signal: controller.signal,
      headers,
    })
  } catch {
    if (controller.signal.aborted) throw new TimeoutError()
    apiStatus.backendDown = true
    throw new OfflineError('后端未连接')
  } finally {
    clearTimeout(timer)
  }

  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是 JSON（HTTP ${response.status}），对面不是 apphub 后端`)
  }
  if (!payload || typeof payload !== 'object' || !('code' in payload)) {
    apiStatus.backendDown = true
    throw new OfflineError(`响应不是统一信封（HTTP ${response.status}）`)
  }
  const envelope = payload as Envelope<T>
  apiStatus.backendDown = false
  if (envelope.code === CODE_UNAUTHORIZED) {
    apiStatus.unauthorized = true
    throw new UnauthorizedError(envelope.message || '未授权')
  }
  if (envelope.code !== 0) {
    throw new ApiError(envelope.code ?? -1, envelope.message || `HTTP ${response.status}`, response.status)
  }
  apiStatus.unauthorized = false
  return envelope.data
}
