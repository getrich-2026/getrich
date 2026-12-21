import { useSyncExternalStore, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import axios from 'axios'
import { useIsMutating, useMutation, useQuery } from '@tanstack/react-query'
import { Search, X, ClipboardPaste, Sparkles, GitCompareArrows, PieChart, Trash2 } from 'lucide-react'
import {
  allowGuest, demoUserId, diagnosisMock, ensureSession, getIdentitySnapshot, ReauthRequiredError,
  SessionChangedError, subscribeIdentityChange, switchToGuestSession,
} from '@/api/auth'
import { trackDiagnosis } from '@/api/telemetry'
import {
  assertRequestBinding, captureRequestBinding, formatApiError, getDiagnosisReport, runDiagnosis,
  searchSymbols, type RequestIdentityBinding,
} from '@/api/diagnosis'
import type {
  DiagnosisResult,
  ReportResponse,
  SnapshotRequest,
  SymbolSuggestion,
} from '@/types/diagnosis'
import DiagnosisReport, { ComparisonCard } from '@/components/portfolio/DiagnosisReport'

/* ─── 类型 ───────────────────────────────────────────────────────────────── */
interface HoldingRow {
  instrument_id: number
  symbol: string
  name: string
  weight: number
}

interface BatchFeedback {
  token: string
  status: 'added' | 'duplicate' | 'unknown' | 'ambiguous'
  name?: string
}

type Mode = 'diagnose' | 'rebalance'

type BoundAction = (action: (binding?: RequestIdentityBinding) => void) => void
type BoundVariables = { binding?: RequestIdentityBinding }
interface ModeProps {
  holdings: HoldingRow[]
  setHoldings: (rows: HoldingRow[]) => void
  sessionEpoch: number
  start: BoundAction
}

function useQueryBinding(sessionEpoch: number) {
  const snap = useSyncExternalStore(subscribeIdentityChange, getIdentitySnapshot, getIdentitySnapshot)
  if (diagnosisMock || demoUserId) return { enabled: true }
  if (snap.epoch !== sessionEpoch || snap.identityState !== 'known' || !snap.identity) return { enabled: false }
  return { enabled: true, binding: { expectedIdentity: snap.identity, expectedEpoch: sessionEpoch } }
}

function isUnrecoverableSnapshotError(error: unknown): boolean {
  if (error instanceof ReauthRequiredError) return true
  if (axios.isAxiosError(error)) {
    const status = error.response?.status
    return status === 403 || status === 404
  }
  return false
}

/* 显式退出旧版/正式账号并切换为内测游客（不静默自动降级） */
function SwitchGuestAction({ retry = false, onError }: { retry?: boolean; onError: (message: string) => void }) {
  if (!allowGuest) return null
  return (
    <button
      type="button"
      className="ml-2 underline font-semibold cursor-pointer"
      onClick={() => {
        // 切换结果由顶层身份快照展示，避免子组件卸载后丢失重试入口。
        void switchToGuestSession().catch((error: unknown) => {
          if (getIdentitySnapshot().switchPhase !== 'failed') onError(formatApiError(error))
        })
      }}
    >
      {retry ? '重试切换内测游客' : '退出旧账号，改用内测游客继续'}
    </button>
  )
}

/* 离线 mock 提示徽标 */
function MockBadge() {
  return (
    <div style={{
      borderRadius: 10, padding: '8px 14px', marginTop: 16,
      background: 'var(--gr-orange-light)', border: '1px solid #FDE68A',
      fontSize: 11, color: '#92400E',
    }}>
      开发演示模式，当前报告使用本地模拟数据。
    </div>
  )
}

/* ─── 示例组合 ────────────────────────────────────────────────────────────── */
const EXAMPLES: { key: string; title: string; desc: string; symbols: string[] }[] = [
  { key: 'A', title: '撒胡椒面8只', desc: '等权分散在多个行业——真分散了吗？', symbols: ['600519.SH', '000858.SZ', '300750.SZ', '601012.SH', '002594.SZ', '600036.SH', '601318.SH', '688981.SH'] },
  { key: 'B', title: '金融+白酒', desc: '5只低波白马，稳不稳？', symbols: ['600036.SH', '601318.SH', '600030.SH', '600519.SH', '000858.SZ'] },
  { key: 'C', title: '新能源单赛道', desc: '全押电新产业链', symbols: ['300750.SZ', '601012.SH', '300274.SZ', '002594.SZ'] },
  { key: 'D', title: '单吊一只', desc: '触发单标的深度模式', symbols: ['600519.SH'] },
]

/* ─── 通用样式 ────────────────────────────────────────────────────────────── */
const inputStyle: React.CSSProperties = {
  padding: '9px 12px', borderRadius: 8, fontSize: 12, outline: 'none',
  background: 'var(--gr-bg)', border: '1px solid var(--gr-border-light)',
  color: 'var(--gr-text)', transition: 'border-color 0.15s',
}

const cardStyle: React.CSSProperties = {
  borderRadius: 12, background: 'var(--gr-card)',
  border: '1px solid var(--gr-border-light)',
  boxShadow: 'var(--gr-card-shadow)', padding: '18px 20px',
}

function bestMatch(token: string, list: SymbolSuggestion[]) {
  const key = token.trim().toUpperCase()
  const normalizedSymbol = key.replace(/^(SH|SZ)(\d{6})$/, '$2.$1')
  const exact = list.filter(({ symbol, name }) =>
    symbol.toUpperCase() === normalizedSymbol ||
    symbol.split('.')[0].toUpperCase() === normalizedSymbol ||
    name.trim().toUpperCase() === key,
  )
  return exact.length === 1 ? exact[0] : null
}

function newHolding({ instrument_id, symbol, name }: SymbolSuggestion): HoldingRow {
  return { instrument_id, symbol, name, weight: 1 }
}

function useDiagnosisReport(result: DiagnosisResult | null, sessionEpoch: number) {
  const { enabled, binding } = useQueryBinding(sessionEpoch)
  const snapshotId = result?.snapshot_id
  // 服务端在成功读取报告时自动记录 diagnosis.report_viewed；前端只保留单次查询，不重复埋点。
  return useQuery<ReportResponse, Error>({
    queryKey: ['diagnosis-report', sessionEpoch, snapshotId, 'pro', 'holdings'],
    queryFn: ({ signal }) => {
      if (!snapshotId) throw new Error('缺少诊断快照标识')
      return getDiagnosisReport(snapshotId, { userLevel: 'pro', detail: 'holdings', signal }, binding)
    },
    enabled: Boolean(
      enabled && snapshotId
      && !diagnosisMock
      && !result?.mock
      && (result?.run_status === 'succeeded' || result?.run_status === 'partially_succeeded'),
    ),
    staleTime: Infinity,
    networkMode: 'always',
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
}

function ReportView({ result, loading, error, onRetry }: {
  result: DiagnosisResult
  loading: boolean
  error: unknown
  onRetry: () => void
}) {
  if (diagnosisMock || result.mock) return <MockBadge />
  if (loading) return <p role="status" className="mt-4 text-xs text-[var(--gr-text-secondary)]">正在读取持仓风险与逐股事实明细…</p>
  if (error) return (
    <div role="alert" className="mt-4 rounded-lg border border-amber-200 bg-amber-50/70 px-3 py-2 text-xs text-amber-900">
      扩展明细读取失败：{formatApiError(error)}。核心诊断结果不受影响。
      <button type="button" className="ml-2 min-h-11 cursor-pointer px-2 font-semibold underline" onClick={onRetry}>重试</button>
    </div>
  )
  return null
}

/** 持仓行 → 契约 HoldingItem；诊断计算只提交 symbol + weight。 */
function toHoldingItems(rows: HoldingRow[]) {
  return rows.filter((r) => r.weight > 0).map((r) => ({ symbol: r.symbol, weight: String(r.weight) }))
}

/* ═══════════════════════════════════════════════════════════════════════════
   标的搜索框（服务端搜索，适配全市场量级）
   ═══════════════════════════════════════════════════════════════════════════ */
function SymbolSearch({ onAdd, exclude, placeholder, sessionEpoch }: {
  sessionEpoch: number
  onAdd: (u: SymbolSuggestion) => void
  exclude: Set<string>
  placeholder?: string
}) {
  const [keyword, setKeyword] = useState('')
  const [dropOpen, setDropOpen] = useState(false)

  const [query, setQuery] = useState('')
  useEffect(() => {
    const timer = setTimeout(() => setQuery(keyword.trim()), 250)
    return () => clearTimeout(timer)
  }, [keyword])

  const { enabled, binding } = useQueryBinding(sessionEpoch)
  const waiting = query !== keyword.trim()
  const { data, isFetching, error } = useQuery({
    queryKey: ['diagnosis-symbol-search', sessionEpoch, query],
    queryFn: ({ signal }) => searchSymbols(query, binding, signal),
    enabled: enabled && !waiting && !!query,
    staleTime: 60 * 1000,
    networkMode: 'always',
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  const suggestions = waiting || error ? [] : data ?? []

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 220 }}>
      <Search size={14} style={{
        position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)',
        color: 'var(--gr-text-tertiary)',
      }} />
      <input
        value={keyword}
        onChange={(e) => {
          setKeyword(e.target.value)
          setDropOpen(true)
          void trackDiagnosis('diagnosis.input_started')
        }}
        onFocus={() => setDropOpen(true)}
        onBlur={() => setTimeout(() => setDropOpen(false), 150)}
        placeholder={placeholder ?? '搜索代码 / 简称 / 拼音缩写，如 600519、茅台、gzmt'}
        style={{ ...inputStyle, width: '100%', paddingLeft: 30, boxSizing: 'border-box' }}
      />
      {dropOpen && keyword.trim().length > 0 && (
        <div style={{
          position: 'absolute', top: '100%', left: 0, right: 0, zIndex: 30, marginTop: 4,
          background: 'var(--gr-card)', border: '1px solid var(--gr-border)',
          borderRadius: 10, boxShadow: 'var(--gr-card-shadow-hover)', maxHeight: 320, overflowY: 'auto',
        }}>
          {suggestions.map((u) => {
            const added = exclude.has(u.symbol)
            return (
              <button
                key={u.symbol}
                onMouseDown={(e) => {
                  e.preventDefault()
                  if (!added) { onAdd(u); setKeyword('') }
                }}
                style={{
                  display: 'flex', alignItems: 'center', gap: 10, width: '100%',
                  padding: '9px 12px', border: 'none', cursor: added ? 'default' : 'pointer',
                  background: 'transparent', textAlign: 'left',
                  opacity: added ? 0.5 : 1,
                }}
              >
                <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--gr-text)' }}>{u.name}</span>
                <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)' }}>{u.symbol}</span>
                {u.mktcap != null && (
                  <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', fontVariantNumeric: 'tabular-nums' }}>
                    {u.mktcap >= 10000 ? `${(u.mktcap / 10000).toFixed(1)}万亿` : `${u.mktcap.toFixed(0)}亿`}
                  </span>
                )}
                <span style={{ marginLeft: 'auto', fontSize: 10, color: added ? 'var(--gr-text-tertiary)' : 'var(--gr-blue)', whiteSpace: 'nowrap' }}>
                  {added ? '已加入' : '+ 添加'}
                </span>
              </button>
            )
          })}
          {!waiting && error && (
            <p role="alert" className="p-3 text-xs text-red-700">
              搜索失败，{formatApiError(error)}
            </p>
          )}
          {!waiting && !error && suggestions.length === 0 && !isFetching && (
            <div style={{ padding: '10px 12px', fontSize: 11, color: 'var(--gr-text-tertiary)' }}>
              未找到匹配标的，请核对沪深 A 股代码、简称或拼音缩写
            </div>
          )}
          {(waiting || isFetching) && (
            <div style={{ padding: '10px 12px', fontSize: 11, color: 'var(--gr-text-tertiary)' }}>搜索中…</div>
          )}
        </div>
      )}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   持仓编辑器：搜索添加 + 批量导入 + 权重表
   ═══════════════════════════════════════════════════════════════════════════ */
function BatchNotice({ feedback, onClear }: { feedback: BatchFeedback[]; onClear?: () => void }) {
  const skipped = feedback.filter((f) => f.status === 'unknown' || f.status === 'ambiguous')
  if (!skipped.length) return null
  return (
    <div role="status" style={{
      margin: '14px 0', borderRadius: 10, padding: '10px 14px',
      background: 'var(--gr-orange-light)', border: '1px solid #FDE68A',
      fontSize: 11, color: '#92400E', overflowWrap: 'anywhere',
    }}>
      {skipped.map(({ token, status }, index) => (
        <div key={`${token}-${index}`}>
          「{token}」{status === 'unknown' ? '未能识别，已跳过' : '需手工确认，已跳过，请在搜索框中选择标的'}
        </div>
      ))}
      {onClear && <button type="button" className="mt-1 underline cursor-pointer" onClick={onClear}>清空提示</button>}
    </div>
  )
}

function HoldingsEditor({ rows, onChange, feedbackState, sessionEpoch, start }: {
  sessionEpoch: number
  start: BoundAction
  rows: HoldingRow[]
  onChange: (rows: HoldingRow[]) => void
  feedbackState?: [BatchFeedback[], (feedback: BatchFeedback[]) => void]
}) {
  const [batchOpen, setBatchOpen] = useState(false)
  const [batchText, setBatchText] = useState('')
  // 诊断页与结果区共用反馈，调仓前后的编辑器各自保留反馈。
  const localFeedback = useState<BatchFeedback[]>([])
  const [batchFeedback, setBatchFeedback] = feedbackState ?? localFeedback
  const [limitError, setLimitError] = useState('')
  const rowsRef = useRef(rows)
  useLayoutEffect(() => { rowsRef.current = rows }, [rows])

  const selected = useMemo(() => new Set(rows.map((r) => r.symbol)), [rows])
  const totalWeight = rows.reduce((s, r) => s + r.weight, 0)

  const addRow = (u: SymbolSuggestion) => {
    if (selected.has(u.symbol)) return
    if (rows.length >= 100) {
      setLimitError('每个方案最多 100 行，请先移除部分持仓')
      return
    }
    setLimitError('')
    onChange([...rows, newHolding(u)])
  }

  const removeRow = (symbol: string) => onChange(rows.filter((r) => r.symbol !== symbol))

  const setWeight = (symbol: string, w: number) =>
    onChange(rows.map((r) => (r.symbol === symbol ? { ...r, weight: w } : r)))

  /* 批量导入：逐 token 调搜索接口识别，全市场量级下同样成立 */
  const batch = useMutation({
    mutationKey: ['diagnosis', sessionEpoch],
    networkMode: 'always',
    mutationFn: async ({ binding }: BoundVariables) => {
      const tokens = batchText.split(/[,，、;；\s]+/).filter(Boolean)
      if (tokens.length + rows.length > 100) {
        throw new Error('每个方案最多 100 行，已有持仓、重复项和零权重行均计入上限')
      }
      const resolved = []
      for (const token of tokens) {
        assertRequestBinding(binding)
        const matches = await searchSymbols(token, binding)
        assertRequestBinding(binding)
        resolved.push({ token, hit: bestMatch(token, matches), hasMatches: matches.length > 0 })
      }
      return resolved
    },
    onSuccess: (resolved, { binding }) => {
      assertRequestBinding(binding)
      // 识别期间可能增删持仓或修改权重，只在完成时合并到最新持仓。
      const current = rowsRef.current
      const next = [...current]
      const feedback: BatchFeedback[] = []
      for (const { token, hit, hasMatches } of resolved) {
        if (!hit) {
          feedback.push({ token, status: hasMatches ? 'ambiguous' : 'unknown' })
        } else if (next.some((r) => r.symbol === hit.symbol)) {
          feedback.push({ token, status: 'duplicate', name: hit.name })
        } else {
          next.push(newHolding(hit))
          feedback.push({ token, status: 'added', name: hit.name })
        }
      }
      if (next.length > 100) throw new Error('合并后超过 100 行，请先移除部分持仓')
      if (next.length > current.length) onChange(next)
      setBatchFeedback(feedback)
    },
  })
  const batchRunning = batch.isPending
  const matched = batchFeedback.filter((f) => f.status === 'added' || f.status === 'duplicate')

  return (
    <div>
      {limitError && rows.length >= 100 && <p role="alert">{limitError}</p>}
      {/* 搜索 + 批量导入 */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 14, flexWrap: 'wrap' }}>
        <SymbolSearch sessionEpoch={sessionEpoch} onAdd={addRow} exclude={selected} />
        <button
          onClick={() => setBatchOpen((v) => !v)}
          style={{
            display: 'flex', alignItems: 'center', gap: 6, padding: '9px 14px',
            borderRadius: 8, fontSize: 12, fontWeight: 600, cursor: 'pointer',
            background: 'var(--gr-card)', border: '1px solid var(--gr-border)',
            color: 'var(--gr-text-secondary)',
          }}
        >
          <ClipboardPaste size={14} /> 批量导入
        </button>
      </div>

      {/* 批量导入面板 */}
      {batchOpen && (
        <div style={{
          borderRadius: 10, border: '1px solid var(--gr-border-light)',
          background: 'var(--gr-bg)', padding: 14, marginBottom: 14,
        }}>
          <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 6 }}>
            每个方案最多 100 行，已有持仓、重复项和零权重行均计入上限。
          </div>
          <textarea
            value={batchText}
            onChange={(e) => {
              setBatchText(e.target.value)
              void trackDiagnosis('diagnosis.input_started')
            }}
            placeholder={'粘贴代码 / 简称，用逗号、空格或换行分隔。无法识别的条目将逐条反馈并跳过。\n例如：600519, 300750, 平安'}
            style={{
              ...inputStyle, width: '100%', minHeight: 72, resize: 'vertical',
              boxSizing: 'border-box', background: 'var(--gr-card)', lineHeight: 1.7,
            }}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 8 }}>
            <button
              onClick={() => start(binding => { setBatchFeedback([]); batch.mutate({ binding }) })}
              disabled={batchRunning || !batchText.trim()}
              style={{
                padding: '7px 16px', borderRadius: 8, fontSize: 12, fontWeight: 600,
                cursor: 'pointer', border: 'none', background: 'var(--gr-text)', color: '#fff',
                opacity: batchRunning ? 0.5 : 1,
              }}
            >
              {batchRunning ? '识别中…' : '识别并加入（等权）'}
            </button>
          </div>
          {batch.error && (
            <p role="alert" className="text-xs text-red-700">
              本次未导入，{formatApiError(batch.error)}
            </p>
          )}
          {matched.length > 0 && (
            <div style={{ marginTop: 10, display: 'flex', flexDirection: 'column', gap: 4 }}>
              {matched.map((f, index) => (
                <div key={`${f.token}-${index}`} style={{ fontSize: 11, color: 'var(--gr-text-secondary)' }}>
                  {f.status === 'added' && <span style={{ color: 'var(--gr-green)' }}>✓ 已识别 · {f.name}</span>}
                  {f.status === 'duplicate' && <span style={{ color: 'var(--gr-orange)' }}>· {f.name} 组合中已存在，忽略重复</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <BatchNotice feedback={batchFeedback} onClear={() => setBatchFeedback([])} />

      {/* 已选持仓表 */}
      {rows.length > 0 ? (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr style={{ borderBottom: '1px solid var(--gr-border-light)' }}>
                {['标的', '权重', '占比(归一化)', ''].map((h) => (
                  <th key={h} style={{
                    textAlign: 'left', paddingBottom: 8, paddingRight: 12,
                    fontSize: 10, fontWeight: 600, color: 'var(--gr-text-tertiary)', whiteSpace: 'nowrap',
                  }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const share = totalWeight > 0 ? r.weight / totalWeight : 0
                return (
                  <tr key={r.symbol} style={{ borderBottom: '1px solid var(--gr-border-light)' }}>
                    <td style={{ padding: '8px 12px 8px 0', whiteSpace: 'nowrap' }}>
                      <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--gr-text)' }}>{r.name}</span>
                      <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginLeft: 6 }}>{r.symbol}</span>
                    </td>
                    <td style={{ padding: '8px 12px 8px 0' }}>
                      <input
                        type="number" min={0} step={0.5} value={r.weight}
                        onChange={(e) => setWeight(r.symbol, Math.max(0, parseFloat(e.target.value) || 0))}
                        style={{ ...inputStyle, width: 76, padding: '5px 8px', fontVariantNumeric: 'tabular-nums' }}
                      />
                    </td>
                    <td style={{ padding: '8px 12px 8px 0', minWidth: 130 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <div style={{ flex: 1, height: 4, borderRadius: 2, background: 'var(--gr-border-light)', overflow: 'hidden' }}>
                          <div style={{
                            height: '100%', width: `${Math.min(100, share * 100)}%`, borderRadius: 2,
                            background: share >= 0.3 ? 'var(--gr-red)' : share >= 0.2 ? 'var(--gr-orange)' : 'var(--gr-blue)',
                          }} />
                        </div>
                        <span style={{
                          fontSize: 11, fontWeight: 700, minWidth: 44,
                          color: share >= 0.3 ? 'var(--gr-red)' : 'var(--gr-text)',
                          fontVariantNumeric: 'tabular-nums',
                        }}>{(share * 100).toFixed(1)}%</span>
                      </div>
                    </td>
                    <td style={{ padding: '8px 0' }}>
                      <button
                        onClick={() => removeRow(r.symbol)}
                        style={{
                          width: 24, height: 24, borderRadius: 6, cursor: 'pointer',
                          border: '1px solid var(--gr-border-light)', background: 'transparent',
                          color: 'var(--gr-text-tertiary)', display: 'flex',
                          alignItems: 'center', justifyContent: 'center',
                        }}
                      ><X size={12} /></button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
          <div style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginTop: 8 }}>
            {rows.some(r => r.weight === 0) && <p className="text-amber-700">权重为 0 的行将不参与提交，仍计入 100 行上限。</p>}
            权重合计 {totalWeight.toFixed(1)}，将按归一化（占比缩放）处理 · 已选 {rows.length} 只
            （权重全部保持 1 时按等权计算）
          </div>
        </div>
      ) : (
        <div style={{
          borderRadius: 10, border: '1px dashed var(--gr-border)',
          padding: '22px 16px', textAlign: 'center',
          fontSize: 11, color: 'var(--gr-text-tertiary)', lineHeight: 1.8,
        }}>
          还没有持仓——用上方搜索框逐只添加，或点「批量导入」一次粘贴多只<br />
          支持代码 / 简称识别
        </div>
      )}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   Mode 切换（分段控件）
   ═══════════════════════════════════════════════════════════════════════════ */
function ModeSwitch({ mode, onChange }: { mode: Mode; onChange: (m: Mode) => void }) {
  const options: { key: Mode; label: string; icon: React.ReactNode; desc: string }[] = [
    { key: 'diagnose', label: '持仓诊断', icon: <PieChart size={14} />, desc: '当前组合的体检报告' },
    { key: 'rebalance', label: '调仓推演', icon: <GitCompareArrows size={14} />, desc: '改了之后会怎样' },
  ]
  return (
    <div style={{
      display: 'inline-flex', gap: 4, padding: 4, borderRadius: 12,
      background: 'var(--gr-border-light)', marginBottom: 18,
    }}>
      {options.map((o) => {
        const active = mode === o.key
        return (
          <button
            key={o.key}
            onClick={() => onChange(o.key)}
            style={{
              display: 'flex', alignItems: 'center', gap: 7,
              padding: '8px 20px', borderRadius: 9, border: 'none', cursor: 'pointer',
              fontSize: 13, fontWeight: active ? 700 : 500,
              background: active ? 'var(--gr-card)' : 'transparent',
              color: active ? 'var(--gr-text)' : 'var(--gr-text-tertiary)',
              boxShadow: active ? 'var(--gr-card-shadow)' : 'none',
              transition: 'all 0.15s',
            }}
          >
            {o.icon}
            {o.label}
            <span style={{ fontSize: 10, fontWeight: 400, color: 'var(--gr-text-tertiary)' }}>{o.desc}</span>
          </button>
        )
      })}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   主页面
   ═══════════════════════════════════════════════════════════════════════════ */
export default function PortfolioDiagnosisPage() {
  const identitySnapshot = useSyncExternalStore(subscribeIdentityChange, getIdentitySnapshot, getIdentitySnapshot)
  const { epoch: sessionEpoch, identityState, reauthRequired, switchPhase, switchError } = identitySnapshot
  const ready = diagnosisMock || Boolean(demoUserId) || identityState === 'known'
  const session = useQuery({
    queryKey: ['diagnosis-session'],
    queryFn: ensureSession,
    enabled: !diagnosisMock && (ready || identitySnapshot.lastKind === null),
    networkMode: 'always',
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  useEffect(() => {
    if (ready && session.isSuccess) void trackDiagnosis('diagnosis.entry_viewed')
  }, [ready, session.isSuccess])
  const busy = useIsMutating({ mutationKey: ['diagnosis', sessionEpoch] }) > 0
  const [mode, setMode] = useState<Mode>('diagnose')
  const [draft, setDraft] = useState<{ epoch: number; rows: HoldingRow[] }>({ epoch: sessionEpoch, rows: [] })
  const [actionError, setActionError] = useState('')
  const draftRef = useRef(draft)
  const reauthStashRef = useRef<{ opId: number | null; rows: HoldingRow[] } | null>(null)

  // 逐次接收身份事件，避免 React 合并渲染时跳过 switching 或外部切号。
  useLayoutEffect(() => subscribeIdentityChange((snap) => {
    let rows: HoldingRow[] = []
    const stash = reauthStashRef.current
    if (snap.lastKind === 'reauth_required') {
      reauthStashRef.current = { opId: null, rows: draftRef.current.rows }
    } else if (snap.lastKind === 'explicit_guest_switch') {
      if (snap.switchPhase === 'switching' && stash) stash.opId = snap.switchOpId
      if (snap.switchPhase === 'succeeded') {
        if (stash?.opId === snap.switchOpId) rows = stash.rows
        reauthStashRef.current = null
      }
    } else {
      reauthStashRef.current = null
    }
    draftRef.current = { epoch: snap.epoch, rows }
    setDraft(draftRef.current)
    setActionError('')
  }), [])

  const holdings = draft.epoch === sessionEpoch ? draft.rows : []
  const setHoldings = (rows: HoldingRow[]) => {
    if (getIdentitySnapshot().epoch !== sessionEpoch || draftRef.current.epoch !== sessionEpoch) return
    draftRef.current = { epoch: sessionEpoch, rows }
    setDraft(draftRef.current)
  }
  const start: BoundAction = (action) => {
    try {
      if (draft.epoch !== sessionEpoch) throw new SessionChangedError()
      const binding = captureRequestBinding(sessionEpoch)
      setActionError('')
      action(binding)
    } catch (error) {
      setActionError(formatApiError(error))
    }
  }
  const modeProps = { holdings, setHoldings, sessionEpoch, start }

  return (
    <div style={{ width: '100%', maxWidth: 960, margin: '0 auto', padding: '28px 24px 80px' }}>
      <div style={{ marginBottom: 16 }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: 'var(--gr-text)', margin: '0 0 6px' }}>
          持仓工作台
        </h1>
        <p style={{ fontSize: 12, color: 'var(--gr-text-tertiary)', margin: 0 }}>
          查看持仓分布与风险来源，比较调仓前后的变化。
        </p>
      </div>

      {allowGuest && switchPhase === 'failed' ? (
        <p role="alert" className="my-4 text-sm text-red-700">
          {switchError || '切换内测游客失败'}<SwitchGuestAction retry onError={setActionError} />
        </p>
      ) : switchPhase === 'switching' ? (
        <p role="status">正在切换内测游客…</p>
      ) : reauthRequired ? (
        <p role="alert" className="my-4 text-sm text-red-700">
          请重新登录后继续使用持仓诊断<SwitchGuestAction onError={setActionError} />
        </p>
      ) : !ready && session.isFetching ? (
        <p role="status" className="mb-4 text-sm">正在建立会话…</p>
      ) : !ready ? (
        <p role="alert" className="my-4 text-sm text-red-700">
          {session.error ? formatApiError(session.error) : '会话已变更，请重新建立会话'}
          <button className="ml-3 underline" onClick={() => void session.refetch()}>重试</button>
        </p>
      ) : null}
      {actionError && <p role="alert" className="my-4 text-sm text-red-700">{actionError}</p>}
      <fieldset disabled={busy || !ready} className="min-w-0">
        <ModeSwitch mode={mode} onChange={setMode} />
        {mode === 'diagnose' ? (
          <DiagnoseMode key={`diagnose-${sessionEpoch}`} {...modeProps} />
        ) : (
          <RebalanceMode key={`rebalance-${sessionEpoch}`} {...modeProps} />
        )}
      </fieldset>
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   Mode 1 · 持仓诊断
   ═══════════════════════════════════════════════════════════════════════════ */
function DiagnoseMode({ holdings, setHoldings, sessionEpoch, start }: ModeProps) {
  const [result, setResult] = useState<DiagnosisResult | null>(null)
  const [pendingSnapshot, setPendingSnapshot] = useState<{ id: string; epoch: number } | null>(null)
  const pendingSnapshotId = pendingSnapshot?.epoch === sessionEpoch ? pendingSnapshot.id : null
  const [batchFeedback, setBatchFeedback] = useState<BatchFeedback[]>([])
  const resultsRef = useRef<HTMLDivElement>(null)
  const reportQuery = useDiagnosisReport(result, sessionEpoch)

  const diagnoseMut = useMutation({
    onMutate: () => setResult(null),
    mutationKey: ['diagnosis', sessionEpoch],
    networkMode: 'always',
    mutationFn: ({ req, binding }: BoundVariables & { req: SnapshotRequest }) =>
      runDiagnosis(req, {
        existingSnapshotId: pendingSnapshotId ?? undefined,
        onAccepted: (id) => setPendingSnapshot({ id, epoch: sessionEpoch }),
      }, binding),
    onSuccess: (data) => {
      setPendingSnapshot(null)
      setResult(data)
      setTimeout(() => resultsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 100)
    },
    onError: (error) => {
      if (isUnrecoverableSnapshotError(error)) setPendingSnapshot(null)
    },
  })

  const run = () => {
    const items = toHoldingItems(holdings)
    if (!items.length) return
    const req: SnapshotRequest = {
      plans: [{ plan_id: 'p1', holdings: items }],
      intent: items.length === 1 ? 'single_instrument' : 'single_portfolio',
    }
    start(binding => diagnoseMut.mutate({ req, binding }))
  }

  /* 示例组合：通过搜索接口逐只解析，不依赖本地全量标的池 */
  const example = useMutation({
    mutationKey: ['diagnosis', sessionEpoch],
    networkMode: 'always',
    mutationFn: async ({ symbols, binding }: BoundVariables & { symbols: string[] }) => {
      assertRequestBinding(binding)
      void trackDiagnosis('diagnosis.input_started')
      const rows: HoldingRow[] = []
      for (const symbol of symbols) {
        assertRequestBinding(binding)
        const hit = bestMatch(symbol, await searchSymbols(symbol, binding))
        assertRequestBinding(binding)
        if (!hit || hit.symbol !== symbol) throw new Error(`未找到示例标的 ${symbol}`)
        rows.push(newHolding(hit))
      }
      return rows
    },
    onSuccess: (rows, { binding }) => {
      assertRequestBinding(binding)
      setHoldings(rows)
      setBatchFeedback([])
      setPendingSnapshot(null)
      setResult(null)
      diagnoseMut.reset()
    },
  })
  const exampleLoading = example.isPending

  const validCount = holdings.filter((h) => h.weight > 0).length

  return (
    <div>
      <div style={cardStyle}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 14, flexWrap: 'wrap', gap: 8 }}>
          <div>
            <div style={{ fontSize: 14, fontWeight: 700, color: 'var(--gr-text)' }}>我的持仓</div>
            <div style={{ fontSize: 11, color: 'var(--gr-text-tertiary)', marginTop: 2 }}>
              搜索或批量粘贴添加标的；权重无需凑满，按归一化处理
            </div>
          </div>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
            <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)' }}>快速体验：</span>
            {EXAMPLES.map((ex) => (
              <button
                key={ex.key}
                title={ex.desc}
                disabled={exampleLoading}
                onClick={() => start(binding => example.mutate({ symbols: ex.symbols, binding }))}
                style={{
                  fontSize: 10, padding: '5px 10px', borderRadius: 7, cursor: 'pointer',
                  border: '1px solid var(--gr-border)', background: 'var(--gr-card)',
                  color: 'var(--gr-text-secondary)', fontWeight: 600,
                  opacity: exampleLoading ? 0.5 : 1,
                }}
              >
                {ex.key} · {ex.title}
              </button>
            ))}
          </div>
        </div>

        {example.error && (
          <p role="alert" className="text-xs text-red-700">
            示例加载失败，{formatApiError(example.error)}
          </p>
        )}
        <HoldingsEditor sessionEpoch={sessionEpoch} start={start}
          rows={holdings}
          onChange={(rows) => { setHoldings(rows); setPendingSnapshot(null); setResult(null); diagnoseMut.reset() }}
          feedbackState={[batchFeedback, setBatchFeedback]}
        />
      </div>

      <button
        onClick={run}
        disabled={diagnoseMut.isPending || validCount === 0}
        style={{
          width: '100%', marginTop: 14, padding: '14px', borderRadius: 12,
          fontSize: 14, fontWeight: 800, letterSpacing: '0.03em',
          color: '#fff', cursor: 'pointer', border: 'none',
          background: 'var(--gr-red)',
          boxShadow: '0 4px 16px rgba(232,71,63,0.25)',
          opacity: diagnoseMut.isPending || validCount === 0 ? 0.5 : 1,
          transition: 'all 0.15s',
        }}
      >
        <Sparkles size={15} style={{ verticalAlign: -2, marginRight: 6 }} />
        {diagnoseMut.isPending
          ? (pendingSnapshotId ? '正在重试读取诊断结果…' : '正在计算诊断…')
          : (pendingSnapshotId ? '重试读取诊断结果' : '开始持仓诊断')}
      </button>
      {diagnoseMut.isError && (
        <p role="alert" style={{ fontSize: 11, color: 'var(--gr-red)', marginTop: 8 }}>
          {pendingSnapshotId
            ? `诊断任务已创建，但读取结果失败：${formatApiError(diagnoseMut.error)}（点击上方按钮可直接重试读取，不会重复提交）`
            : `诊断失败：${formatApiError(diagnoseMut.error)}`}
          {pendingSnapshotId && (
            <button
              type="button"
              className="ml-2 underline cursor-pointer"
              onClick={() => { setPendingSnapshot(null); diagnoseMut.reset() }}
            >
              放弃旧任务并重新提交
            </button>
          )}
        </p>
      )}

      {diagnoseMut.isPending && (
        <div style={{ marginTop: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
          {[140, 260, 220].map((h, i) => (
            <div key={i} className="skeleton" style={{ height: h, borderRadius: 12 }} />
          ))}
        </div>
      )}

      {result && !diagnoseMut.isPending && (
        <div ref={resultsRef} style={{ scrollMarginTop: 16 }}>
          <ReportView
            result={result}
            loading={reportQuery.isFetching}
            error={reportQuery.error}
            onRetry={() => void reportQuery.refetch()}
          />
          <BatchNotice feedback={batchFeedback} />

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 16 }}>
            <button
              onClick={() => { setResult(null); window.scrollTo({ top: 0, behavior: 'smooth' }) }}
              style={{
                display: 'flex', alignItems: 'center', gap: 6,
                fontSize: 11, padding: '7px 14px', borderRadius: 8, cursor: 'pointer',
                border: '1px solid var(--gr-border)', background: 'var(--gr-card)',
                color: 'var(--gr-text-secondary)', fontWeight: 600,
              }}
            >
              <Trash2 size={13} /> 清空结果重新诊断
            </button>
          </div>

          <DiagnosisReport result={result} report={reportQuery.data} reportLoading={reportQuery.isFetching} />
        </div>
      )}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   Mode 2 · 调仓推演（before/after 两 plan，契约 intent 自动判定）
   ═══════════════════════════════════════════════════════════════════════════ */
function RebalanceMode({ holdings, setHoldings, sessionEpoch, start }: ModeProps) {
  const [after, setAfter] = useState<HoldingRow[] | null>(null) // null = 尚未复制
  const [result, setResult] = useState<DiagnosisResult | null>(null)
  const [pendingSnapshot, setPendingSnapshot] = useState<{ id: string; epoch: number } | null>(null)
  const pendingSnapshotId = pendingSnapshot?.epoch === sessionEpoch ? pendingSnapshot.id : null

  const afterRows = after ?? holdings
  const reportQuery = useDiagnosisReport(result, sessionEpoch)

  const compareMut = useMutation({
    onMutate: () => setResult(null),
    mutationKey: ['diagnosis', sessionEpoch],
    networkMode: 'always',
    mutationFn: ({ binding }: BoundVariables) => {
      const beforeItems = toHoldingItems(holdings)
      const afterItems = toHoldingItems(afterRows)
      if (!beforeItems.length) throw new Error('调整前持仓不能为空')
      if (!afterItems.length) throw new Error('调整后持仓不能为空')
      const beforeSymbols = new Set(beforeItems.map((item) => item.symbol))
      const sameHoldingSet = beforeItems.length === afterItems.length
        && afterItems.every((item) => beforeSymbols.has(item.symbol))
      const req: SnapshotRequest = {
        plans: [
          { plan_id: 'before', label: '调整前', holdings: beforeItems },
          { plan_id: 'after', label: '调整后', holdings: afterItems },
        ],
        // 后端实测：只调权重走 amount；持仓集合有增删才走 holding。
        intent: sameHoldingSet ? 'rebalance_amount' : 'rebalance_holding',
      }
      return runDiagnosis(req, {
        existingSnapshotId: pendingSnapshotId ?? undefined,
        onAccepted: (id) => setPendingSnapshot({ id, epoch: sessionEpoch }),
      }, binding)
    },
    onSuccess: (data) => {
      setPendingSnapshot(null)
      setResult(data)
    },
    onError: (error) => {
      if (isUnrecoverableSnapshotError(error)) setPendingSnapshot(null)
    },
  })

  const validBefore = holdings.filter((h) => h.weight > 0).length
  const validAfter = afterRows.filter((h) => h.weight > 0).length
  const beforeTotal = holdings.reduce((s, r) => s + r.weight, 0)

  return (
    <div>
      {validBefore === 0 && (
        <div style={{ ...cardStyle, textAlign: 'center', padding: '40px 20px' }}>
          <div style={{ fontSize: 13, fontWeight: 700, color: 'var(--gr-text)', marginBottom: 6 }}>
            先建立你的当前持仓
          </div>
          <p style={{ fontSize: 11, color: 'var(--gr-text-tertiary)', margin: 0, lineHeight: 1.8 }}>
            调仓推演以「当前持仓」为调整前基准。请在下方添加持仓，或切回「持仓诊断」用示例组合快速体验。
          </p>
        </div>
      )}

      {/* 调整前（当前持仓，可编辑） */}
      <div style={{ ...cardStyle, marginBottom: 14 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginBottom: 12 }}>
          <span style={{
            fontSize: 10, fontWeight: 700, padding: '3px 8px', borderRadius: 5,
            background: 'var(--gr-bg)', color: 'var(--gr-text-secondary)',
            border: '1px solid var(--gr-border-light)',
          }}>调整前</span>
          <span style={{ fontSize: 13, fontWeight: 700, color: 'var(--gr-text)' }}>当前持仓</span>
          <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)' }}>
            {validBefore} 只 · 与「持仓诊断」共用同一份持仓
          </span>
        </div>
        {validBefore > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {holdings.filter((h) => h.weight > 0).map((h) => (
              <span key={h.symbol} style={{
                fontSize: 11, padding: '5px 10px', borderRadius: 7,
                background: 'var(--gr-bg)', border: '1px solid var(--gr-border-light)',
                color: 'var(--gr-text-secondary)', fontVariantNumeric: 'tabular-nums',
              }}>
                {h.name} <b style={{ color: 'var(--gr-text)' }}>
                  {beforeTotal > 0 ? `${((h.weight / beforeTotal) * 100).toFixed(0)}%` : '-'}
                </b>
              </span>
            ))}
          </div>
        )}
        <div style={{ marginTop: 12 }}>
          <HoldingsEditor sessionEpoch={sessionEpoch} start={start}
            rows={holdings}
            onChange={(rows) => { setHoldings(rows); setAfter(null); setPendingSnapshot(null); setResult(null); compareMut.reset() }}
          />
        </div>
      </div>

      {/* 调整后 */}
      <div style={{ ...cardStyle, opacity: validBefore === 0 ? 0.55 : 1 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginBottom: 12 }}>
          <span style={{
            fontSize: 10, fontWeight: 700, padding: '3px 8px', borderRadius: 5,
            background: 'var(--gr-red-light)', color: 'var(--gr-red)',
            border: '1px solid var(--gr-red-border)',
          }}>调整后</span>
          <span style={{ fontSize: 13, fontWeight: 700, color: 'var(--gr-text)' }}>推演组合</span>
          <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)' }}>
            默认复制当前持仓，在此基础上增删改
          </span>
        </div>
        <HoldingsEditor sessionEpoch={sessionEpoch} start={start}
          rows={afterRows}
          onChange={(rows) => { setAfter(rows); setPendingSnapshot(null); setResult(null); compareMut.reset() }}
        />
      </div>

      <button
        onClick={() => start(binding => compareMut.mutate({ binding }))}
        disabled={compareMut.isPending || validBefore === 0 || validAfter === 0}
        style={{
          width: '100%', marginTop: 14, padding: '14px', borderRadius: 12,
          fontSize: 14, fontWeight: 800, letterSpacing: '0.03em',
          color: '#fff', cursor: 'pointer', border: 'none',
          background: 'var(--gr-red)',
          boxShadow: '0 4px 16px rgba(232,71,63,0.25)',
          opacity: compareMut.isPending || validBefore === 0 || validAfter === 0 ? 0.5 : 1,
        }}
      >
        <GitCompareArrows size={15} style={{ verticalAlign: -2, marginRight: 6 }} />
        {compareMut.isPending
          ? (pendingSnapshotId ? '正在重试读取推演结果…' : '推演计算中…')
          : (pendingSnapshotId ? '重试读取推演结果' : '运行调仓推演')}
      </button>
      {compareMut.isError && (
        <p role="alert" style={{ fontSize: 11, color: 'var(--gr-red)', marginTop: 8 }}>
          {pendingSnapshotId
            ? `推演任务已创建，但读取结果失败：${formatApiError(compareMut.error)}（点击上方按钮可直接重试读取，不会重复提交）`
            : `推演失败：${formatApiError(compareMut.error)}`}
          {pendingSnapshotId && (
            <button
              type="button"
              className="ml-2 underline cursor-pointer"
              onClick={() => { setPendingSnapshot(null); compareMut.reset() }}
            >
              放弃旧任务并重新提交
            </button>
          )}
        </p>
      )}

      {/* 推演结果：before/after 已作为两个独立 plan 提交，展示调整后报告。 */}
      {result && (
        <div className="fade-in" style={{ marginTop: 16 }}>
          <ReportView
            result={result}
            loading={reportQuery.isFetching}
            error={reportQuery.error}
            onRetry={() => void reportQuery.refetch()}
          />
          <ComparisonCard result={result} />
          <h2 className="mt-5 font-bold">调整后组合 · 诊断报告</h2>
          <DiagnosisReport result={result} report={reportQuery.data} reportLoading={reportQuery.isFetching} planId="after" showPublicationAlert={false} />
        </div>
      )}
    </div>
  )
}
