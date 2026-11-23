/**
 * 后端 HTTP 客户端基础封装（参考 VideoMatrix client.ts 模式）。
 *
 * 路径契约（重要！两端任一改路径会立即 404，不会静默错位）：
 * - getBaseUrl() 返回的 baseUrl **已包含** `/api` 后缀
 * - 所有 API 模块调用 request() 时 path **不要再加** `/api/` 前缀
 *   - 正确：`request('/startup/state')` → `http://host:port/api/startup/state`
 *   - 错误：`request('/api/startup/state')` → `http://host:port/api/api/startup/state` → 404
 * - 改 baseUrl 时请同步检查所有 API 模块的 path
 */

/**
 * 获取后端 baseUrl（含 /api 后缀）。
 * 被 startup check / health 探活等共用，改路径前缀请同步所有 API 模块。
 */
export const getBaseUrl = async (): Promise<string> => {
  if (window.electronAPI) {
    const port = await window.electronAPI.getBackendPort()
    return `http://127.0.0.1:${port}/api`
  }
  return 'http://127.0.0.1:8765/api'
}

/** data 相对路径 → 可访问文件 URL（头像等经 /api/files/ 读取；中文目录逐段编码） */
export const fileUrl = async (relPath: string): Promise<string> =>
  `${await getBaseUrl()}/files/${relPath.split('/').map(encodeURIComponent).join('/')}`

/** FastAPI 422 校验错误转可读中文 */
function formatApiError(detail: unknown, fallback: string): string {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (!item || typeof item !== 'object') return null
        const error = item as { loc?: unknown[]; msg?: string }
        const field = error.loc?.at(-1)
        return field && error.msg ? `${String(field)}：${error.msg}` : error.msg
      })
      .filter((m): m is string => Boolean(m))
    if (messages.length) return messages.join('；')
  }
  return fallback
}

/** 错误分类——用于 UI 区分 toast 样式（业务红 / 鉴权红 / 限流黄 / 系统红 / 网络黄 / 校验红） */
export type ApiErrorKind = 'business' | 'validation' | 'system' | 'network' | 'auth' | 'throttle'

/** 自定义错误：携带 status + kind，便于调用方按类型分支处理（toast/重试/上报/跳登录） */
export class ApiError extends Error {
  constructor(message: string, public readonly status: number, public readonly kind: ApiErrorKind) {
    super(message)
    this.name = 'ApiError'
  }
}

/** 友好错误提示——按 status 给出中文建议。
 * path 传入便于 404 报接口名（不让 fallback 文本污染提示）。
 */
function friendlyHttpHint(status: number, path: string, fallback: string): string {
  if (status === 401 || status === 403) return `${fallback}（无权限，请重新登录）`
  if (status === 404) return `${fallback}（接口不存在：${path}）`
  if (status === 409) return `${fallback}（数据冲突，请刷新后重试）`
  if (status === 429) return `${fallback}（请求过于频繁，请稍候再试）`
  if (status >= 500) return `${fallback}（服务异常，请稍后重试）`
  return fallback
}

/** 通用请求：JSON 解析 + 错误分类
 * #111：补 method/path/status/duration 日志（dev 启用 console，prod 静默）。
 * 网络层/5xx 错误统一打 console.error 便于 DevTools 排查。
 * 错误类型：business (4xx 业务) / validation (422) / system (5xx) / network (Failed to fetch)
 *           / auth (401/403) / throttle (429)——细分 kind 让 UI 区分处理
 */
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const baseUrl = await getBaseUrl()
  const method = options?.method ?? 'GET'
  const start = performance.now()
  let res: Response
  try {
    res = await fetch(`${baseUrl}${path}`, {
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
      ...options,
    })
  } catch (e) {
    // 网络层失败（ECONNREFUSED / Failed to fetch / CSP 拦截等）
    console.error(`[API] ${method} ${path} 网络异常:`, e)
    throw new ApiError('后端无响应，请检查服务是否启动', 0, 'network')
  }
  const duration = (performance.now() - start).toFixed(1)
  if (!res.ok) {
    const raw = await res.text()
    let body: Record<string, unknown> | null = null
    try {
      const parsed = JSON.parse(raw)
      // #publish-contract：错误响应两种形态兼容：
      // - 新：ApiResp 信封 {code: 4xx/5xx, message: "...", data: null|{errors:[...]}}
      // - 旧：FastAPI HTTPException {detail: "..."}（路由层手动 raise）
      // 优先取 message（业务提示），fallback 到 detail（旧契约）。
      body = parsed
    } catch {
      // 非 JSON 响应（如后端 panic 时返回 HTML），保留原文便于排查
      console.warn(`[API] ${method} ${path} 响应非 JSON status=${res.status}: ${raw.slice(0, 200)}`)
    }
    // 422 Pydantic 校验错误：message 是统一文案"参数校验失败"，字段级信息在 data.errors
    // （[ApiResp] 形态）；旧的 HTTPException 形态字段级在 detail 数组
    const dataObj = body?.data as Record<string, unknown> | null | undefined
    const pydanticErrors = dataObj?.errors
    const fieldMsg = Array.isArray(pydanticErrors)
      ? formatApiError(pydanticErrors, '')
      : ''
    const errorMsg = fieldMsg
      || (body?.message as string)
      || (body?.detail as string)
      || raw.slice(0, 200)
    console.error(`[API] ${method} ${path} ${res.status} ${duration}ms:`, errorMsg)
    // 错误分类：401/403 → auth（应跳登录）；429 → throttle（应静默重试）；422 → validation；5xx → system；其他 4xx → business
    // 优先用后端 ApiResp.code（如果有），否则按 HTTP status 推断
    const backendCode = typeof body?.code === 'number' ? body.code : res.status
    const kind: ApiErrorKind =
      res.status === 401 || res.status === 403 ? 'auth'
      : res.status === 429 ? 'throttle'
      : res.status === 422 || backendCode === 422 ? 'validation'
      : res.status >= 500 || backendCode >= 500 ? 'system'
      : 'business'
    throw new ApiError(friendlyHttpHint(res.status, path, errorMsg), res.status, kind)
  }
  // dev 调试：成功请求打 console.log 便于 trace API 流程（prod 不打以免污染）
  if (import.meta.env.DEV) {
    console.log(`[API] ${method} ${path} ${res.status} ${duration}ms`)
  }
  return res.json()
}

/** 分页结果类型（后端 PageResult 结构） */
export interface PageResult<T = Record<string, unknown>> {
  total: number
  page: number
  page_size: number
  list: T[]
}

/** 统一响应信封（发布中心成功响应包此结构；code=0 成功，data 为业务数据） */
export interface ApiResp<T = unknown> {
  code: number
  message: string
  data: T | null
}

/**
 * 拆信封请求：request() 返回完整 ApiResp，本方法只取 data。
 * 用于「定位」这类直接读业务字段的按钮——曾因漏写 .data 导致 exists 恒为 undefined，
 * 文件明明存在却永远提示「文件不存在」。新代码读业务字段请统一用本方法。
 */
export async function requestData<T>(path: string, options?: RequestInit): Promise<T> {
  const resp = await request<ApiResp<T>>(path, options)
  if (resp?.data == null) {
    throw new ApiError('接口未返回数据', 200, 'business')
  }
  return resp.data
}
