import axios from 'axios'
import { diagnosisMock, rateLimitMessage } from './auth'
import { http } from './client'
import type {
  DiagnosisResult,
  DiagnosisErrorResponse,
  ReportResponse,
  UserLevel,
  SnapshotAccepted,
  SnapshotProgress,
  SnapshotRequest,
  SymbolSuggestion,
} from '@/types/diagnosis'

const POLL_INTERVAL_MS = 1000
const MAX_POLL_COUNT = 60

export function diagnosisError(error: unknown): DiagnosisErrorResponse | undefined {
  const body = axios.isAxiosError<unknown>(error) ? error.response?.data : error
  if (!body || typeof body !== 'object') return
  const request_id = 'request_id' in body && typeof body.request_id === 'string' ? body.request_id : ''
  const nested = 'error' in body ? body.error : body
  if (!nested || typeof nested !== 'object' || !('message' in nested) || typeof nested.message !== 'string') return
  if (!('code' in nested) && nested === body) return
  const code = 'code' in nested ? String(nested.code) : 'request_failed'
  return {
    request_id,
    error: {
      code,
      message: nested.message,
      retryable: 'retryable' in nested ? nested.retryable === true : Number(code) >= 5000,
      issues: 'issues' in nested && Array.isArray(nested.issues) ? nested.issues : [],
    },
  }
}

export function formatApiError(error: unknown): string {
  if (axios.isAxiosError(error)) {
    if (error.response?.status === 429) return rateLimitMessage(error.response.headers['retry-after'])
    if (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT') return '请求超时，请稍后重试'
    if (!error.response) return '网络连接失败，请检查网络后重试'
  }
  const info = diagnosisError(error)?.error
  if (info) {
    const issue = info.issues?.[0]
    return info.message + (issue ? `（${issue.path} ${issue.message}）` : '') + (info.retryable ? '，请稍后重试' : '')
  }
  if (axios.isAxiosError(error) && error.response) {
    return `请求失败（HTTP ${error.response.status}），请稍后重试`
  }
  return error instanceof Error ? error.message : '请求失败，请稍后重试'
}

/** 仅用于请求去重。HTTP 内测环境可能没有 randomUUID。 */
export function generateIdempotencyKey(): string {
  const crypto = globalThis.crypto
  if (crypto?.randomUUID) return crypto.randomUUID()
  const bytes = new Uint8Array(16)
  if (crypto?.getRandomValues) crypto.getRandomValues(bytes)
  else for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256)
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  return Array.from(bytes, (v, i) =>
    ([4, 6, 8, 10].includes(i) ? '-' : '') + v.toString(16).padStart(2, '0'),
  ).join('')
}

function isProgress(
  result: DiagnosisResult | SnapshotProgress,
): result is SnapshotProgress {
  return result.run_status === 'pending' || result.run_status === 'running'
}

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** 提交诊断请求。每次用户主动提交使用新的幂等键。 */
export function postDiagnosisSnapshot(req: SnapshotRequest): Promise<SnapshotAccepted> {
  return http.post<SnapshotAccepted>('/diagnosis/snapshots', req, {
    headers: { 'Idempotency-Key': generateIdempotencyKey() },
  })
}

/** 读取全量结果；202/pending/running 时按文档轮询，终态（含 failed）直接返回。 */
export async function getDiagnosisResult(snapshotId: string): Promise<DiagnosisResult> {
  for (let attempt = 0; attempt < MAX_POLL_COUNT; attempt += 1) {
    const result = await http.get<DiagnosisResult | SnapshotProgress>(
      `/diagnosis/snapshots/${snapshotId}/result`,
    )
    if (!isProgress(result)) return result
    await wait(POLL_INTERVAL_MS)
  }
  throw new Error('诊断仍在计算中，请稍后重新打开结果')
}

export interface RunDiagnosisOptions {
  /** 已有成功创建的快照时直接重试读取结果，不再重复提交创建快照。 */
  existingSnapshotId?: string
  /** 快照创建成功后立即回调，便于调用方在结果读取失败时保留 snapshot_id。 */
  onAccepted?: (snapshotId: string) => void
}

export async function runDiagnosis(
  req: SnapshotRequest,
  options?: RunDiagnosisOptions,
): Promise<DiagnosisResult> {
  if (import.meta.env.DEV && diagnosisMock) {
    return (await import('@/mocks/diagnosisMock')).mockDiagnosisSnapshot(req)
  }
  const snapshotId = options?.existingSnapshotId
    ?? (await postDiagnosisSnapshot(req)).snapshot_id
  if (!options?.existingSnapshotId) options?.onAccepted?.(snapshotId)
  return getDiagnosisResult(snapshotId)
}

export async function searchSymbols(keyword?: string): Promise<SymbolSuggestion[]> {
  if (import.meta.env.DEV && diagnosisMock) {
    return (await import('@/mocks/diagnosisMock')).mockSearchSymbols(keyword)
  }
  const res = await http.get<{ items: Array<Omit<SymbolSuggestion, 'asset_type'>> }>(
    '/diagnosis/instruments/search', { params: { q: keyword ?? '', limit: 20 } },
  )
  return res.items.map((item) => ({ ...item, asset_type: 'stock' }))
}

export interface DiagnosisReportOptions {
  userLevel?: UserLevel
  detail?: 'holdings'
  signal?: AbortSignal
}

export function getDiagnosisReport(snapshotId: string, options: DiagnosisReportOptions = {}) {
  const { userLevel = 'pro', detail, signal } = options
  return http.get<ReportResponse>(`/diagnosis/snapshots/${snapshotId}/report`, {
    params: { user_level: userLevel, detail },
    signal,
  })
}

const viewed = new Set<string>()

/** 报告请求由 react-query 统一完成；此处只在成功取得同一快照报告后去重记账。 */
export function recordReportView(result: DiagnosisResult, report: ReportResponse) {
  const id = result.snapshot_id
  if (diagnosisMock || result.mock || viewed.has(id) || report.snapshot_id !== id) return
  if (result.run_status !== 'succeeded' && result.run_status !== 'partially_succeeded') return
  viewed.add(id)
}
