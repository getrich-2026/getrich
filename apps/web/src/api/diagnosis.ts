import axios from 'axios'
import {
  demoUserId, diagnosisMock, getIdentitySnapshot, rateLimitMessage, SessionChangedError, syncIdentityFromStorage,
} from './auth'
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

export interface RequestIdentityBinding {
  expectedIdentity: string
  expectedEpoch: number
}

export function captureRequestBinding(requiredEpoch?: number): RequestIdentityBinding | undefined {
  if (diagnosisMock || demoUserId) return
  syncIdentityFromStorage()
  const snap = getIdentitySnapshot()
  if (snap.identityState !== 'known' || snap.identity === null
    || (requiredEpoch !== undefined && snap.epoch !== requiredEpoch)) throw new SessionChangedError()
  return { expectedIdentity: snap.identity, expectedEpoch: snap.epoch }
}

export function assertRequestBinding(binding?: RequestIdentityBinding) {
  if (binding && captureRequestBinding(binding.expectedEpoch)?.expectedIdentity !== binding.expectedIdentity) {
    throw new SessionChangedError()
  }
}

function bindingConfig(binding?: RequestIdentityBinding) {
  return { _expectedIdentity: binding?.expectedIdentity, _expectedEpoch: binding?.expectedEpoch }
}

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
  result: DiagnosisResult | ReportResponse | SnapshotProgress,
): result is SnapshotProgress {
  return result.run_status === 'pending' || result.run_status === 'running'
}

const wait = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** 提交诊断请求。每次用户主动提交使用新的幂等键。 */
export function postDiagnosisSnapshot(req: SnapshotRequest, binding = captureRequestBinding()): Promise<SnapshotAccepted> {
  return http.post<SnapshotAccepted>('/diagnosis/snapshots', req, {
    ...bindingConfig(binding),
    headers: { 'Idempotency-Key': generateIdempotencyKey() },
  })
}

/** 读取全量结果；202/pending/running 时按文档轮询，终态（含 failed）直接返回。 */
export async function getDiagnosisResult(snapshotId: string, binding = captureRequestBinding()): Promise<DiagnosisResult> {
  for (let attempt = 0; attempt < MAX_POLL_COUNT; attempt += 1) {
    assertRequestBinding(binding)
    const result = await http.get<DiagnosisResult | SnapshotProgress>(
      `/diagnosis/snapshots/${snapshotId}/result`, bindingConfig(binding),
    )
    assertRequestBinding(binding)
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
  binding = captureRequestBinding(),
): Promise<DiagnosisResult> {
  if (import.meta.env.DEV && diagnosisMock) {
    return (await import('@/mocks/diagnosisMock')).mockDiagnosisSnapshot(req)
  }
  assertRequestBinding(binding)
  const snapshotId = options?.existingSnapshotId
    ?? (await postDiagnosisSnapshot(req, binding)).snapshot_id
  assertRequestBinding(binding)
  if (!options?.existingSnapshotId) options?.onAccepted?.(snapshotId)
  return getDiagnosisResult(snapshotId, binding)
}

export async function searchSymbols(keyword?: string, binding = captureRequestBinding(), signal?: AbortSignal): Promise<SymbolSuggestion[]> {
  if (import.meta.env.DEV && diagnosisMock) {
    return (await import('@/mocks/diagnosisMock')).mockSearchSymbols(keyword)
  }
  const res = await http.get<{ items: Array<Omit<SymbolSuggestion, 'asset_type'>> }>(
    '/diagnosis/instruments/search', { ...bindingConfig(binding), signal, params: { q: keyword ?? '', limit: 20 } },
  )
  assertRequestBinding(binding)
  return res.items.map((item) => ({ ...item, asset_type: 'stock' }))
}

export interface DiagnosisReportOptions {
  userLevel?: UserLevel
  detail?: 'holdings'
  signal?: AbortSignal
}

export async function getDiagnosisReport(
  snapshotId: string,
  options: DiagnosisReportOptions = {},
  binding = captureRequestBinding(),
): Promise<ReportResponse> {
  const { userLevel = 'pro', detail, signal } = options
  const report = await http.get<unknown>(
    `/diagnosis/snapshots/${snapshotId}/report`,
    { ...bindingConfig(binding), params: { user_level: userLevel, detail }, signal },
  )
  assertRequestBinding(binding)
  return validateReportResponse(report, snapshotId)
}

type Fields = Record<string, unknown>
const CONFIDENCE_LEVELS = new Set(['high', 'medium', 'low'])

function isObject(value: unknown): value is Fields {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const prototype: unknown = Object.getPrototypeOf(value)
  return prototype === Object.prototype || prototype === null
}

const isString = (value: unknown): value is string => typeof value === 'string'
const nullableString = (value: unknown) => value === null || isString(value)
const optionalString = (value: unknown) => value === undefined || nullableString(value)
const isFiniteNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)
const isRatio = (value: unknown) => isFiniteNumber(value) && value >= 0 && value <= 1
const hasReason = (value: Fields) => isString(value.reason_code) && isString(value.reason)

function isMetric(metric: unknown, valueGuard: (value: unknown) => boolean): boolean {
  if (!isObject(metric)) return false
  if (metric.status === 'unavailable') return hasReason(metric)
  if (!isString(metric.method) || !valueGuard(metric.value)) return false
  const confidence = isString(metric.confidence) && CONFIDENCE_LEVELS.has(metric.confidence)
  if (metric.status === 'ok') return metric.confidence === undefined || confidence
  return metric.status === 'degraded' && confidence && hasReason(metric)
}

function hasInstrument(row: Fields) {
  return Number.isInteger(row.instrument_id) && isString(row.symbol) && isString(row.name)
}

function isFactRow(row: unknown) {
  if (!isObject(row) || !hasInstrument(row) || !isObject(row.facts)) return false
  const facts = row.facts
  return optionalString(facts.industry_code) && optionalString(facts.industry_name)
    && 'valuation_date' in facts && nullableString(facts.valuation_date)
    && 'roe_report_year' in facts && (facts.roe_report_year === null || Number.isInteger(facts.roe_report_year))
    && 'roe_ann_date' in facts && nullableString(facts.roe_ann_date)
    && isMetric(facts.total_mv_yi, isFiniteNumber) && isMetric(facts.pb, isFiniteNumber)
    && isMetric(facts.roe, isFiniteNumber)
}

function isRiskRow(row: unknown): row is Fields {
  return isObject(row) && isRatio(row.capital_weight)
    && isFiniteNumber(row.risk_share) && isFiniteNumber(row.risk_share_minus_weight)
}

function isBlock(block: unknown) {
  if (!isObject(block) || !isString(block.type)) return false
  if (block.type === 'instrument_facts') return Array.isArray(block.items) && block.items.every(isFactRow)
  if (block.type !== 'holding_risk_comparison') return true
  const count = block.quantized_zero_count
  return optionalString(block.headline) && optionalString(block.model_id)
    && optionalString(block.model_date) && optionalString(block.model_run_id)
    && (block.calibrated == null || typeof block.calibrated === 'boolean')
    && (count === undefined || (typeof count === 'number' && Number.isInteger(count) && count >= 0))
    && (block.quantized_zero_weight === undefined || isString(block.quantized_zero_weight))
    && isMetric(block.stocks, rows => Array.isArray(rows)
      && rows.every(row => isRiskRow(row) && hasInstrument(row)))
    && isMetric(block.industries, rows => Array.isArray(rows)
      && rows.every(row => isRiskRow(row) && isString(row.industry_code) && isString(row.industry_name)))
}

function isSection(section: unknown) {
  if (!isObject(section) || !isString(section.section_id) || !isString(section.kind)
    || !nullableString(section.plan_id) || !isObject(section.content)) return false
  const content = section.content
  if (content.status === 'unavailable') return hasReason(content)
  if (content.status === 'failed') {
    return isObject(content.error) && isString(content.error.code) && isString(content.error.message)
  }
  return content.status === 'ready' && Array.isArray(content.value) && content.value.every(isBlock)
}

function isReport(raw: unknown, snapshotId: string): raw is ReportResponse {
  return isObject(raw) && raw.snapshot_id === snapshotId
    && (raw.run_status === 'succeeded' || raw.run_status === 'partially_succeeded' || raw.run_status === 'failed')
    && Array.isArray(raw.disclosures) && raw.disclosures.every(isString)
    && Array.isArray(raw.sections) && raw.sections.every(isSection)
}

/** 只校验私有详情页消费的字段，允许默认报告省略扩展块。 */
export function validateReportResponse(raw: unknown, expectedSnapshotId: string): ReportResponse {
  if (isObject(raw) && (raw.run_status === 'pending' || raw.run_status === 'running')) {
    throw new Error('报告仍在生成中，请稍后重试')
  }
  if (!isReport(raw, expectedSnapshotId)) throw new Error('扩展报告数据结构异常，请稍后重试')
  return raw
}
