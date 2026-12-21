/** 持仓诊断报告按方案展示三态指标，数据与口径均取自快照。 */
import { Fragment } from 'react'
import { diagnosisMock } from '@/api/auth'
import type {
  CalculationHolding,
  DiagnosisResult,
  DrawdownDetail,
  ExposureMetrics,
  HoldingRiskComparisonBlock,
  InstrumentBeta,
  InstrumentFactRow,
  InstrumentFactsBlock,
  MetricValue,
  PeriodComparison,
  PlanResult,
  ReportResponse,
  RiskSourceShare,
  SectionResult,
  TopNItem,
} from '@/types/diagnosis'
import {
  findComparisonBlock,
  resolveCorrelationMatrix,
  metricValue,
  pickTopN,
  resolveMethodMetric,
  sectionValue,
} from '@/types/diagnosis'
import { IndustryLabel, IndustryTable, StockTable } from '@/components/diagnosis/HoldingsReport'
import PortfolioEquityChart from './PortfolioEquityChart'

const pct = (x: number, d = 1) => `${(x * 100).toFixed(d)}%`
const num = (x: number, d = 2) => x.toFixed(d)
const CHART_COLORS = ['#E8473F', '#3B82F6', '#F59E0B', '#22C55E', '#8B5CF6', '#06B6D4', '#EC4899', '#84CC16']

function Card({ children, style }: { children: React.ReactNode; style?: React.CSSProperties }) {
  return (
    <div style={{
      borderRadius: 12, background: 'var(--gr-card)',
      border: '1px solid var(--gr-border-light)',
      boxShadow: 'var(--gr-card-shadow)', padding: '18px 20px', ...style,
    }}>
      {children}
    </div>
  )
}

function SectionTitle({ no, title, sub }: { no: string; title: string; sub: string }) {
  return (
    <div style={{ margin: '26px 0 12px' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 8 }}>
        <span style={{ fontSize: 10, fontWeight: 700, color: 'var(--gr-red)', letterSpacing: '0.06em' }}>{no}</span>
        <span style={{ fontSize: 15, fontWeight: 700, color: 'var(--gr-text)' }}>{title}</span>
      </div>
      <div style={{ fontSize: 11, color: 'var(--gr-text-tertiary)', marginTop: 2 }}>{sub}</div>
    </div>
  )
}

function SectionPlaceholder({ section }: { section: SectionResult<unknown> }) {
  if (section.status === 'ready') return null
  const failed = section.status === 'failed'
  return (
    <div style={{
      borderRadius: 10, padding: '14px 16px', fontSize: 11, lineHeight: 1.7,
      border: '1px dashed var(--gr-border)', background: 'var(--gr-bg)',
      color: 'var(--gr-text-tertiary)',
    }}>
      <b>{failed ? '本节计算失败' : '本节不可用'}</b>
      <span style={{ marginLeft: 8 }}>
        {failed ? section.error.message : `${section.reason_code}：${section.reason}`}
      </span>
    </div>
  )
}

/** 分节不可用时生成同原因的指标占位，不渲染估算值。 */
function sectionMetric<T, V>(
  section: SectionResult<T> | null | undefined,
  pick: (value: T) => MetricValue<V>,
): MetricValue<V> {
  if (section?.status === 'ready') return pick(section.value)
  if (section?.status === 'unavailable') {
    return { status: 'unavailable', reason_code: section.reason_code, reason: section.reason }
  }
  return {
    status: 'unavailable',
    reason_code: 'feature_not_available',
    reason: section?.status === 'failed' ? section.error.message : '数据缺失',
  }
}

function DegradedBadge({ metric }: { metric: MetricValue<unknown> }) {
  if (metric.status !== 'degraded') return null
  return (
    <span
      title={`降级（口径：${metric.method}，原因：${metric.reason}）`}
      style={{
        fontSize: 9, fontWeight: 700, padding: '1px 6px', borderRadius: 4,
        background: 'var(--gr-orange-light)', color: '#92400E',
        border: '1px solid #FDE68A', cursor: 'help', whiteSpace: 'nowrap',
      }}
    >
      降级·{metric.method}
    </span>
  )
}

function MetricStat({ label, m, fmt, sub }: {
  label: string
  m: MetricValue<number> | null | undefined
  fmt?: (x: number) => string
  sub?: string
}) {
  const format = fmt ?? ((x: number) => num(x))
  if (!m || m.status === 'unavailable') {
    return (
      <div style={{
        borderRadius: 10, padding: '12px 14px',
        background: 'var(--gr-bg)', border: '1px dashed var(--gr-border)',
      }}>
        <div style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginBottom: 4 }}>{label}</div>
        <div style={{ fontSize: 12, fontWeight: 600, color: 'var(--gr-text-tertiary)' }}>不可用</div>
        <div style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginTop: 3, lineHeight: 1.5 }}>
          {m?.reason ?? '数据缺失'}
        </div>
      </div>
    )
  }
  return (
    <div style={{
      borderRadius: 10, padding: '12px 14px',
      background: 'var(--gr-bg)', border: '1px solid var(--gr-border-light)',
    }}>
      <div style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginBottom: 4, display: 'flex', gap: 6, alignItems: 'center' }}>
        {label} <DegradedBadge metric={m} />
      </div>
      <div style={{
        fontSize: 18, fontWeight: 800, color: 'var(--gr-text)',
        fontVariantNumeric: 'tabular-nums', lineHeight: 1.1,
      }}>{format(m.value)}</div>
      {sub && <div style={{ fontSize: 10, color: 'var(--gr-text-tertiary)', marginTop: 3 }}>{sub}</div>}
    </div>
  )
}

function ownLabel(labels: Record<string, string> | undefined, code: string): string | undefined {
  if (!labels || !Object.prototype.hasOwnProperty.call(labels, code)) return
  const value = labels[code]
  return typeof value === 'string' ? value.trim() : undefined
}

function DistBars({ title, m, labelMap }: {
  title: string
  m: MetricValue<Record<string, number>>
  labelMap?: Record<string, string>
}) {
  if (m.status === 'unavailable') {
    return (
      <div>
        <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8 }}>{title}</div>
        <div style={{
          borderRadius: 8, padding: '10px 12px', fontSize: 11, lineHeight: 1.6,
          border: '1px dashed var(--gr-border)', color: 'var(--gr-text-tertiary)',
        }}>
          不可用：{m.reason}
        </div>
      </div>
    )
  }
  const sorted = Object.entries(m.value).filter(([, weight]) => weight > 0).sort((a, b) => b[1] - a[1])
  const label = (key: string) => ownLabel(labelMap, key) || key
  return (
    <div>
      <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8, display: 'flex', gap: 6, alignItems: 'center' }}>
        {title} <DegradedBadge metric={m} />
      </div>
      {sorted.length === 0 ? (
        <div style={{ fontSize: 11, color: 'var(--gr-text-tertiary)' }}>无数据</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {sorted.map(([name, weight], index) => (
            <div key={name} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <span style={{
                width: 110, fontSize: 11, color: 'var(--gr-text-secondary)',
                whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
              }}>{label(name)}</span>
              <div style={{ flex: 1, height: 8, borderRadius: 4, background: 'var(--gr-border-light)', overflow: 'hidden' }}>
                <div style={{
                  height: '100%', borderRadius: 4, width: `${Math.min(100, weight * 100)}%`,
                  background: CHART_COLORS[index % CHART_COLORS.length], transition: 'width 0.6s ease',
                }} />
              </div>
              <span style={{
                width: 44, textAlign: 'right', fontSize: 11, fontWeight: 700,
                color: 'var(--gr-text)', fontVariantNumeric: 'tabular-nums',
              }}>{pct(weight, 0)}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function signed(
  value: number,
  format: (x: number) => string = num,
  decimals = 2,
  scale = 1,
) {
  // 先按最终展示单位与精度舍入，避免微小尾差显示 +0.0 / -0.00。
  if (!Number.isFinite(value * scale)) return '—'
  const roundedDisplayValue = Number((value * scale).toFixed(decimals)) || 0
  return (roundedDisplayValue > 0 ? '+' : '') + format(roundedDisplayValue / scale)
}

/** 条形长度相对最大绝对值缩放，数值始终保留原始口径与符号。 */
function SignedBars({ title, m, format, labels, decimals = 2, unitScale = 1 }: {
  title: string
  m: MetricValue<Record<string, number>>
  format: (x: number) => string
  labels?: Record<string, string>
  decimals?: number
  unitScale?: number
}) {
  const rows = m.status === 'unavailable' ? [] : Object.entries(m.value)
  const scale = Math.max(0, ...rows.map(([, value]) => Math.abs(value)))
  return (
    <div className="min-w-0 text-xs">
      <h4 className="mb-2 font-semibold">{title} <DegradedBadge metric={m} /></h4>
      {m.status === 'unavailable' ? <p>不可用：{m.reason}</p> : !rows.length && <p>无数据</p>}
      {rows.map(([key, value]) => (
        <div key={key} className="grid items-center gap-2 py-1" style={{ gridTemplateColumns: 'minmax(70px, 1fr) 2fr minmax(68px, auto)' }}>
          <span className="break-words">{labels?.[key] ?? key}</span>
          <div className="relative h-2 rounded-sm bg-[var(--gr-border-light)]">
            <div className="absolute inset-y-0 left-1/2 w-px bg-slate-400" />
            <div className="absolute h-full rounded-sm" style={{
              width: (scale ? Math.abs(value) / scale * 50 : 0) + '%',
              ...(value < 0 ? { right: '50%', background: '#3B82F6' } : { left: '50%', background: '#E8473F' }),
            }} />
          </div>
          <span className="text-right font-semibold tabular-nums">{signed(value, format, decimals, unitScale)}</span>
        </div>
      ))}
    </div>
  )
}

function corrColor(value: number): string {
  if (value >= 0) return `rgba(232, 71, 63, ${0.12 + Math.min(1, value) * 0.75})`
  return `rgba(59, 130, 246, ${0.12 + Math.min(1, -value) * 0.75})`
}

function CorrHeatmap({ matrix, nameOf }: {
  matrix: { instrument_ids: number[]; matrix: number[][] }
  nameOf: (id: number) => string
}) {
  const ids = matrix.instrument_ids
  const names = ids.map(nameOf)
  return (
    <div style={{ overflowX: 'auto' }}>
      <div style={{
        display: 'grid', gridTemplateColumns: `90px repeat(${ids.length}, minmax(44px, 1fr))`,
        gap: 2, minWidth: 90 + ids.length * 48,
      }}>
        <div />
        {names.map((name, index) => (
          <div key={ids[index]} style={{
            fontSize: 9, color: 'var(--gr-text-tertiary)', textAlign: 'center',
            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', padding: '2px 0',
          }}>{name}</div>
        ))}
        {matrix.matrix.map((row, index) => (
          <Fragment key={ids[index]}>
            <div style={{
              fontSize: 9, color: 'var(--gr-text-tertiary)', overflow: 'hidden',
              textOverflow: 'ellipsis', whiteSpace: 'nowrap', display: 'flex', alignItems: 'center',
            }}>{names[index]}</div>
            {row.map((value, column) => (
              <div key={column} style={{
                background: corrColor(value), borderRadius: 3, textAlign: 'center',
                fontSize: 9, fontWeight: 600, color: 'var(--gr-text-secondary)',
                padding: '5px 0', fontVariantNumeric: 'tabular-nums',
              }}>{value.toFixed(2)}</div>
            ))}
          </Fragment>
        ))}
      </div>
    </div>
  )
}

const MKTCAP_LABELS: Record<string, string> = {
  lt_100: '小盘(<100亿)',
  '100_500': '中小盘(100-500亿)',
  '500_1000': '中盘(500-1000亿)',
  '1000_3000': '大盘(1000-3000亿)',
  ge_3000: '超大盘(≥3000亿)',
  missing_or_invalid: '数据缺失',
}
const PB_LABELS: Record<string, string> = {
  lt_1: '深度价值(PB<1)',
  '1_2': '价值(1≤PB<2)',
  '2_4': '均衡(2≤PB<4)',
  '4_8': '成长(4≤PB<8)',
  ge_8: '高成长(PB≥8)',
  non_positive: 'PB 非正(PB≤0)',
  missing_or_invalid: '数据缺失',
}

const COVERAGE_LABELS: Record<string, string> = {
  symbol_resolution: '代码解析',
  input: '输入解析',
  industry: '行业',
  category: '分类',
  mktcap: '市值',
  pb: '估值(PB)',
  risk_model: '风险模型',
}

const PUBLICATION_LABELS: Record<'available' | 'invalidated' | 'unpublished', string> = {
  available: '已发布有效',
  invalidated: '已失效',
  unpublished: '未发布',
}

/** 同时支持 Apifox 的 top3 数值和线上的 TopNItem[]，并保留 actual_count 避免单只误导。 */
function topNDetail(m: MetricValue<number | TopNItem[]>, n: 1 | 3 | 5): {
  metric: MetricValue<number>
  sub?: string
} {
  const label = n === 1 ? '第一大持仓' : `前 ${n} 大持仓`
  if (m.status === 'unavailable') return { metric: m }
  if (typeof m.value === 'number') {
    return n === 3
      ? { metric: { ...m, value: m.value } }
      : { metric: { status: 'unavailable', reason_code: 'data_not_validated', reason: `${label}指标缺失` } }
  }
  const item = pickTopN(m.value, n)
  if (!item) {
    return {
      metric: { status: 'unavailable', reason_code: 'data_not_validated', reason: `${label}指标缺失` },
    }
  }
  return {
    metric: { ...m, value: item.weight },
    sub: item.actual_count < item.n ? `实际仅 ${item.actual_count} 只有效持仓` : undefined,
  }
}

/** 同时支持 Apifox 的最大回撤数值和线上的回撤详情。 */
function drawdownMetric(m: MetricValue<number | DrawdownDetail>): MetricValue<number> {
  if (m.status === 'unavailable') return m
  return { ...m, value: typeof m.value === 'number' ? m.value : m.value.value }
}

const level = { low: '低', medium: '中', high: '高' }

function PlanSummary({
  plan,
  result,
  showPublicationAlert = true,
}: {
  plan: PlanResult
  result: DiagnosisResult
  showPublicationAlert?: boolean
}) {
  const warnings = { unresolved: '未识别', duplicate: '重复，已合并', zero_weight: '零权重' }
  const planQuality = result.data_quality.plans.find(item => item.plan_id === plan.plan_id)
  const disclosures = planQuality?.forced_disclosures ?? []
  const groupedIssues = Array.from(
    (planQuality?.issues ?? []).reduce((map, issue) => {
      const text = issue.reason.trim() || issue.code
      const key = `${issue.code}::${text}`
      const existing = map.get(key)
      if (existing) {
        existing.count += Math.max(1, issue.paths.length)
      } else {
        map.set(key, { code: issue.code, text, count: Math.max(1, issue.paths.length) })
      }
      return map
    }, new Map<string, { code: string; text: string; count: number }>()).values(),
  )
  // symbol_resolution 已在标题行以「代码解析覆盖率」展示，分项列表不再重复。
  const coverageEntries = Object.entries(planQuality?.coverage_summary ?? {}).filter(
    ([key]) => key !== 'symbol_resolution',
  )
  const risk = sectionValue(plan.section_b)
  const missingRiskHoldings = risk?.model_coverage?.missing ?? []
  const exposure = sectionValue(plan.section_a)
  const factsMap = exposure ? metricValue(exposure.instrument_facts) : null
  const laggedFacts = factsMap
    ? Object.values(factsMap).filter(item => item.valuation_date && item.valuation_date < result.as_of_date)
    : []
  const earliestValDate = laggedFacts.length > 0
    ? laggedFacts.map(item => item.valuation_date as string).sort()[0]
    : null
  const publication = result.publication

  return (
    <div className="space-y-1.5 text-xs leading-5">
      <p className="font-semibold">
        {plan.plan_id === 'before' ? '调整前' : plan.plan_id === 'after' ? '调整后' : plan.label || '当前持仓'}
        {' · '}代码解析覆盖率 {pct(plan.input.calculation_coverage_ratio, 2)}
      </p>
      {showPublicationAlert && publication && publication.status !== 'available' && (
        <div className="rounded-md border border-red-200 bg-red-50 px-2.5 py-1.5 text-[var(--gr-red)]" role="alert">
          数据发布状态：{PUBLICATION_LABELS[publication.status]}
          {publication.invalidation_reasons.length > 0 && `（${publication.invalidation_reasons.join('；')}）`}
        </div>
      )}
      {coverageEntries.length > 0 && (
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-[var(--gr-text-secondary)]">
          <span>分项数据覆盖：</span>
          {coverageEntries.map(([key, ratio]) => (
            <span key={key} className={ratio < 0.9999 ? 'font-semibold text-amber-800' : undefined}>
              {COVERAGE_LABELS[key] ?? key} {pct(ratio, 1)}
            </span>
          ))}
        </div>
      )}
      {plan.run_status === 'failed' && (
        <div className="text-[var(--gr-red)]" role="alert">
          方案计算失败 · {plan.error?.message}（{plan.error?.code}）
          {plan.error?.issues.map((issue, index) => <p key={`${issue.path}-${index}`}>{issue.path} {issue.message}</p>)}
        </div>
      )}
      {plan.input.holdings.map(row => row.status !== 'resolved' && (
        <p key={row.input_index}>
          第 {row.input_index + 1} 行 · {row.input_symbol} {row.name} · {warnings[row.status]}
        </p>
      ))}
      {disclosures.map(text => <p className="text-amber-800" key={text}>{text}</p>)}
      {groupedIssues.length > 0 && (
        <div className="rounded-md border border-amber-200 bg-amber-50/70 px-2.5 py-1.5 text-amber-900">
          <div className="font-semibold">数据质量与口径提示（{groupedIssues.length} 项）</div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {groupedIssues.map((issue, index) => (
              <li key={`${issue.code}-${index}`}>
                {issue.text}
                {issue.count > 1 && <span className="ml-1 text-[10px] opacity-80">（涉及 {issue.count} 项指标）</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {earliestValDate && !groupedIssues.some(issue => issue.code === 'valuation_lagged') && (
        <p className="text-amber-800">
          部分持仓估值日期早于诊断日 {result.as_of_date}（最早为 {earliestValDate}）。
        </p>
      )}
      {missingRiskHoldings.length > 0 && (
        <div className="rounded-md border border-amber-200 bg-amber-50/70 px-2.5 py-1.5 text-amber-900">
          <div className="font-semibold">风险模型缺失标的（{missingRiskHoldings.length} 只）</div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {missingRiskHoldings.map((item, index) => (
              <li key={`${item.symbol}-${index}`}>
                {item.symbol}（权重 {pct(Number(item.weight) || 0, 1)}）：{item.reason}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

function Profile({ plan }: { plan: PlanResult }) {
  const profile = sectionValue(plan.profile)
  const hits = sectionValue(plan.blindspots)
  return (
    <div className="mt-4 grid gap-5 border-t border-[var(--gr-border-light)] pt-4 text-xs leading-6 sm:grid-cols-2">
      <div>
        <h3 className="mb-1 font-semibold">组合画像</h3>
        {profile ? (
          <>
            <p><strong className="mr-3 text-base">{profile.label}</strong>置信度 {level[profile.confidence]}</p>
            <ul className="list-disc pl-4">
              {profile.top_findings.slice(0, 3).map(text => <li key={text}>{text}</li>)}
            </ul>
          </>
        ) : <SectionPlaceholder section={plan.profile} />}
      </div>
      <div>
        <h3 className="mb-1 font-semibold">持仓盲点</h3>
        {hits ? (
          <>
            {hits.filter(hit => hit.status === 'triggered').map(hit => (
              <p key={hit.detector}>
                <strong className="mr-2 text-amber-800">{hit.severity && level[hit.severity]}风险</strong>
                {hit.message}
              </p>
            ))}
            <p className="text-[var(--gr-text-tertiary)]">
              未触发 {hits.filter(hit => hit.status === 'not_triggered').length} 项 · 不可用 {hits.filter(hit => hit.status === 'unavailable').length} 项
            </p>
          </>
        ) : <SectionPlaceholder section={plan.blindspots} />}
      </div>
    </div>
  )
}

function LargestSource({ m, nameOf }: { m: MetricValue<RiskSourceShare>; nameOf: (id: number) => string }) {
  if (m.status === 'unavailable') return <MetricStat label="最大风险源占比" m={m} />
  const source = m.value
  const label = source.kind === 'factor'
    ? '正交因子源（对应 ' + source.factor_code + '）'
    : '个股特质源 · ' + (source.instrument_id === null ? '未知标的' : nameOf(source.instrument_id))
  return <MetricStat label="最大风险源占比" m={{ ...m, value: source.share }} fmt={pct} sub={label} />
}

function methodLabel(method: string | null, fallback: boolean) {
  if (method === 'historical') return fallback ? '历史口径（模型口径不可用）' : '历史口径'
  return method === 'forward' ? '模型口径' : method ?? '口径不可用'
}

function MetricTableValue({ metric, format }: {
  metric: MetricValue<number>
  format: (value: number) => string
}) {
  if (metric.status === 'unavailable') {
    return (
      <div className="max-w-[180px] text-right text-[10px] text-[var(--gr-text-tertiary)]">
        <div>不可用</div>
        <div className="mt-0.5 leading-4">{metric.reason}</div>
      </div>
    )
  }
  return (
    <div className="max-w-[180px] text-right tabular-nums">
      <div className="inline-flex flex-wrap items-center justify-end gap-1">
        <span>{format(metric.value)}</span>
        <DegradedBadge metric={metric} />
      </div>
      {metric.status === 'degraded' && (
        <div className="mt-0.5 text-[10px] leading-4 text-amber-800">{metric.reason}</div>
      )}
    </div>
  )
}

function findInstrumentFactsBlock(
  report: ReportResponse | undefined,
  planId: string,
  expectedSnapshotId: string,
): InstrumentFactsBlock | null {
  if (!Array.isArray(report?.sections) || report.snapshot_id !== expectedSnapshotId) return null
  const section = report.sections.find(
    item => item.plan_id === planId && item.kind === 'instrument' && item.section_id === `${planId}:instrument`,
  )
  if (!section || section.content.status !== 'ready') return null
  return section.content.value.find(block => block.type === 'instrument_facts') ?? null
}

function InstrumentFactsDetail({
  reportBlock,
  section,
  holdings,
  industryLabels,
}: {
  reportBlock: InstrumentFactsBlock | null
  section: SectionResult<ExposureMetrics>
  holdings: CalculationHolding[]
  industryLabels?: Record<string, string>
}) {
  const metric = section.status === 'ready' ? section.value.instrument_facts : null
  let items: InstrumentFactRow[] = reportBlock?.items ?? []
  if (!items.length && metric && metric.status !== 'unavailable') {
    items = holdings.flatMap(holding => {
      const facts = metric.value[String(holding.instrument_id)]
      return facts ? [{ ...holding, facts }] : []
    })
  }
  const sectionReason = section.status === 'unavailable'
    ? `成分透视不可用（${section.reason_code}）：${section.reason}`
    : section.status === 'failed'
      ? `成分透视计算失败（${section.error.code}）：${section.error.message}`
      : null

  return (
    <details className="mt-4 border-t border-[var(--gr-border-light)] pt-3" open={items.length <= 5}>
      <summary className="min-h-11 cursor-pointer py-2 text-xs font-semibold text-[var(--gr-text-secondary)]">
        逐股估值与基本面事实（{items.length} 只）
      </summary>
      {sectionReason && <p className="mb-2 text-xs text-[var(--gr-text-tertiary)]">{sectionReason}</p>}
      {metric?.status === 'unavailable' && (
        <p className="mb-2 text-xs text-[var(--gr-text-tertiary)]">逐股事实不可用（{metric.reason_code}）：{metric.reason}</p>
      )}
      {metric?.status === 'degraded' && (
        <p className="mb-2 text-xs text-amber-800">逐股事实降级（{metric.reason_code}）：{metric.reason}</p>
      )}
      {items.length === 0 ? (
        !sectionReason && metric?.status !== 'unavailable' && (
          <p className="text-xs text-[var(--gr-text-tertiary)]">暂无逐股事实数据。</p>
        )
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[980px] text-left text-xs">
            <thead className="text-[var(--gr-text-tertiary)]">
              <tr className="border-b border-[var(--gr-border-light)]">
                <th className="py-2 pr-3">代码／名称</th>
                <th className="py-2 pr-3">行业</th>
                <th className="py-2 pr-3 text-right">总市值</th>
                <th className="py-2 pr-3 text-right">PB</th>
                <th className="py-2 pr-3">估值日期</th>
                <th className="py-2 pr-3 text-right">ROE</th>
                <th className="py-2 pr-3">ROE 报告年度</th>
                <th className="py-2">ROE 公告日期</th>
              </tr>
            </thead>
            <tbody>
              {items.map(row => {
                const code = row.facts.industry_code?.trim() || ''
                const name = row.facts.industry_name?.trim() || ownLabel(industryLabels, code)
                return (
                  <tr key={row.instrument_id} className="border-t border-[var(--gr-border-light)]">
                    <td className="py-2 pr-3">
                      <div className="font-mono text-[11px]">{row.symbol}</div>
                      <div>{row.name}</div>
                    </td>
                    <td className="py-2 pr-3">
                      <IndustryLabel code={code} name={name} />
                    </td>
                    <td className="py-2 pr-3"><div className="flex justify-end"><MetricTableValue metric={row.facts.total_mv_yi} format={value => `${num(value, 2)} 亿`} /></div></td>
                    <td className="py-2 pr-3"><div className="flex justify-end"><MetricTableValue metric={row.facts.pb} format={value => num(value, 2)} /></div></td>
                    <td className="py-2 pr-3">{row.facts.valuation_date ?? '未提供'}</td>
                    <td className="py-2 pr-3"><div className="flex justify-end"><MetricTableValue metric={row.facts.roe} format={value => pct(value, 2)} /></div></td>
                    <td className="py-2 pr-3">{row.facts.roe_report_year ?? '未提供'}</td>
                    <td className="py-2">{row.facts.roe_ann_date ?? '未提供'}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </details>
  )
}

function InstrumentBetaDetail({ metric, nameOf }: {
  metric: MetricValue<InstrumentBeta[]>
  nameOf: (id: number) => string
}) {
  return (
    <details className="mt-4 border-t border-[var(--gr-border-light)] pt-3">
      <summary className="min-h-11 cursor-pointer py-2 text-xs font-semibold text-[var(--gr-text-secondary)]">
        逐股历史波动率、Beta 与基准相关性
        {metric.status !== 'unavailable' && `（${metric.value.length} 只）`}
      </summary>
      {metric.status === 'unavailable' ? (
        <p className="text-xs text-[var(--gr-text-tertiary)]">不可用（{metric.reason_code}）：{metric.reason}</p>
      ) : metric.value.length === 0 ? (
        <p className="text-xs text-[var(--gr-text-tertiary)]">暂无逐股 Beta 数据。</p>
      ) : (
        <>
          {metric.status === 'degraded' && (
            <p className="mb-2 text-xs text-amber-800">降级说明（{metric.reason_code}）：{metric.reason}</p>
          )}
          <div className="overflow-x-auto">
            <table className="w-full min-w-[640px] text-left text-xs">
              <thead className="text-[var(--gr-text-tertiary)]">
                <tr className="border-b border-[var(--gr-border-light)]">
                  <th className="py-2 pr-3">标的</th>
                  <th className="py-2 pr-3 text-right">历史年化波动率</th>
                  <th className="py-2 pr-3 text-right">Beta</th>
                  <th className="py-2 text-right">与基准相关性</th>
                </tr>
              </thead>
              <tbody>
                {metric.value.map(row => (
                  <tr key={row.instrument_id} className="border-t border-[var(--gr-border-light)]">
                    <td className="py-2 pr-3">{nameOf(row.instrument_id)}</td>
                    <td className="py-2 pr-3"><div className="flex justify-end"><MetricTableValue metric={row.historical_volatility} format={value => pct(value, 2)} /></div></td>
                    <td className="py-2 pr-3"><div className="flex justify-end"><MetricTableValue metric={row.beta} format={value => num(value, 3)} /></div></td>
                    <td className="py-2"><div className="flex justify-end"><MetricTableValue metric={row.benchmark_correlation} format={value => num(value, 3)} /></div></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </details>
  )
}

function PeriodComparisonDetail({ metric }: {
  metric: MetricValue<PeriodComparison> | null | undefined
}) {
  return (
    <div className="mt-4 border-t border-[var(--gr-border-light)] pt-4">
      <h4 className="mb-3 text-xs font-semibold text-[var(--gr-text-secondary)]">同窗累计收益对照</h4>
      {!metric ? (
        <p className="text-xs text-[var(--gr-text-tertiary)]">该历史快照未包含同期收益对照字段。</p>
      ) : metric.status === 'unavailable' ? (
        <p className="text-xs text-[var(--gr-text-tertiary)]">暂不可用（{metric.reason_code}）：{metric.reason}</p>
      ) : (
        <>
          <div className="grid gap-2.5 sm:grid-cols-3">
            <MetricStat
              label="组合累计简单收益"
              m={{ ...metric, value: metric.value.portfolio_simple_return }}
              fmt={value => pct(value, 2)}
            />
            <MetricStat
              label={`基准累计简单收益 · ${metric.value.benchmark_name}`}
              m={{ ...metric, value: metric.value.benchmark_simple_return }}
              fmt={value => pct(value, 2)}
            />
            <MetricStat
              label="收益差（组合 − 基准）"
              m={{ ...metric, value: metric.value.return_difference }}
              fmt={value => signed(value, item => `${(item * 100).toFixed(2)} 个百分点`, 2, 100)}
            />
          </div>
          <p className="mt-2 text-[11px] leading-5 text-[var(--gr-text-tertiary)]">
            基准 {metric.value.benchmark_name}（{metric.value.benchmark_symbol}） · 版本 {metric.value.benchmark_version}
            {' · '}实际首末收盘 {metric.window_actual?.start ?? '—'} ～ {metric.window_actual?.end ?? '—'}
            {' · '}匹配交易日收益数 {metric.sample_count ?? '—'}
          </p>
          {metric.status === 'degraded' && (
            <p className="mt-1 text-xs text-amber-800">降级说明（{metric.reason_code}）：{metric.reason}</p>
          )}
        </>
      )}
    </div>
  )
}

function HoldingRiskDetail({ comparison, loading, isMock }: {
  comparison: HoldingRiskComparisonBlock | null
  loading: boolean
  isMock: boolean
}) {
  if (!comparison) {
    return (
      <div className="mt-4 border-t border-[var(--gr-border-light)] pt-4">
        <h4 className="text-xs font-semibold text-[var(--gr-text-secondary)]">仓位与模型风险贡献对照</h4>
        <p className="mt-2 text-xs text-[var(--gr-text-tertiary)]">
          {isMock ? '本地演示模式不提供仓位与模型风险贡献对照。'
            : loading ? '正在读取扩展明细…' : '扩展明细暂不可用，其他核心风险指标不受影响。'}
        </p>
      </div>
    )
  }
  const stocks = comparison.stocks
  const industries = comparison.industries
  return (
    <div className="mt-4 border-t border-[var(--gr-border-light)] pt-4">
      <h4 className="text-xs font-semibold text-[var(--gr-text-secondary)]">仓位与模型风险贡献对照</h4>
      {comparison.headline && <p className="mt-2 text-xs leading-5">{comparison.headline}</p>}
      <p className="mt-1 text-[11px] leading-5 text-[var(--gr-text-tertiary)]">
        模型 {comparison.model_id || '未取得'} · 模型日 {comparison.model_date || '—'} · run {comparison.model_run_id || '—'}
      </p>
      {comparison.calibrated === false && (
        <p className="mt-2 rounded-md bg-amber-50 p-2 text-xs text-amber-900">
          当前风险份额基于已准入的供应商单日风险模型截面计算，全区间校准尚未完成，仅供仓位与风险结构核对。
        </p>
      )}
      {(comparison.quantized_zero_count ?? 0) > 0 && (
        <p className="mt-2 text-[11px] leading-5 text-[var(--gr-text-tertiary)]">
          另有 {comparison.quantized_zero_count} 只极小正权重证券（合计原始份额 {comparison.quantized_zero_weight ?? '0'}）按模型 8 位精度量化为 0，未纳入对照。
        </p>
      )}
      {stocks.status === 'unavailable' ? (
        <p className="mt-3 text-xs text-[var(--gr-text-tertiary)]">逐股对照不可用（{stocks.reason_code}）：{stocks.reason}</p>
      ) : (
        <details className="mt-3" open={stocks.value.length <= 10}>
          <summary className="min-h-11 cursor-pointer py-2 text-xs font-semibold">
            查看全部逐股仓位风险明细（{stocks.value.length} 只）
          </summary>
          {stocks.status === 'degraded' && (
            <p className="mb-2 text-xs text-amber-800">逐股对照降级（{stocks.reason_code}）：{stocks.reason}</p>
          )}
          <p className="mb-2 text-[11px] leading-5 text-[var(--gr-text-tertiary)]">
            差值为负表示风险贡献低于资金权重；风险贡献份额本身为负才表示该标的抵消部分组合风险。
          </p>
          <StockTable rows={stocks.value} />
        </details>
      )}
      <h5 className="mb-2 mt-5 text-xs font-semibold text-[var(--gr-text-secondary)]">行业仓位与风险贡献对照</h5>
      {industries.status === 'unavailable' ? (
        <p className="text-xs text-[var(--gr-text-tertiary)]">行业对照不可用（{industries.reason_code}）：{industries.reason}</p>
      ) : (
        <>
          <IndustryTable rows={industries.value} />
          {industries.status === 'degraded' && (
            <p className="mt-2 text-xs text-amber-800">行业对照降级（{industries.reason_code}）：{industries.reason}</p>
          )}
        </>
      )}
    </div>
  )
}

export default function DiagnosisReport({
  result,
  report,
  planId,
  reportLoading = false,
  showPublicationAlert = true,
}: {
  result: DiagnosisResult
  report?: ReportResponse
  planId?: string
  reportLoading?: boolean
  showPublicationAlert?: boolean
}) {
  const plan = planId === undefined ? result.plans[0] : result.plans.find(item => item.plan_id === planId)
  if (!plan && planId !== undefined) {
    return <Card>{planId === 'after' ? '缺少调整后方案，无法展示调整后报告。' : `缺少指定方案（${planId}）。`}</Card>
  }
  if (!plan) return <Card>后端未返回可展示的诊断方案。</Card>

  const exposure = sectionValue(plan.section_a)
  const history = sectionValue(plan.section_c)
  const structure = sectionValue(plan.section_d)
  const risk = sectionValue(plan.section_b)
  const holdings = plan.input.calculation_holdings
  const nameOf = (id: number) =>
    holdings.find((holding) => holding.instrument_id === id)?.name ?? `#${id}`
  const instrumentLabels: Record<string, string> = Object.fromEntries(
    holdings.map((holding) => [String(holding.instrument_id), holding.name]),
  )
  const drawdown = history ? metricValue(history.max_drawdown) : null
  const replay = history?.replay ? metricValue(history.replay) : null
  const periodComparison = history?.period_comparison ? metricValue(history.period_comparison) : null
  const volatility = risk && resolveMethodMetric(risk.volatility)
  const top1 = exposure ? topNDetail(exposure.topn, 1) : null
  const top3 = exposure ? topNDetail(exposure.topn, 3) : null
  const top5 = exposure ? topNDetail(exposure.topn, 5) : null
  const instrumentFactsBlock = findInstrumentFactsBlock(report, plan.plan_id, result.snapshot_id)
  const holdingRiskComparison = findComparisonBlock(report, plan.plan_id, result.snapshot_id)
  const hasNegativeRiskContrib = Boolean(
    risk
    && risk.risk_contribution_ratio.status !== 'unavailable'
    && Object.values(risk.risk_contribution_ratio.value).some((v) => v < 0),
  )
  const betaWindow = history?.portfolio_beta.window_actual
    ?? history?.portfolio_beta.window_target
    ?? result.options.stats_window
  const betaBenchmark = periodComparison?.benchmark_name
    ?? periodComparison?.benchmark_symbol
    ?? (result.options.benchmark_instrument_id != null ? `基准 #${result.options.benchmark_instrument_id}` : null)
  const betaSub = [
    betaBenchmark ? `对照 ${betaBenchmark}` : null,
    betaWindow ? `${betaWindow.start} ~ ${betaWindow.end}` : null,
  ].filter(Boolean).join(' · ') || undefined
  // 用矩阵选定的同一方法读取均值和高相关对，缺失时不可混用另一口径。
  const selection = structure && resolveCorrelationMatrix(structure.correlation)
  const matrix = selection?.metric
  const method = selection?.method
  const average = method && structure ? structure.avg_pairwise_correlation.by_method[method] : null
  const pairs = method && structure ? structure.high_correlation_pairs.by_method[method] : null
  const highPairs = pairs ? metricValue(pairs) : null

  return (
    <div className="fade-in">
      <Card>
        <PlanSummary plan={plan} result={result} showPublicationAlert={showPublicationAlert} />
        {plan.run_status !== 'failed' && <Profile plan={plan} />}
      </Card>
      <SectionTitle no="SECTION 1" title="你实际持有的是什么（成分透视）" sub="集中度 + 行业 / 市值 / 估值分布" />
      <Card>
        {exposure ? (
          <>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
              gap: 10, marginBottom: 16,
            }}>
              <MetricStat label="第一大持仓占比" m={top1?.metric} fmt={(x) => pct(x)} sub={top1?.sub} />
              <MetricStat label="前 3 大占比" m={top3?.metric} fmt={(x) => pct(x)} sub={top3?.sub} />
              <MetricStat label="前 5 大占比" m={top5?.metric} fmt={(x) => pct(x)} sub={top5?.sub} />
              <MetricStat label="HHI 集中度" m={exposure.hhi} fmt={(x) => num(x, 3)} />
              <MetricStat label="名义持仓数 L1" m={exposure.l1_count} fmt={(x) => num(x, 0)} />
              <MetricStat label="权重有效持仓数 L2" m={exposure.l2_effective_count} />
            </div>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(280px,1fr))', gap: 18,
            }}>
              <DistBars title="行业分布" m={exposure.industry_distribution} labelMap={{ ...exposure.industry_labels, unclassified: '未分类' }} />
              {exposure.mktcap_distribution && (
                <DistBars title="市值分布" m={exposure.mktcap_distribution} labelMap={MKTCAP_LABELS} />
              )}
              {exposure.pb_distribution && (
                <DistBars title="估值分布（PB）" m={exposure.pb_distribution} labelMap={PB_LABELS} />
              )}
              <DistBars title="资产类别" m={exposure.asset_category_distribution} labelMap={{
                equity: '股票', etf: 'ETF', fund: '基金', cash: '现金', unclassified: '未分类',
              }} />
            </div>
          </>
        ) : <SectionPlaceholder section={plan.section_a} />}

        {holdings.length > 0 && (
          <div style={{ marginTop: 16, paddingTop: 12, borderTop: '1px solid var(--gr-border-light)' }}>
            <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8 }}>持仓清单</div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {[...holdings].sort((a, b) => b.calculation_weight - a.calculation_weight).map((holding) => (
                <span key={holding.instrument_id} style={{
                  fontSize: 11, padding: '5px 10px', borderRadius: 7,
                  background: 'var(--gr-bg)', border: '1px solid var(--gr-border-light)',
                  color: 'var(--gr-text-secondary)', fontVariantNumeric: 'tabular-nums',
                }}>
                  {holding.name} <b style={{ color: 'var(--gr-text)' }}>{pct(holding.calculation_weight, 0)}</b>
                </span>
              ))}
            </div>
          </div>
        )}
        <InstrumentFactsDetail
          reportBlock={instrumentFactsBlock}
          section={plan.section_a}
          holdings={holdings}
          industryLabels={exposure?.industry_labels}
        />
      </Card>

      <SectionTitle no="SECTION 2" title="分散度与相关性" sub="L4 衡量正交风险源方差集中度，数值越大不代表越分散。" />
      <Card>
        <div style={{
          display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
          gap: 10, marginBottom: 16,
        }}>
          <MetricStat label="L1 名义持仓数" m={sectionMetric(plan.section_a, (value) => value.l1_count)} fmt={(x) => num(x, 0)} sub="我买了多少只" />
          <MetricStat label="L2 权重有效数" m={sectionMetric(plan.section_a, (value) => value.l2_effective_count)} sub="权重是否过于集中" />
          <MetricStat
            label="L3 风险有效数"
            m={sectionMetric(plan.section_b, (value) => value.l3_effective_count)}
            sub={hasNegativeRiskContrib ? '含负风险贡献（风险抵消），L3 可小于 1' : '真正有几只在决定风险'}
          />
          <MetricStat label="L4 风险源方差集中度" m={sectionMetric(plan.section_b, (value) => value.l4_effective_count)} />
          <MetricStat label="市场源占比" m={sectionMetric(plan.section_b, value => value.l4_market_source_share)} fmt={pct} />
          <LargestSource m={sectionMetric(plan.section_b, value => value.l4_largest_source)} nameOf={nameOf} />
        </div>
        {structure ? (
          <>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))', gap: 10, marginBottom: 16,
            }}>
              <MetricStat label="平均两两相关性" m={average} sub={selection ? methodLabel(selection.method, selection.isFallback) : undefined} />
            </div>
            {matrix?.status === 'unavailable' ? (
              <div style={{ fontSize: 11, color: 'var(--gr-text-tertiary)' }}>相关矩阵不可用：{matrix.reason}</div>
            ) : matrix ? (
              <div>
                <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8, display: 'flex', gap: 6, alignItems: 'center' }}>
                  相关矩阵（{methodLabel(method ?? null, !!selection?.isFallback)}）<DegradedBadge metric={matrix} />
                </div>
                <CorrHeatmap matrix={matrix.value} nameOf={nameOf} />
              </div>
            ) : null}
            {pairs?.status === 'unavailable' && <p className="text-xs">高相关持仓对不可用：{pairs.reason}</p>}
            {highPairs && highPairs.length > 0 && (
              <div style={{ marginTop: 12, fontSize: 11, color: 'var(--gr-text-secondary)', lineHeight: 1.8 }}>
                <b>高相关持仓对：</b>
                {highPairs.map((pair) => (
                  <div key={`${pair.left_instrument_id}-${pair.right_instrument_id}`}>
                    {nameOf(pair.left_instrument_id)} × {nameOf(pair.right_instrument_id)}：相关性 {pair.correlation.toFixed(2)}
                  </div>
                ))}
              </div>
            )}
          </>
        ) : <SectionPlaceholder section={plan.section_d} />}
      </Card>

      <SectionTitle no="SECTION 3" title="风险画像" sub="只描述风险，不构成加减仓建议" />
      <Card>
        {risk ? (
          <>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
              gap: 10, marginBottom: 16,
            }}>
              <MetricStat label="年化波动率" m={volatility?.metric} fmt={pct} sub={volatility ? methodLabel(volatility.method, volatility.isFallback) : undefined} />
            </div>
            <InstrumentBetaDetail metric={risk.instrument_betas} nameOf={nameOf} />
          </>
        ) : <div style={{ marginBottom: 12 }}><SectionPlaceholder section={plan.section_b} /></div>}
        <HoldingRiskDetail
          comparison={holdingRiskComparison}
          loading={reportLoading}
          isMock={diagnosisMock || Boolean(result.mock)}
        />
        {history ? (
          <div style={{
            display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
            gap: 10, marginBottom: 4,
          }}>
            <MetricStat label="组合 Beta" m={history.portfolio_beta} sub={betaSub} />
            <MetricStat label="回放年化波动率" m={history.replay_volatility} fmt={value => pct(value, 2)} sub="买入持有历史回放" />
            <MetricStat
              label="最大回撤"
              m={drawdownMetric(history.max_drawdown)}
              fmt={(x) => pct(x)}
              sub={drawdown && typeof drawdown !== 'number' ? `${drawdown.peak_date} → ${drawdown.trough_date}` : undefined}
            />
            <MetricStat label="当前回撤" m={history.current_drawdown} fmt={(x) => pct(x)} />
            <MetricStat label="VaR 95%" m={history.var} fmt={(x) => pct(x, 2)} sub="单日" />
            <MetricStat label="CVaR 95%" m={history.cvar} fmt={(x) => pct(x, 2)} sub="尾部均值" />
          </div>
        ) : <SectionPlaceholder section={plan.section_c} />}
        {replay && <PortfolioEquityChart replay={replay} nameOf={nameOf} />}
        {history?.replay.status === 'unavailable' && <p className="my-3 text-xs">回放不可用：{history.replay.reason}</p>}
        {history && <PeriodComparisonDetail metric={history.period_comparison} />}
        <div className="mt-4 grid gap-5 md:grid-cols-2">
          {risk && <SignedBars title="风险贡献占比" m={risk.risk_contribution_ratio} labels={instrumentLabels} format={pct} decimals={1} unitScale={100} />}
          {history && <SignedBars title="收益归因" m={history.return_attribution} format={pct} decimals={1} unitScale={100} />}
        </div>
      </Card>

      <SectionTitle no="SECTION 4" title="风格与暴露" sub="组合整体的风格押注与隐藏敞口" />
      <Card>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(280px,1fr))', gap: 18 }}>
          <SignedBars
            title="风格暴露"
            m={sectionMetric(plan.section_d, (value) => value.style_exposure)}
            format={num}
          />
          <div>
            <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8 }}>隐藏敞口（共同因子解释度）</div>
            {(() => {
              const metric = sectionMetric(plan.section_d, (value) => value.hidden_exposure)
              return metric.status === 'unavailable' ? (
                <div style={{
                  borderRadius: 8, padding: '10px 12px', fontSize: 11, lineHeight: 1.6,
                  border: '1px dashed var(--gr-border)', color: 'var(--gr-text-tertiary)',
                }}>不可用：{metric.reason}</div>
              ) : (
                <div style={{ fontSize: 18, fontWeight: 800, color: 'var(--gr-text)' }}>
                  {pct(metric.value)} <DegradedBadge metric={metric} />
                </div>
              )
            })()}
          </div>
        </div>
      </Card>

      <div style={{
        marginTop: 20, padding: '12px 16px', borderRadius: 10,
        background: 'var(--gr-bg)', border: '1px solid var(--gr-border-light)',
        fontSize: 10, color: 'var(--gr-text-tertiary)', lineHeight: 1.8,
      }}>
        <div>数据版本 {result.data_fingerprint} · 口径 {result.spec_version} · 数据截至 {result.as_of_date}{result.mock ? ' · 演示数据' : ''}</div>
        {[...new Set([...result.disclosures, ...result.data_quality.forced_disclosures])].map((disclosure) => <div key={disclosure}>{disclosure}</div>)}
      </div>
    </div>
  )
}

// 与后端 comparison.py 同口径。模型差值必须对应 forward，不能换成历史值。
function comparisonValues(plan: PlanResult) {
  const a = sectionValue(plan.section_a)
  const b = sectionValue(plan.section_b)
  const c = sectionValue(plan.section_c)
  const d = sectionValue(plan.section_d)
  const top = a && metricValue(a.topn)
  const industry = a && metricValue(a.max_industry)
  const values: Record<string, number | null | undefined> = {
    top1: top && pickTopN(top, 1)?.weight,
    top3: top && pickTopN(top, 3)?.weight,
    top5: top && pickTopN(top, 5)?.weight,
    max_industry: industry?.weight,
    hhi: a && metricValue(a.hhi),
    l1_count: a && metricValue(a.l1_count),
    l2_effective_count: a && metricValue(a.l2_effective_count),
    l3_effective_count: b && metricValue(b.l3_effective_count),
    l4_effective_count: b && metricValue(b.l4_effective_count),
    l4_market_source_share: b && metricValue(b.l4_market_source_share),
    volatility: b?.volatility.by_method.forward && metricValue(b.volatility.by_method.forward),
    daily_prediction_volatility: b?.daily_prediction_volatility && metricValue(b.daily_prediction_volatility),
    avg_pairwise_correlation: d?.avg_pairwise_correlation.by_method.forward && metricValue(d.avg_pairwise_correlation.by_method.forward),
    max_drawdown: c && metricValue(c.max_drawdown)?.value,
    current_drawdown: c && metricValue(c.current_drawdown),
    portfolio_beta: c && metricValue(c.portfolio_beta),
  }
  return values
}

const comparisonMetrics: Record<string, [string, 'ratio' | 'number']> = {
  top1: ['第一大持仓占比', 'ratio'],
  top3: ['前三大持仓占比', 'ratio'],
  top5: ['前五大持仓占比', 'ratio'],
  max_industry: ['最大行业占比', 'ratio'],
  hhi: ['HHI 集中度', 'number'],
  l1_count: ['L1 名义持仓数', 'number'],
  l2_effective_count: ['L2 权重有效数', 'number'],
  l3_effective_count: ['L3 风险有效数', 'number'],
  l4_effective_count: ['L4 风险源方差集中度', 'number'],
  l4_market_source_share: ['市场源占比', 'ratio'],
  volatility: ['模型年化波动率', 'ratio'],
  daily_prediction_volatility: ['预测日波动率', 'ratio'],
  avg_pairwise_correlation: ['模型平均相关性', 'number'],
  max_drawdown: ['最大回撤', 'ratio'],
  current_drawdown: ['当前回撤', 'ratio'],
  portfolio_beta: ['组合 Beta', 'number'],
}

const points = (x: number) => signed(x, v => (v * 100).toFixed(2) + ' 个百分点', 2, 100)

export function ComparisonCard({ result }: { result: DiagnosisResult }) {
  const comparison = sectionValue(result.comparison)
  return (
    <Card style={{ marginBottom: 16 }}>
      <h3 className="mb-3 text-sm font-bold">调整前 vs 调整后</h3>
      {result.plans.filter(plan => plan.plan_id === 'before').map(plan => (
        <PlanSummary key={plan.plan_id} plan={plan} result={result} />
      ))}
      {!comparison && <SectionPlaceholder section={result.comparison} />}
      {comparison?.pairs.map(pair => {
        const before = result.plans.find(plan => plan.plan_id === pair.before_plan_id)
        const after = result.plans.find(plan => plan.plan_id === pair.after_plan_id)
        if (!before || !after) return <p key={pair.after_plan_id}>缺少对比方案数据</p>
        const left = comparisonValues(before)
        const right = comparisonValues(after)
        return (
          <div key={pair.before_plan_id + '/' + pair.after_plan_id}>
            <div className="my-4 overflow-x-auto">
              <table className="w-full min-w-[460px] text-right text-xs leading-5 tabular-nums">
                <thead className="text-[var(--gr-text-tertiary)]">
                  <tr><th className="text-left">指标</th><th>调整前</th><th>调整后</th><th>变化（后减前）</th></tr>
                </thead>
                <tbody>
                  {Object.entries(pair.deltas).map(([key, metric]) => {
                    const [label, unit] = comparisonMetrics[key] ?? [key, 'number']
                    const format = (value: number | null | undefined) => value == null
                      ? '—' : unit === 'ratio' ? pct(value, 2) : num(value, 3)
                    return (
                      <tr key={key} className="border-t border-[var(--gr-border-light)]">
                        <th className="py-2 text-left font-medium">{label}</th>
                        <td>{format(left[key])}</td>
                        <td>{format(right[key])}</td>
                        <td className="max-w-[220px] py-2">
                          {metric.status === 'unavailable' ? metric.reason : (
                            <><DegradedBadge metric={metric} /> {unit === 'ratio' ? points(metric.value) : signed(metric.value, format, 3)}</>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <MetricStat label="边际波动影响（一阶估算）" m={pair.marginal_impact} fmt={points} />
              <MetricStat label="新增持仓与原组合的因子暴露余弦相似度" m={pair.overlap_with_new} fmt={value => signed(value)} />
            </div>
            {pair.intent_effect_gap.map(text => <p className="mt-2 text-xs" key={text}>{text}</p>)}
          </div>
        )
      })}
    </Card>
  )
}
