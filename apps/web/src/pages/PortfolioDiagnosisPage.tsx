/* 持仓诊断页。
 *
 * 交互结构沿用 2026-07-29 版（搜索 + 批量导入 + 双 mode），数据层按
 * Apifox 2.0.0 提交 plans[].holdings + intent，并消费 ready/unavailable/failed
 * 三态结果。仅后端网络错误或 5xx 时降级浏览器 mock，业务错误如实展示。
 * 调仓推演使用 before/after 两个 plan；分享仍属于 P2 预留能力。
 */

import { useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, keepPreviousData } from '@tanstack/react-query'
import { Search, X, ClipboardPaste, Sparkles, GitCompareArrows, PieChart, Trash2 } from 'lucide-react'
import { runDiagnosis, searchSymbols } from '@/api/diagnosis'
import type {
  DiagnosisResult,
  SnapshotRequest,
  SymbolSuggestion,
} from '@/types/diagnosis'
import DiagnosisReport from '@/components/portfolio/DiagnosisReport'

/* ─── 类型 ───────────────────────────────────────────────────────────────── */
interface HoldingRow {
  instrument_id: number
  symbol: string
  name: string
  industry: string
  weight: number
}

interface BatchFeedback {
  token: string
  status: 'added' | 'duplicate' | 'unknown'
  name?: string
}

type Mode = 'diagnose' | 'rebalance'

/* 离线 mock 提示徽标 */
function MockBadge() {
  return (
    <div style={{
      borderRadius: 10, padding: '8px 14px', marginTop: 16,
      background: 'var(--gr-orange-light)', border: '1px solid #FDE68A',
      fontSize: 11, color: '#92400E',
    }}>
      离线 Mock 模式：后端 API 未连接，当前结果为浏览器内置行情快照（2026-07-29）本地计算。后端上线后自动切换。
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

/* 从搜索结果中取最佳匹配：精确代码/名称/拼音优先 */
function bestMatch(token: string, list: SymbolSuggestion[]): SymbolSuggestion | null {
  if (!list.length) return null
  const kw = token.toLowerCase()
  return (
    list.find((u) => u.symbol.toLowerCase() === kw) ??
    list.find((u) => u.symbol.split('.')[0] === token) ??
    list.find((u) => u.name === token) ??
    list.find((u) => (u.pinyin ?? '').toLowerCase() === kw) ??
    list[0]
  )
}

/** 持仓行 → 契约 HoldingItem；诊断计算只提交 symbol + weight。 */
function toHoldingItems(rows: HoldingRow[]) {
  return rows.filter((r) => r.weight > 0).map((r) => ({ symbol: r.symbol, weight: String(r.weight) }))
}

/* ═══════════════════════════════════════════════════════════════════════════
   标的搜索框（服务端搜索，适配全市场量级）
   ═══════════════════════════════════════════════════════════════════════════ */
function SymbolSearch({ onAdd, exclude, placeholder }: {
  onAdd: (u: SymbolSuggestion) => void
  exclude: Set<string>
  placeholder?: string
}) {
  const [keyword, setKeyword] = useState('')
  const [dropOpen, setDropOpen] = useState(false)

  const { data: suggestions = [], isFetching } = useQuery({
    queryKey: ['diagnosis-symbol-search', keyword.trim()],
    queryFn: () => searchSymbols(keyword.trim()),
    enabled: keyword.trim().length > 0,
    staleTime: 60 * 1000,
    placeholderData: keepPreviousData,
  })

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 220 }}>
      <Search size={14} style={{
        position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)',
        color: 'var(--gr-text-tertiary)',
      }} />
      <input
        value={keyword}
        onChange={(e) => { setKeyword(e.target.value); setDropOpen(true) }}
        onFocus={() => setDropOpen(true)}
        onBlur={() => setTimeout(() => setDropOpen(false), 150)}
        placeholder={placeholder ?? '搜索代码 / 简称 / 拼音首字母，如 600519、茅台、gzmt'}
        style={{ ...inputStyle, width: '100%', paddingLeft: 30, boxSizing: 'border-box' }}
      />
      {dropOpen && keyword.trim().length > 0 && (
        <div style={{
          position: 'absolute', top: '100%', left: 0, right: 0, zIndex: 30, marginTop: 4,
          background: 'var(--gr-card)', border: '1px solid var(--gr-border)',
          borderRadius: 10, boxShadow: 'var(--gr-card-shadow-hover)', overflow: 'hidden',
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
                <span style={{ fontSize: 10, color: 'var(--gr-text-tertiary)' }}>{u.industry}</span>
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
          {suggestions.length === 0 && !isFetching && (
            <div style={{ padding: '10px 12px', fontSize: 11, color: 'var(--gr-text-tertiary)' }}>
              未找到匹配标的（当前覆盖主要 A 股，全市场行情库接入中）
            </div>
          )}
          {isFetching && (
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
function HoldingsEditor({ rows, onChange, onUnresolved }: {
  rows: HoldingRow[]
  onChange: (rows: HoldingRow[]) => void
  onUnresolved?: (symbols: string[]) => void
}) {
  const [batchOpen, setBatchOpen] = useState(false)
  const [batchText, setBatchText] = useState('')
  const [batchFeedback, setBatchFeedback] = useState<BatchFeedback[]>([])
  const [batchRunning, setBatchRunning] = useState(false)

  const selected = useMemo(() => new Set(rows.map((r) => r.symbol)), [rows])
  const totalWeight = rows.reduce((s, r) => s + r.weight, 0)

  const addRow = (u: SymbolSuggestion) => {
    if (selected.has(u.symbol)) return
    onChange([...rows, { instrument_id: u.instrument_id, symbol: u.symbol, name: u.name, industry: u.industry ?? '-', weight: 1 }])
  }

  const removeRow = (symbol: string) => onChange(rows.filter((r) => r.symbol !== symbol))

  const setWeight = (symbol: string, w: number) =>
    onChange(rows.map((r) => (r.symbol === symbol ? { ...r, weight: w } : r)))

  /* 批量导入：逐 token 调搜索接口识别，全市场量级下同样成立 */
  const runBatchImport = async () => {
    const tokens = batchText.split(/[,，、;；\s\n]+/).map((t) => t.trim()).filter(Boolean)
    if (!tokens.length) return
    setBatchRunning(true)
    const feedback: BatchFeedback[] = []
    let next = [...rows]
    for (const token of tokens) {
      try {
        const hit = bestMatch(token, await searchSymbols(token))
        if (!hit) {
          feedback.push({ token, status: 'unknown' })
        } else if (next.some((r) => r.symbol === hit.symbol)) {
          feedback.push({ token, status: 'duplicate', name: hit.name })
        } else {
          next = [...next, { instrument_id: hit.instrument_id, symbol: hit.symbol, name: hit.name, industry: hit.industry ?? '-', weight: 1 }]
          feedback.push({ token, status: 'added', name: hit.name })
        }
      } catch {
        feedback.push({ token, status: 'unknown' })
      }
    }
    onChange(next)
    setBatchFeedback(feedback)
    onUnresolved?.(feedback.filter((f) => f.status === 'unknown').map((f) => f.token))
    setBatchRunning(false)
  }

  return (
    <div>
      {/* 搜索 + 批量导入 */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 14, flexWrap: 'wrap' }}>
        <SymbolSearch onAdd={addRow} exclude={selected} />
        <button
          onClick={() => { setBatchOpen((v) => !v); setBatchFeedback([]) }}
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
            批量导入标的
          </div>
          <textarea
            value={batchText}
            onChange={(e) => setBatchText(e.target.value)}
            placeholder={'粘贴代码 / 简称 / 拼音首字母，用逗号、空格或换行分隔。无法识别的条目将逐条反馈并跳过。\n例如：600519, 300750, 平安, gzmt'}
            style={{
              ...inputStyle, width: '100%', minHeight: 72, resize: 'vertical',
              boxSizing: 'border-box', background: 'var(--gr-card)', lineHeight: 1.7,
            }}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 8 }}>
            <button
              onClick={runBatchImport}
              disabled={batchRunning}
              style={{
                padding: '7px 16px', borderRadius: 8, fontSize: 12, fontWeight: 600,
                cursor: 'pointer', border: 'none', background: 'var(--gr-text)', color: '#fff',
                opacity: batchRunning ? 0.5 : 1,
              }}
            >
              {batchRunning ? '识别中…' : '识别并加入（等权）'}
            </button>
          </div>
          {batchFeedback.length > 0 && (
            <div style={{ marginTop: 10, display: 'flex', flexDirection: 'column', gap: 4 }}>
              {batchFeedback.map((f) => (
                <div key={f.token} style={{ fontSize: 11, color: 'var(--gr-text-secondary)' }}>
                  {f.status === 'added' && <span style={{ color: 'var(--gr-green)' }}>✓ 已识别 · {f.name}</span>}
                  {f.status === 'duplicate' && <span style={{ color: 'var(--gr-orange)' }}>· {f.name} 组合中已存在，忽略重复</span>}
                  {f.status === 'unknown' && <span style={{ color: 'var(--gr-red)' }}>✕ 「{f.token}」未识别该证券代码/名称，已跳过</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 已选持仓表 */}
      {rows.length > 0 ? (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr style={{ borderBottom: '1px solid var(--gr-border-light)' }}>
                {['标的', '行业', '权重', '占比(归一化)', ''].map((h) => (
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
                      <span style={{
                        fontSize: 10, padding: '2px 8px', borderRadius: 4, fontWeight: 600,
                        background: 'var(--gr-blue-light)', color: 'var(--gr-blue)', whiteSpace: 'nowrap',
                      }}>{r.industry}</span>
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
          支持代码 / 简称 / 拼音首字母识别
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
  const [mode, setMode] = useState<Mode>('diagnose')
  const [holdings, setHoldings] = useState<HoldingRow[]>([])

  return (
    <div style={{ maxWidth: 960, margin: '0 auto', padding: '28px 24px 80px' }}>
      <div style={{ marginBottom: 16 }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: 'var(--gr-text)', margin: '0 0 6px' }}>
          持仓工作台
        </h1>
        <p style={{ fontSize: 12, color: 'var(--gr-text-tertiary)', margin: 0 }}>
          组合画像 · 分散度真相 · 风险画像 · 调仓推演 — 基于真实日线行情的量化分析
        </p>
      </div>

      <ModeSwitch mode={mode} onChange={setMode} />

      {mode === 'diagnose' ? (
        <DiagnoseMode holdings={holdings} setHoldings={setHoldings} />
      ) : (
        <RebalanceMode holdings={holdings} setHoldings={setHoldings} />
      )}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   Mode 1 · 持仓诊断
   ═══════════════════════════════════════════════════════════════════════════ */
function DiagnoseMode({ holdings, setHoldings }: {
  holdings: HoldingRow[]
  setHoldings: (rows: HoldingRow[]) => void
}) {
  const [result, setResult] = useState<DiagnosisResult | null>(null)
  const [exampleLoading, setExampleLoading] = useState(false)
  const [unresolvedSymbols, setUnresolvedSymbols] = useState<string[]>([])
  const resultsRef = useRef<HTMLDivElement>(null)

  const diagnoseMut = useMutation({
    mutationFn: runDiagnosis,
    onSuccess: (data) => {
      setResult(data)
      setTimeout(() => resultsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 100)
    },
  })

  const run = () => {
    const items = toHoldingItems(holdings)
    if (!items.length) return
    const req: SnapshotRequest = {
      plans: [{ plan_id: 'p1', holdings: items }],
      intent: items.length === 1 ? 'single_instrument' : 'single_portfolio',
    }
    diagnoseMut.mutate(req)
  }

  /* 示例组合：通过搜索接口逐只解析，不依赖本地全量标的池 */
  const loadExample = async (symbols: string[]) => {
    setExampleLoading(true)
    const rows: HoldingRow[] = []
    for (const s of symbols) {
      try {
        const hit = bestMatch(s, await searchSymbols(s))
        if (hit) rows.push({ instrument_id: hit.instrument_id, symbol: hit.symbol, name: hit.name, industry: hit.industry ?? '-', weight: 1 })
      } catch { /* 忽略单只失败 */ }
    }
    setHoldings(rows)
    setExampleLoading(false)
  }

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
                onClick={() => loadExample(ex.symbols)}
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

        <HoldingsEditor rows={holdings} onChange={setHoldings} onUnresolved={setUnresolvedSymbols} />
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
        {diagnoseMut.isPending ? '正在计算诊断…' : '开始持仓诊断'}
      </button>
      {diagnoseMut.isError && (
        <p style={{ fontSize: 11, color: 'var(--gr-red)', marginTop: 8 }}>
          诊断失败：{(diagnoseMut.error as Error).message}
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
          {result.mock && <MockBadge />}
          {unresolvedSymbols.length > 0 && (
            <div style={{
              marginTop: 16, borderRadius: 10, padding: '10px 14px',
              background: 'var(--gr-orange-light)', border: '1px solid #FDE68A',
              fontSize: 11, color: '#92400E',
            }}>
              {unresolvedSymbols.map((s) => (
                <div key={s}>「{s}」未能识别，已跳过</div>
              ))}
            </div>
          )}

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

          <DiagnosisReport result={result} />
        </div>
      )}
    </div>
  )
}

/* ═══════════════════════════════════════════════════════════════════════════
   Mode 2 · 调仓推演（before/after 两 plan，契约 intent 自动判定）
   ═══════════════════════════════════════════════════════════════════════════ */
function RebalanceMode({ holdings, setHoldings }: {
  holdings: HoldingRow[]
  setHoldings: (rows: HoldingRow[]) => void
}) {
  const [after, setAfter] = useState<HoldingRow[] | null>(null) // null = 尚未复制
  const [result, setResult] = useState<DiagnosisResult | null>(null)

  const afterRows = after ?? holdings

  const compareMut = useMutation({
    mutationFn: () => {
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
      return runDiagnosis(req)
    },
    onSuccess: setResult,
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
          <HoldingsEditor rows={holdings} onChange={(rows) => { setHoldings(rows); setAfter(null); setResult(null) }} />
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
        <HoldingsEditor rows={afterRows} onChange={setAfter} />
      </div>

      <button
        onClick={() => compareMut.mutate()}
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
        {compareMut.isPending ? '推演计算中…' : '运行调仓推演'}
      </button>
      {compareMut.isError && (
        <p style={{ fontSize: 11, color: 'var(--gr-red)', marginTop: 8 }}>
          推演失败：{(compareMut.error as Error).message}
        </p>
      )}

      {/* 推演结果：before/after 已作为两个独立 plan 提交，展示调整后报告。 */}
      {result && (
        <div className="fade-in" style={{ marginTop: 16 }}>
          {result.mock && <MockBadge />}
          <div style={cardStyle}>
            <div style={{ fontSize: 13, fontWeight: 700, color: 'var(--gr-text)', marginBottom: 4 }}>
              调整后组合 · 诊断报告
            </div>
            <p style={{ fontSize: 11, color: 'var(--gr-text-tertiary)', margin: 0 }}>
              已按 {result.resolved_intent} 同时提交调整前与调整后两个方案；下方展示 after 方案结果。
            </p>
          </div>
          <DiagnosisReport result={result} planId="after" />
        </div>
      )}
    </div>
  )
}
