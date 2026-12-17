import axios, { type AxiosRequestConfig } from 'axios'
import type { ApiResponse } from '@/types/common'
import { apiOptions, demoUserId, diagnosisMock, ensureSession, recoverSession, tokenVersion } from './auth'

const client = axios.create(apiOptions)

type SessionConfig = AxiosRequestConfig & { _tokenVersion?: number; _token?: string; _retried?: boolean }

client.interceptors.request.use(async (config) => {
  if (config.url?.startsWith('/diagnosis/') || config.url === '/telemetry/events') {
    await ensureSession()
  }
  const sessionConfig: SessionConfig = config
  sessionConfig._tokenVersion = tokenVersion
  const token = localStorage.getItem('token')
  sessionConfig._token = token ?? undefined
  if (!demoUserId && token) config.headers.Authorization = `Bearer ${token}`
  if (demoUserId && !config.headers['X-User-Id']) config.headers['X-User-Id'] = demoUserId
  return config
})

// 响应拦截器：校验后端统一信封 { code, message, data }，把 response.data
// 就地换成信封里的 data。仍然返回 AxiosResponse，所以不需要对 Axios 的类型
// 撒谎；真正把它剥成 T 的是下面的 http 包装。
client.interceptors.response.use(
  (response) => {
    const body = response.data as ApiResponse<unknown> | undefined
    // code === 0 才算成功。非 0 必须抛出来，否则业务错误会被当成正常数据
    // 一路带到组件里，渲染成空白而不报错。
    if (body && typeof body === 'object' && 'code' in body) {
      if (body.code !== 0) {
        throw new Error(body.message || `请求失败（code=${body.code}）`)
      }
      response.data = body.data
    }
    return response
  },
  async (error: unknown) => {
    if (!axios.isAxiosError(error) || error.response?.status !== 401 || demoUserId || diagnosisMock) throw error
    const config: SessionConfig | undefined = error.config
    if (!config || config._retried || config._tokenVersion === undefined) throw error
    config._retried = true
    const latestToken = localStorage.getItem('token')
    const tokenChanged = !!latestToken && (!config._token || latestToken !== config._token)
    if (!tokenChanged) {
      await recoverSession(config._token)
    }
    // 重新经过请求拦截器更新 Bearer，沿用序列化后的请求体和幂等键。
    return client.request(config)
  },
)

// 各 api 模块统一走这层：返回的就是后端信封里的 data，类型即 T。
// 调用方不该再见到 AxiosResponse，更不该写 res.data.data。
export const http = {
  get: <T>(url: string, config?: AxiosRequestConfig) =>
    client.get<T>(url, config).then((r) => r.data),
  post: <T>(url: string, body?: unknown, config?: AxiosRequestConfig) =>
    client.post<T>(url, body, config).then((r) => r.data),
  put: <T>(url: string, body?: unknown, config?: AxiosRequestConfig) =>
    client.put<T>(url, body, config).then((r) => r.data),
  delete: <T>(url: string, config?: AxiosRequestConfig) =>
    client.delete<T>(url, config).then((r) => r.data),
}

export default client
