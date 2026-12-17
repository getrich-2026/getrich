/* 持仓诊断报告：直接消费 plans[].section_a/b/c/d。
 *
 * 页面布局保持不变；仅按 Apifox 2.0.0 更新字段路径和三态结构。
 * 回放、市值、PB 等线上可选扩展存在时渲染，缺省时不伪造数据。
 */

import { Fragment } from 'react'
import type {
  DiagnosisResult,
  DrawdownDetail,
  MetricValue,
  SectionResult,
  TopNItem,
} from '@/types/diagnosis'
import {
  highPairsFromMethod,
  matrixFromBlock,
  metricValue,
  pickTopN,
  primaryMetric,
  sectionValue,
  singleOrPrimaryMetric,
} from '@/types/diagnosis'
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
  const label = (key: string) => labelMap?.[key] ?? key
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
  non_positive: '亏损(PB≤0)',
  missing_or_invalid: '数据缺失',
}

/** 同时支持 Apifox 的 topn 数值和线上的 TopNItem[]。 */
function topThreeMetric(m: MetricValue<number | TopNItem[]>): MetricValue<number> {
  if (m.status === 'unavailable') return m
  if (typeof m.value === 'number') return { ...m, value: m.value }
  const top3 = pickTopN(m.value, 3)
  if (!top3) {
    return { status: 'unavailable', reason_code: 'data_not_validated', reason: '前 3 大持仓指标缺失' }
  }
  return { ...m, value: top3.weight }
}

/** 同时支持 Apifox 的最大回撤数值和线上的回撤详情。 */
function drawdownMetric(m: MetricValue<number | DrawdownDetail>): MetricValue<number> {
  if (m.status === 'unavailable') return m
  return { ...m, value: typeof m.value === 'number' ? m.value : m.value.value }
}

export default function DiagnosisReport({ result, planId }: {
  result: DiagnosisResult
  planId?: string
}) {
  const plan = result.plans.find((item) => item.plan_id === planId) ?? result.plans[0]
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
  const highPairs = structure ? highPairsFromMethod(structure.high_correlation_pairs) : []
  const matrix = structure ? matrixFromBlock(structure.correlation) : null

  return (
    <div className="fade-in">
      <SectionTitle no="SECTION 1" title="你实际持有的是什么（成分透视）" sub="集中度 + 行业 / 市值 / 估值分布" />
      <Card>
        {exposure ? (
          <>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
              gap: 10, marginBottom: 16,
            }}>
              <MetricStat label="前 3 大占比" m={topThreeMetric(exposure.topn)} fmt={(x) => pct(x)} />
              <MetricStat label="HHI 集中度" m={exposure.hhi} fmt={(x) => num(x, 3)} />
              <MetricStat label="名义持仓数 L1" m={exposure.l1_count} fmt={(x) => num(x, 0)} />
              <MetricStat label="权重有效持仓数 L2" m={exposure.l2_effective_count} />
            </div>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(280px,1fr))', gap: 18,
            }}>
              <DistBars title="行业分布" m={exposure.industry_distribution} labelMap={exposure.industry_labels} />
              {exposure.mktcap_distribution && (
                <DistBars title="市值分布" m={exposure.mktcap_distribution} labelMap={MKTCAP_LABELS} />
              )}
              {exposure.pb_distribution && (
                <DistBars title="估值分布（PB）" m={exposure.pb_distribution} labelMap={PB_LABELS} />
              )}
              <DistBars title="资产类别" m={exposure.asset_category_distribution} />
              {structure?.style_exposure && <DistBars title="风格分布" m={structure.style_exposure} />}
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
      </Card>

      <SectionTitle no="SECTION 2" title="分散度真相" sub="L1–L4 有效持仓数 + 两两相关性" />
      <Card>
        <div style={{
          display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
          gap: 10, marginBottom: 16,
        }}>
          <MetricStat label="L1 名义持仓数" m={sectionMetric(plan.section_a, (value) => value.l1_count)} fmt={(x) => num(x, 0)} sub="我买了多少只" />
          <MetricStat label="L2 权重有效数" m={sectionMetric(plan.section_a, (value) => value.l2_effective_count)} sub="权重是否过于集中" />
          <MetricStat label="L3 风险有效数" m={sectionMetric(plan.section_b, (value) => value.l3_effective_count)} sub="真正有几只在决定风险" />
          <MetricStat label="L4 独立风险源" m={sectionMetric(plan.section_b, (value) => value.l4_effective_count)} sub="实际押注了几个独立风险" />
        </div>
        {structure ? (
          <>
            <div style={{
              display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))', gap: 10, marginBottom: 16,
            }}>
              <MetricStat label="平均两两相关性" m={singleOrPrimaryMetric(structure.avg_pairwise_correlation)} sub="伪分散检测输入" />
            </div>
            {matrix?.status === 'unavailable' ? (
              <div style={{ fontSize: 11, color: 'var(--gr-text-tertiary)' }}>相关矩阵不可用：{matrix.reason}</div>
            ) : matrix ? (
              <div>
                <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--gr-text-secondary)', marginBottom: 8, display: 'flex', gap: 6, alignItems: 'center' }}>
                  相关矩阵（{structure.correlation.primary ?? '默认口径'}）<DegradedBadge metric={matrix} />
                </div>
                <CorrHeatmap matrix={matrix.value} nameOf={nameOf} />
              </div>
            ) : null}
            {highPairs.length > 0 && (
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
          <div style={{
            display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
            gap: 10, marginBottom: 16,
          }}>
            <MetricStat label="年化波动率" m={primaryMetric(risk.volatility)} fmt={(x) => pct(x)} />
          </div>
        ) : <div style={{ marginBottom: 12 }}><SectionPlaceholder section={plan.section_b} /></div>}
        {history ? (
          <div style={{
            display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(150px,1fr))',
            gap: 10, marginBottom: 4,
          }}>
            <MetricStat label="组合 Beta" m={history.portfolio_beta} />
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
        {replay && <PortfolioEquityChart replay={replay} />}
        {risk && risk.risk_contribution.status !== 'unavailable' && (
          <div style={{ marginTop: 14 }}>
            <DistBars title="风险贡献占比（谁真正贡献风险，而非谁权重大）" m={risk.risk_contribution} labelMap={instrumentLabels} />
          </div>
        )}
        {history && history.return_attribution.status !== 'unavailable' && (
          <div style={{ marginTop: 14 }}><DistBars title="收益归因（基准 vs 超额）" m={history.return_attribution} /></div>
        )}
      </Card>

      <SectionTitle no="SECTION 4" title="风格与暴露" sub="组合整体的风格押注与隐藏敞口" />
      <Card>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(280px,1fr))', gap: 18 }}>
          {exposure?.mktcap_distribution && <DistBars title="市值分布" m={exposure.mktcap_distribution} labelMap={MKTCAP_LABELS} />}
          {exposure?.pb_distribution && <DistBars title="估值分布（PB）" m={exposure.pb_distribution} labelMap={PB_LABELS} />}
          {structure?.style_exposure && <DistBars title="风格分布" m={structure.style_exposure} />}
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
        {result.disclosures.map((disclosure) => <div key={disclosure}>{disclosure}</div>)}
      </div>
    </div>
  )
}
