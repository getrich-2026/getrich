import axios from 'axios'
import type { LoginRequest, LoginResponse } from '@/types/auth'
import type { ApiResponse } from '@/types/common'

export const apiOptions = {
  baseURL: import.meta.env.VITE_API_BASE_URL || '/v1',
  timeout: 30000,
}

const auth = axios.create(apiOptions)
export const allowGuest = import.meta.env.VITE_AUTH_MODE !== 'login'
export const demoUserId = import.meta.env.DEV && import.meta.env.VITE_DEMO_USER_ID
export const diagnosisMock = import.meta.env.DEV && import.meta.env.VITE_DIAGNOSIS_MOCK === '1'

const AUTH_LOCK_NAME = 'getrich:auth-recover'

export class ReauthRequiredError extends Error {
  constructor(message = '请重新登录后继续使用持仓诊断') {
    super(message)
    this.name = 'ReauthRequiredError'
  }
}

export let tokenVersion = 0
let recoveryPromise: Promise<void> | null = null
let recoveryTargetToken: string | undefined

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('storage', (event: StorageEvent) => {
    if (event.key === 'token' && event.newValue) tokenVersion++
  })
}

function hasWebLocks(): boolean {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
  return !!(locks && typeof locks.request === 'function')
}

async function withCrossTabLock<T>(fn: () => Promise<T>): Promise<T> {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined
  if (locks && typeof locks.request === 'function') {
    let entered = false
    try {
      return await locks.request(AUTH_LOCK_NAME, () => {
        entered = true
        return fn()
      })
    } catch (error) {
      // 仅在 locks.request 本身被受限上下文拒绝（尚未进入 fn）时无锁降级，不重复执行 fn。
      if (!entered) return fn()
      throw error
    }
  }
  return fn()
}

const delay = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

async function authenticate(path: string, payload?: LoginRequest | { refresh_token: string }) {
  const { data } = await auth.post<ApiResponse<LoginResponse>>(path, payload)
  if (data.code !== 0) throw new Error(data.message || '认证失败，请稍后重试')
  return data.data
}

function saveSession(data: LoginResponse) {
  localStorage.setItem('auth_is_guest', data.user.is_guest ? '1' : '0')
  localStorage.setItem('refresh_token', data.refresh_token)
  localStorage.setItem('token', data.access_token)
  tokenVersion++
}

export async function loginWithPassword(body: LoginRequest) {
  const session = await authenticate('/auth/login', body)
  saveSession(session)
  return session
}

export function rateLimitMessage(seconds: unknown) {
  const wait = Number(seconds)
  return Number.isFinite(wait) && wait > 0
    ? `请求过于频繁，请等待 ${Math.ceil(wait)} 秒后重试`
    : '请求过于频繁，请稍后重试'
}

async function createGuestLocked() {
  try {
    saveSession(await authenticate('/auth/guest'))
  } catch (error) {
    if (axios.isAxiosError(error)) {
      if (error.response?.status === 403) throw new Error('游客内测已关闭，请登录后使用持仓诊断')
      if (error.response?.status === 429) throw new Error(rateLimitMessage(error.response.headers['retry-after']))
    }
    throw error
  }
}

async function recover(failedToken?: string) {
  await withCrossTabLock(async () => {
    const initialToken = localStorage.getItem('token')
    if (initialToken && (!failedToken || initialToken !== failedToken)) {
      // 其他标签页已率先刷新或建立新会话，直接复用，避免重复续期或新建游客。
      tokenVersion++
      return
    }
    const refresh = localStorage.getItem('refresh_token')
    const marker = localStorage.getItem('auth_is_guest')
    // 老版本没有游客标记的已有账号按正式账号保护，失效后保留正式账号标记。
    const registered = marker === '0' || (marker !== '1' && !!(refresh || initialToken))
    if (refresh) {
      try {
        saveSession(await authenticate('/auth/refresh', { refresh_token: refresh }))
        return
      } catch (error) {
        if (!axios.isAxiosError(error) || error.response?.status !== 401) throw error
        // 无 Web Locks（如 HTTP 非安全上下文）时短等再做 CAS，减少并发 401 比他页 200 早到的窗口。
        if (!hasWebLocks()) await delay(80)
        const latestRefresh = localStorage.getItem('refresh_token')
        const latestToken = localStorage.getItem('token')
        if (latestRefresh && latestRefresh !== refresh && latestToken) {
          tokenVersion++
          return
        }
        if (registered) localStorage.setItem('auth_is_guest', '0')
        if (localStorage.getItem('token') === initialToken) localStorage.removeItem('token')
        if (localStorage.getItem('refresh_token') === refresh) localStorage.removeItem('refresh_token')
      }
    } else if (registered && failedToken && initialToken === failedToken) {
      // 老版仅存过期 token（无 refresh_token）遇 401：落盘正式账号标记并清理失效 token，
      // 刷新页面时可立即由顶部错误条承接，而不是静默放行直到点按钮再报错。
      localStorage.setItem('auth_is_guest', '0')
      localStorage.removeItem('token')
      tokenVersion++
    }
    if (registered || !allowGuest) throw new ReauthRequiredError()
    const currentToken = localStorage.getItem('token')
    if (currentToken && currentToken !== failedToken) {
      tokenVersion++
      return
    }
    await createGuestLocked()
  })
}

export async function recoverSession(failedToken?: string): Promise<void> {
  if (diagnosisMock || demoUserId) return
  if (recoveryPromise) {
    if (recoveryTargetToken === failedToken) {
      await recoveryPromise
      return
    }
    await recoveryPromise.catch(() => {})
    const latestToken = localStorage.getItem('token')
    if (latestToken && (!failedToken || latestToken !== failedToken)) return
  }
  recoveryTargetToken = failedToken
  const pending = recover(failedToken).finally(() => {
    if (recoveryPromise === pending) {
      recoveryPromise = null
      recoveryTargetToken = undefined
    }
  })
  recoveryPromise = pending
  await pending
}

/** 用户显式退出旧版/正式账号，改用内测游客身份继续（不静默自动触发）。 */
export async function switchToGuestSession(): Promise<void> {
  if (diagnosisMock || demoUserId) return
  if (!allowGuest) throw new Error('游客内测已关闭，请登录后使用持仓诊断')
  if (recoveryPromise) await recoveryPromise.catch(() => {})
  recoveryTargetToken = '__switch_guest__'
  const pending = withCrossTabLock(async () => {
    localStorage.removeItem('token')
    localStorage.removeItem('refresh_token')
    localStorage.removeItem('auth_is_guest')
    tokenVersion++
    await createGuestLocked()
  }).finally(() => {
    if (recoveryPromise === pending) {
      recoveryPromise = null
      recoveryTargetToken = undefined
    }
  })
  recoveryPromise = pending
  await pending
}

export async function ensureSession(): Promise<boolean> {
  if (!localStorage.getItem('token')) await recoverSession()
  return true
}
