import axios from 'axios'
import type { LoginRequest, LoginResponse } from '@/types/auth'
import type { ApiResponse } from '@/types/common'

export const apiOptions = {
  baseURL: import.meta.env.VITE_API_BASE_URL || '/v1',
  timeout: 30000,
}

const auth = axios.create(apiOptions)
const allowGuest = import.meta.env.VITE_AUTH_MODE !== 'login'
export const demoUserId = import.meta.env.DEV && import.meta.env.VITE_DEMO_USER_ID
export const diagnosisMock = import.meta.env.DEV && import.meta.env.VITE_DIAGNOSIS_MOCK === '1'

export let tokenVersion = 0
let recoveryPromise: Promise<void> | null = null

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

async function recover() {
  const refresh = localStorage.getItem('refresh_token')
  const marker = localStorage.getItem('auth_is_guest')
  // 老版本没有游客标记的已有账号按正式账号保护，失效后保留正式账号标记。
  const registered = marker === '0' || (marker !== '1' && !!(refresh || localStorage.getItem('token')))
  if (refresh) {
    try {
      saveSession(await authenticate('/auth/refresh', { refresh_token: refresh }))
      return
    } catch (error) {
      if (!axios.isAxiosError(error) || error.response?.status !== 401) throw error
      if (registered) localStorage.setItem('auth_is_guest', '0')
      localStorage.removeItem('token')
      localStorage.removeItem('refresh_token')
    }
  }
  if (registered || !allowGuest) throw new Error('请重新登录后继续使用持仓诊断')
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

export function recoverSession(): Promise<void> {
  if (diagnosisMock || demoUserId) return Promise.resolve()
  recoveryPromise ??= recover().finally(() => { recoveryPromise = null })
  return recoveryPromise
}

export async function ensureSession(): Promise<boolean> {
  if (!localStorage.getItem('token')) await recoverSession()
  return true
}
