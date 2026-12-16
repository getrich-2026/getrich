/* 持仓诊断 API。
 *
 * 请求与响应直接使用 Apifox 2.0.0 契约：
 *   POST /diagnosis/snapshots              plans[].holdings + intent
 *   GET  /diagnosis/snapshots/{id}/result  pending/running 时轮询至终端状态
 *   GET  /diagnosis/instruments/search     线上已部署的标的搜索
 *
 * baseURL 已包含部署前缀 /v1。Apifox 展示的 /api/v1 是文档路径，线上并不使用该前缀。
 * 仅网络错误或 5xx 降级浏览器 mock；401/403/409/422 等业务错误必须如实展示。
 */

import axios from 'axios'
import { http } from './client'
import type {
  DiagnosisResult,
  SnapshotAccepted,
  SnapshotProgress,
  SnapshotRequest,
  SymbolSuggestion,
} from '@/types/diagnosis'
import { mockDiagnosisSnapshot, mockSearchSymbols } from '@/mocks/diagnosisMock'

const FORCE_MOCK = import.meta.env.VITE_DIAGNOSIS_MOCK === '1'
const POLL_INTERVAL_MS = 1000
const MAX_POLL_COUNT = 60

let mockWarned = false
function warnMockOnce() {
  if (!mockWarned) {
    console.warn('[diagnosis] 后端网络不可用或服务异常，已切换浏览器 mock')
    mockWarned = true
  }
}

function shouldFallbackToMock(error: unknown): boolean {
  return axios.isAxiosError(error) && (!error.response || error.response.status >= 500)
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
    headers: { 'Idempotency-Key': globalThis.crypto.randomUUID() },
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

/** 一键诊断：提交 + 等待终态；仅服务不可用时整体降级 mock。 */
export async function runDiagnosis(req: SnapshotRequest): Promise<DiagnosisResult> {
  if (FORCE_MOCK) return mockDiagnosisSnapshot(req)
  try {
    const accepted = await postDiagnosisSnapshot(req)
    return await getDiagnosisResult(accepted.snapshot_id)
  } catch (error) {
    if (!shouldFallbackToMock(error)) throw error
    warnMockOnce()
    return mockDiagnosisSnapshot(req)
  }
}

/** 标的搜索：代码 / 简称；服务不可用时降级到内置快照池。 */
export async function searchSymbols(keyword?: string): Promise<SymbolSuggestion[]> {
  if (FORCE_MOCK) return mockSearchSymbols(keyword)
  try {
    const res = await http.get<{
      items: Array<Omit<SymbolSuggestion, 'asset_type'>>
    }>('/diagnosis/instruments/search', {
      params: { q: keyword ?? '', limit: 20 },
    })
    return res.items.map((item) => ({ ...item, asset_type: 'stock' }))
  } catch (error) {
    if (!shouldFallbackToMock(error)) throw error
    warnMockOnce()
    return mockSearchSymbols(keyword)
  }
}
