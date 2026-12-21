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

export function rateLimitMessage(seconds: unknown) {
  const wait = Number(seconds)
  return Number.isFinite(wait) && wait > 0
    ? `请求过于频繁，请等待 ${Math.ceil(wait)} 秒后重试`
    : '请求过于频繁，请稍后重试'
}

export class SessionChangedError extends Error {
  constructor(message = '当前会话未就绪或身份已变更，请重新操作') {
    super(message)
    this.name = 'SessionChangedError'
  }
}

type ResolvedIdentity = { state: 'known'; userId: string } | { state: 'unknown' } | { state: 'none' }
export type IdentityChangeKind = 'reauth_required' | 'explicit_guest_switch' | 'external_or_auto'
export type ExplicitSwitchPhase = 'idle' | 'switching' | 'failed' | 'succeeded'
export interface IdentitySnapshot {
  epoch: number
  identityState: ResolvedIdentity['state']
  identity: string | null
  lastKind: IdentityChangeKind | null
  reauthRequired: boolean
  switchPhase: ExplicitSwitchPhase
  switchOpId: number
  switchError: string | null
}

function safeGetItem(key: string): string | null | undefined {
  try {
    return localStorage.getItem(key)
  } catch {
    return undefined
  }
}

function safeSetItem(key: string, value: string): boolean {
  try {
    localStorage.setItem(key, value)
    return true
  } catch {
    return false
  }
}

function safeRemoveItem(key: string): boolean {
  try {
    localStorage.removeItem(key)
    return true
  } catch {
    return false
  }
}

// 仅解析归属，签名和有效期仍由服务端验证。
function decodeJwtSubject(token: string): string | null {
  try {
    const parts = token.split('.')
    if (parts.length !== 3 || parts.some(part => !part)) return null
    const payload = parts[1].replace(/-/g, '+').replace(/_/g, '/')
    const binary = atob(payload.padEnd(Math.ceil(payload.length / 4) * 4, '='))
    const bytes = Uint8Array.from(binary, char => char.charCodeAt(0))
    const obj: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
    if (obj && typeof obj === 'object' && 'sub' in obj && typeof obj.sub === 'string') {
      return obj.sub.trim() || null
    }
  } catch {
    return null
  }
  return null
}

// auth_user_id 仅为辅助标记，即使跨页写入期间标记陈旧也以实际发送的 JWT 为准。
function extractIdentityFromStorage(token: string | null | undefined): ResolvedIdentity {
  if (token === undefined) return { state: 'unknown' }
  if (!token) return { state: 'none' }
  const subject = decodeJwtSubject(token)
  const storedId = safeGetItem('auth_user_id')
  if (!subject || storedId === undefined) return { state: 'unknown' }
  return { state: 'known', userId: storedId === subject ? storedId : subject }
}

const initial = extractIdentityFromStorage(safeGetItem('token'))
let initialized = initial.state !== 'none'
let switchOpSeq = 0
let lastSwitchErrorObj: Error | null = null
let state: IdentitySnapshot = {
  epoch: 0,
  identityState: initial.state,
  identity: initial.state === 'known' ? initial.userId : null,
  lastKind: null,
  reauthRequired: false,
  switchPhase: 'idle',
  switchOpId: 0,
  switchError: null,
}

export const getIdentitySnapshot = () => state
export const getIdentityEpoch = () => state.epoch
const listeners = new Set<(snapshot: IdentitySnapshot) => void>()

export function subscribeIdentityChange(listener: (snapshot: IdentitySnapshot) => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

function publish(next: IdentitySnapshot) {
  initialized = true
  state = next
  for (const listener of listeners) listener(next)
}

type StorageGuard = {
  expectedToken: string | null
  expectedRefresh: string | null
  expectedGuestMarker: string | null
}
type WriteGuard = StorageGuard & {
  expectedEpoch: number
  expectedSwitchOpSeq: number
  expectedSwitchPhase: ExplicitSwitchPhase
}
let switchingGuard: StorageGuard | null = null
let lastObservedTransition: { from: string | null; to: string | null; token: string | null } | null = null

function matchesStorageGuard(guard: StorageGuard) {
  return safeGetItem('token') === guard.expectedToken
    && safeGetItem('refresh_token') === guard.expectedRefresh
    && safeGetItem('auth_is_guest') === guard.expectedGuestMarker
}

// 返回与本次核验完全相同的凭据，避免拦截器再次读取时取到另一账号的 token。
export function syncIdentityFromStorage(forceExternal = false): string | null {
  if (!forceExternal && switchingGuard && matchesStorageGuard(switchingGuard)) return null
  const token = safeGetItem('token')
  const next = extractIdentityFromStorage(token)
  const identity = next.state === 'known' ? next.userId : null
  if (forceExternal || state.identityState !== next.state || state.identity !== identity) {
    const prevIdentity = state.identity
    const first = !forceExternal && !initialized && state.identityState === 'none' && !state.reauthRequired
      && state.switchPhase === 'idle' && next.state === 'known'
    lastObservedTransition = forceExternal
      ? null
      : { from: prevIdentity, to: identity, token: token ?? null }
    switchingGuard = null
    lastSwitchErrorObj = null
    publish({
      epoch: state.epoch + (first ? 0 : 1),
      identityState: next.state, identity,
      lastKind: 'external_or_auto', reauthRequired: false,
      switchPhase: 'idle', switchOpId: ++switchOpSeq, switchError: null,
    })
  }
  return identity ? token ?? null : null
}

export function getCurrentIdentity(): string | null {
  syncIdentityFromStorage()
  return state.identity
}

// storage 事件可能排队到 A → B → A 全部完成后才投递。仅以 JWT sub 历史变化判断跨身份，
// 避免旧版升级首次补写 auth_user_id 误清同一账号的持仓与报告，同时消除同次切号二次递增 epoch。
function crossedIdentity({ key, oldValue, newValue }: StorageEvent): boolean {
  if (key === null) return true
  if (key !== 'token') return false
  const oldSub = oldValue ? decodeJwtSubject(oldValue) : null
  const newSub = newValue ? decodeJwtSubject(newValue) : null
  if (state.identityState === 'known' && oldSub === state.identity && newSub === state.identity) {
    return false
  }
  if (
    lastObservedTransition
    && oldSub === lastObservedTransition.from
    && newSub === lastObservedTransition.to
    && newValue === lastObservedTransition.token
    && state.identity === lastObservedTransition.to
  ) {
    lastObservedTransition = null
    return false
  }
  return oldSub !== state.identity || newSub !== state.identity
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('storage', (event) => {
    if (event.key !== null && !['token', 'auth_user_id', 'refresh_token', 'auth_is_guest'].includes(event.key)) return
    try {
      if (event.storageArea && event.storageArea !== localStorage) return
    } catch {
      syncIdentityFromStorage()
      return
    }
    tokenVersion++
    syncIdentityFromStorage(crossedIdentity(event))
  })
}

function storageGuard(): StorageGuard {
  const expectedToken = safeGetItem('token')
  const expectedRefresh = safeGetItem('refresh_token')
  const expectedGuestMarker = safeGetItem('auth_is_guest')
  if (expectedToken === undefined || expectedRefresh === undefined || expectedGuestMarker === undefined) {
    syncIdentityFromStorage()
    throw new SessionChangedError('无法读取本地会话，请检查浏览器存储权限')
  }
  return { expectedToken, expectedRefresh, expectedGuestMarker }
}

function bindWriteGuard(guard: StorageGuard): WriteGuard {
  return {
    ...guard,
    expectedEpoch: state.epoch,
    expectedSwitchOpSeq: switchOpSeq,
    // 同一次显式切换从 switching 进入 failed 时，epoch 与操作序号均不变。
    expectedSwitchPhase: state.switchPhase,
  }
}

// 无 Web Locks 时仅缩小并发窗口，localStorage 不提供跨键原子比较与交换。
function assertWriteGuard(guard: WriteGuard) {
  if (guard.expectedEpoch !== state.epoch || guard.expectedSwitchOpSeq !== switchOpSeq
    || guard.expectedSwitchPhase !== state.switchPhase || !matchesStorageGuard(guard)) {
    syncIdentityFromStorage()
    throw new SessionChangedError()
  }
}

function clearSession(registered = false) {
  const removed = ['token', 'refresh_token', 'auth_user_id'].map(safeRemoveItem)
  const marked = registered ? safeSetItem('auth_is_guest', '0') : safeRemoveItem('auth_is_guest')
  tokenVersion++
  if (!marked || removed.includes(false)) {
    syncIdentityFromStorage()
    throw new Error('无法清理本地会话，请检查浏览器存储权限')
  }
}

function saveSession(data: LoginResponse, guard: WriteGuard, opId?: number) {
  assertWriteGuard(guard)
  if (opId !== undefined && (state.switchOpId !== opId || state.switchPhase !== 'switching')) {
    throw new SessionChangedError()
  }
  if (!data.user.id || decodeJwtSubject(data.access_token) !== data.user.id) throw new SessionChangedError()
  if (!safeSetItem('auth_user_id', data.user.id)
    || !safeSetItem('auth_is_guest', data.user.is_guest ? '1' : '0')
    || !safeSetItem('refresh_token', data.refresh_token)
    || !safeSetItem('token', data.access_token)) {
    clearSession(!data.user.is_guest)
    syncIdentityFromStorage()
    throw new Error('无法保存本地会话，请检查浏览器存储权限')
  }
  tokenVersion++
  lastObservedTransition = null
  if (opId === undefined) {
    syncIdentityFromStorage()
  } else {
    switchingGuard = null
    publish({ ...state, identityState: 'known', identity: data.user.id, switchPhase: 'succeeded' })
  }
}

export async function loginWithPassword(body: LoginRequest) {
  const guard = bindWriteGuard(storageGuard())
  return withCrossTabLock(async () => {
    assertWriteGuard(guard)
    const session = await authenticate('/auth/login', body)
    saveSession(session, guard)
    return session
  })
}

const emptyGuard: StorageGuard = { expectedToken: null, expectedRefresh: null, expectedGuestMarker: null }

async function createGuestLocked(opId?: number) {
  // 清理旧游客后重新绑定，即使等待期间存储再次变空，也不能沿用过时的操作。
  const guard = bindWriteGuard(emptyGuard)
  assertWriteGuard(guard)
  try {
    saveSession(await authenticate('/auth/guest'), guard, opId)
  } catch (error) {
    syncIdentityFromStorage()
    if (axios.isAxiosError(error)) {
      if (error.response?.status === 403) throw new Error('游客内测已关闭，请登录后使用持仓诊断')
      if (error.response?.status === 429) throw new Error(rateLimitMessage(error.response.headers['retry-after']))
    }
    throw error
  }
}

function checkRecoveryAllowed() {
  const token = syncIdentityFromStorage()
  if (state.switchPhase === 'switching') throw new SessionChangedError()
  if (state.switchPhase === 'failed') {
    throw lastSwitchErrorObj ?? new Error(state.switchError || '切换内测游客失败，请点击重试')
  }
  if (state.reauthRequired) throw new ReauthRequiredError()
  if (state.identityState === 'unknown') throw new SessionChangedError()
  return token
}

async function recover(failedToken?: string) {
  await withCrossTabLock(async () => {
    checkRecoveryAllowed()
    const guard = bindWriteGuard(storageGuard())
    const { expectedToken: token, expectedRefresh: refresh } = guard
    if (token && token !== failedToken) return
    const marker = safeGetItem('auth_is_guest')
    if (marker === undefined) throw new SessionChangedError()
    // 老版本没有游客标记，按正式账号保护。
    const registered = marker === '0' || (marker !== '1' && !!(refresh || token))
    if (refresh) {
      let session: LoginResponse | undefined
      try {
        session = await authenticate('/auth/refresh', { refresh_token: refresh })
      } catch (error) {
        if (!axios.isAxiosError(error) || error.response?.status !== 401) throw error
        if (!hasWebLocks()) await delay(80)
      }
      const current = checkRecoveryAllowed()
      // 他页已为同一身份完成轮换，沿用新凭据，不覆盖它，也不让旧 401 清除它。
      if (state.epoch !== guard.expectedEpoch) throw new SessionChangedError()
      if (current && current !== token) return
      if (session) {
        saveSession(session, guard)
        return
      }
    }
    assertWriteGuard(guard)
    if (registered || !allowGuest) {
      clearSession(registered)
      publish({
        ...state, epoch: state.epoch + 1, identityState: 'none', identity: null,
        lastKind: 'reauth_required', reauthRequired: true, switchPhase: 'idle', switchError: null,
      })
      throw new ReauthRequiredError()
    }
    if (token || refresh || marker === '1') {
      clearSession()
      syncIdentityFromStorage()
    }
    await createGuestLocked()
  })
}

export async function recoverSession(failedToken?: string): Promise<void> {
  if (diagnosisMock || demoUserId) return
  checkRecoveryAllowed()
  while (recoveryPromise) {
    if (recoveryTargetToken === failedToken) return recoveryPromise
    await recoveryPromise.catch(() => {})
    checkRecoveryAllowed()
  }
  recoveryTargetToken = failedToken
  const pending = recover(failedToken).finally(() => {
    recoveryPromise = null
    recoveryTargetToken = undefined
  })
  recoveryPromise = pending
  return pending
}

/** 仅由当前页显式操作触发。等待锁期间也屏蔽旧身份，完成时沿用开始切换的 epoch。 */
export async function switchToGuestSession(): Promise<void> {
  if (diagnosisMock || demoUserId) return
  if (!allowGuest) throw new Error('游客内测已关闭，请登录后使用持仓诊断')
  const epoch = state.epoch
  const guard = storageGuard()
  syncIdentityFromStorage()
  if (epoch !== state.epoch || state.switchPhase === 'switching') throw new SessionChangedError()
  const opId = ++switchOpSeq
  switchingGuard = guard
  lastSwitchErrorObj = null
  publish({
    epoch: epoch + 1, identityState: 'none', identity: null,
    lastKind: 'explicit_guest_switch', reauthRequired: false,
    switchPhase: 'switching', switchOpId: opId, switchError: null,
  })
  const writeGuard = bindWriteGuard(guard)
  try {
    await withCrossTabLock(async () => {
      if (state.switchOpId !== opId) throw new SessionChangedError()
      assertWriteGuard(writeGuard)
      clearSession()
      switchingGuard = emptyGuard
      await createGuestLocked(opId)
    })
  } catch (error) {
    if (state.switchOpId !== opId) throw error
    switchingGuard = null
    syncIdentityFromStorage()
    if (state.switchOpId === opId) {
      lastSwitchErrorObj = error instanceof Error ? error : new Error('切换内测游客失败，请点击重试')
      publish({ ...state, switchPhase: 'failed', switchError: lastSwitchErrorObj.message })
    }
    throw error
  }
}

export async function ensureSession(): Promise<boolean> {
  if (diagnosisMock || demoUserId) return true
  if (checkRecoveryAllowed()) return true
  await recoverSession()
  if (!checkRecoveryAllowed()) throw new SessionChangedError()
  return true
}
