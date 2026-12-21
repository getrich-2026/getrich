import axios, { type AxiosRequestConfig } from 'axios'
import type { ApiResponse } from '@/types/common'
import {
  apiOptions, demoUserId, diagnosisMock, ensureSession, getIdentitySnapshot, ReauthRequiredError,
  recoverSession, SessionChangedError, syncIdentityFromStorage, tokenVersion,
} from './auth'

const client = axios.create(apiOptions)

type SessionConfig = AxiosRequestConfig & {
  _tokenVersion?: number
  _token?: string
  _retried?: boolean
  _expectedIdentity?: string
  _expectedEpoch?: number
  _identity?: string
  _identityEpoch?: number
}

function assertIdentity(identity?: string, epoch?: number) {
  const snap = getIdentitySnapshot()
  if (snap.identityState !== 'known' || snap.identity !== identity || snap.epoch !== epoch) {
    throw new SessionChangedError()
  }
}

client.interceptors.request.use(async (config) => {
  const session: SessionConfig = config
  if (demoUserId) {
    if (!config.headers['X-User-Id']) config.headers['X-User-Id'] = demoUserId
    return config
  }
  if (diagnosisMock) return config
  let token = syncIdentityFromStorage()
  const bound = session._expectedIdentity !== undefined || session._expectedEpoch !== undefined
  if (bound) assertIdentity(session._expectedIdentity, session._expectedEpoch)
  if (session._retried) assertIdentity(session._identity, session._identityEpoch)
  if (config.url?.startsWith('/diagnosis/') || config.url === '/telemetry/events') {
    await ensureSession()
    token = syncIdentityFromStorage()
    if (bound) assertIdentity(session._expectedIdentity, session._expectedEpoch)
    if (!token) throw new SessionChangedError()
  }
  if (session._retried) {
    assertIdentity(session._identity, session._identityEpoch)
  } else {
    const snap = getIdentitySnapshot()
    session._identity = snap.identity ?? undefined
    session._identityEpoch = snap.epoch
  }
  session._tokenVersion = tokenVersion
  session._token = token ?? undefined
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// 响应拦截器：校验后端统一信封 { code, message, data }，把 response.data
// 就地换成信封里的 data。仍然返回 AxiosResponse，所以不需要对 Axios 的类型
// 撒谎；真正把它剥成 T 的是下面的 http 包装。
client.interceptors.response.use(
  (response) => {
    const session: SessionConfig = response.config
    if (session._identity !== undefined) {
      syncIdentityFromStorage()
      assertIdentity(session._identity, session._identityEpoch)
    }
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
    const token = syncIdentityFromStorage()
    const snap = getIdentitySnapshot()
    if (snap.reauthRequired) throw new ReauthRequiredError()
    if (snap.switchPhase === 'switching' || snap.switchPhase === 'failed') throw new SessionChangedError()
    assertIdentity(config._identity, config._identityEpoch)
    if (token === config._token) {
      await recoverSession(config._token)
      syncIdentityFromStorage()
    }
    assertIdentity(config._identity, config._identityEpoch)
    config._retried = true
    // 重新经过请求拦截器更新 Bearer，沿用序列化后的请求体和幂等键。
    return client.request(config)
  },
)

// 各 api 模块统一走这层：返回的就是后端信封里的 data，类型即 T。
// 调用方不该再见到 AxiosResponse，更不该写 res.data.data。
export const http = {
  get: <T>(url: string, config?: SessionConfig) =>
    client.get<T>(url, config).then((r) => r.data),
  post: <T>(url: string, body?: unknown, config?: SessionConfig) =>
    client.post<T>(url, body, config).then((r) => r.data),
  put: <T>(url: string, body?: unknown, config?: SessionConfig) =>
    client.put<T>(url, body, config).then((r) => r.data),
  delete: <T>(url: string, config?: SessionConfig) =>
    client.delete<T>(url, config).then((r) => r.data),
}

export default client
