/* 持仓诊断离线 mock：直接生成 Apifox 2.0.0 的 DiagnosisResult。
 *
 * 数据来自浏览器内置行情快照（2026-07-29）和本地引擎。mock 保留线上已有的
 * 回放、市值/PB 等可选扩展，用于验证页面两种契约形状都能渲染。
 */

import { generateIdempotencyKey } from '@/api/diagnosis'
import type { Diagnosis } from '@/types/portfolio'
import { mockDiagnose, mockUniverseSearch } from './portfolioEngine'
import type {
  CalculationHolding,
  ComparisonSection,
  DiagnosisResult,
  ExposureMetrics,
  HighCorrelationPair,
  HistorySection,
  MetricValue,
  PlanDataQuality,
  PlanInputSummary,
  PlanResult,
  PortfolioPlanInput,
  ReasonCode,
  ReplaySeries,
  ResolvedCalculationOptions,
  RiskSection,
  SectionResult,
  SnapshotRequest,
  StructureSection,
  SymbolSuggestion,
} from '@/types/diagnosis'

const MOCK_SPEC_VERSION = 'v1-hist-20260901'
const MOCK_SNAPSHOT_DATE = '2026-07-29'
const MOCK_FINGERPRINT = 'mock-20260729'

function ok<T>(value: T, method = 'mock'): MetricValue<T> {
  return { status: 'ok', value, method, confidence: 'high' }
}

function degraded<T>(
  value: T,
  method: string,
  reasonCode: ReasonCode,
  reason: string,
): MetricValue<T> {
  return {
    status: 'degraded',
    value,
    method,
    reason_code: reasonCode,
    reason,
    confidence: 'low',
  }
}

function unavailable<T>(
  reasonCode: ReasonCode = 'feature_not_available',
  reason = '当前数据口径尚未开放',
): MetricValue<T> {
  return { status: 'unavailable', reason_code: reasonCode, reason }
}

function ready<T>(value: T): SectionResult<T> {
  return { status: 'ready', value }
}

function unavailableSection<T>(
  reasonCode: ReasonCode = 'feature_not_available',
  reason = '当前数据口径尚未开放',
): SectionResult<T> {
  return { status: 'unavailable', reason_code: reasonCode, reason }
}

function hist<T>(value: T): MetricValue<T> {
  return degraded(value, 'historical', 'history_insufficient', '使用本地历史快照计算')
}

function snapshotMetric<T>(value: T): MetricValue<T> {
  return degraded(value, 'mock_snapshot', 'data_stale', '使用 2026-07-29 静态快照')
}

function toRecord(list: { name: string; weight: number }[]): Record<string, number> {
  return Object.fromEntries(list.map((x) => [x.name, x.weight]))
}

/** 按矩阵行序生成升序 ID，保证 instrument_ids 与 matrix 行列一致。 */
function assignInstrumentIds(tickers: string[]): Map<string, number> {
  return new Map(tickers.map((ticker, index) => [ticker, index + 1]))
}

function buildReplay(d: Diagnosis): ReplaySeries {
  const { dates, portfolio } = d.series
  return {
    build_start: dates[0] ?? MOCK_SNAPSHOT_DATE,
    dates,
    nav: portfolio.map((value) => Math.max(0.01, value)),
    stock_position: dates.map(() => 1),
    unexecuted: [],
    limiting_instrument_ids: [],
    truncated_at: null,
    termination_reason: null,
  }
}

function buildDrawdown(d: Diagnosis) {
  const { dates, portfolio } = d.series
  if (!dates.length || !portfolio.length) {
    return {
      value: 0,
      peak_date: dates[0] ?? MOCK_SNAPSHOT_DATE,
      trough_date: dates[0] ?? MOCK_SNAPSHOT_DATE,
      recovery_date: null,
      duration_days: 0,
    }
  }

  let peakValue = portfolio[0]
  let peakIndex = 0
  let maxDrawdown = 0
  let maxPeakIndex = 0
  let troughIndex = 0
  for (let index = 0; index < portfolio.length; index += 1) {
    const value = portfolio[index]
    if (value > peakValue) {
      peakValue = value
      peakIndex = index
    }
    const drawdown = peakValue > 0 ? value / peakValue - 1 : 0
    if (drawdown < maxDrawdown) {
      maxDrawdown = drawdown
      maxPeakIndex = peakIndex
      troughIndex = index
    }
  }

  const recoveryIndex = portfolio.findIndex(
    (value, index) => index > troughIndex && value >= portfolio[maxPeakIndex],
  )
  const endIndex = recoveryIndex >= 0 ? recoveryIndex : dates.length - 1
  return {
    value: maxDrawdown,
    peak_date: dates[maxPeakIndex],
    trough_date: dates[troughIndex],
    recovery_date: recoveryIndex >= 0 ? dates[recoveryIndex] : null,
    duration_days: Math.max(0, endIndex - maxPeakIndex),
  }
}

function buildSectionA(d: Diagnosis): ExposureMetrics {
  const comp = d.comp
  return {
    topn: ok([{ n: 3, actual_count: Math.min(3, comp.top.length), weight: comp.top3 }]),
    hhi: ok(comp.hhi),
    l1_count: ok(d.single ? 1 : comp.top.length),
    l2_effective_count: ok(1 / comp.hhi),
    industry_distribution: snapshotMetric(toRecord(comp.industry)),
    market_distribution: ok({ 沪深A股: 1 }),
    asset_category_distribution: degraded(
      { 权益: 1 },
      'mock_snapshot',
      'lookthrough_incomplete',
      '未执行基金底层持仓穿透',
    ),
    lookthrough_coverage: unavailable('lookthrough_incomplete', '没有基金底层持仓数据'),
    industry_labels: undefined,
    max_industry: ok({
      industry_code: comp.maxIndustry.name,
      industry_name: comp.maxIndustry.name,
      weight: comp.maxIndustry.weight,
    }),
    mktcap_distribution: snapshotMetric(toRecord(comp.size)),
    pb_distribution: snapshotMetric(toRecord(comp.style)),
    instrument_facts: unavailable('feature_not_available', '本地演示不包含逐标的事实明细'),
  }
}

function buildSectionC(d: Diagnosis): HistorySection {
  const risk = d.risk
  const attr = d.attr
  return {
    max_drawdown: hist(buildDrawdown(d)),
    current_drawdown: hist(risk.curDD),
    var: hist(risk.var95),
    cvar: hist(risk.cvar95),
    return_attribution: hist({
      基准收益: attr.benchTotalRet,
      超额收益: attr.totalRet - attr.benchTotalRet,
    }),
    beta_vs_alpha: hist({ beta: attr.betaContrib, alpha: attr.alphaResid }),
    risk_attribution: unavailable('factor_model_unavailable', '没有可用因子模型'),
    historical_percentile: hist({
      波动率分位: Math.min(1, Math.max(0, risk.volPercentile)),
    }),
    replay: degraded(
      buildReplay(d),
      'mock_replay',
      'not_calibrated',
      '本地买入并持有回放，不代表真实成交收益',
    ),
    replay_volatility: hist(risk.vol),
    portfolio_beta: hist(risk.beta),
    portfolio_benchmark_correlation: hist(attr.r2),
  }
}

function buildSectionD(d: Diagnosis, ids: Map<string, number>): StructureSection {
  const struct = d.struct
  const instrumentIds = struct.matrix.tickers.map((ticker) => ids.get(ticker) ?? 0)
  const idByName = new Map(
    struct.matrix.names.map((name, index) => [name, ids.get(struct.matrix.tickers[index]) ?? 0]),
  )
  const pairs: HighCorrelationPair[] = struct.highPairs.map((pair) => ({
    left_instrument_id: idByName.get(pair.a) ?? 0,
    right_instrument_id: idByName.get(pair.b) ?? 0,
    correlation: pair.corr,
  }))
  return {
    correlation: {
      primary: 'historical',
      by_method: {
        historical: hist({ instrument_ids: instrumentIds, matrix: struct.matrix.corr }),
      },
      divergence: unavailable('factor_model_unavailable', '没有第二套因子模型可供比较'),
    },
    avg_pairwise_correlation: {
      primary: 'historical',
      by_method: { historical: hist(struct.avgCorr) },
    },
    high_correlation_pairs: {
      primary: 'historical',
      by_method: { historical: hist(pairs) },
    },
    hidden_exposure: unavailable('factor_model_unavailable', '没有可用因子模型'),
    style_exposure: snapshotMetric(toRecord(d.comp.style)),
  }
}

function buildSectionB(d: Diagnosis, ids: Map<string, number>): RiskSection {
  const risk = d.risk
  const contribution = Object.fromEntries(
    risk.riskContrib.map((item) => [String(ids.get(item.ticker) ?? 0), item.rc]),
  )
  const marginal = Object.fromEntries(
    risk.riskContrib.map((item) => {
      const weight = d.comp.top.find((top) => top.ticker === item.ticker)?.weight ?? 0
      return [String(ids.get(item.ticker) ?? 0), weight > 0 ? (item.rc * risk.vol) / weight : 0]
    }),
  )
  const ladderValue = (level: string) =>
    d.struct.ladder.find((item) => item.level === level)?.value ?? 0
  return {
    volatility: { primary: 'historical', by_method: { historical: hist(risk.vol) } },
    risk_contribution: hist(contribution),
    risk_contribution_ratio: hist(contribution),
    marginal_risk_contribution: hist(marginal),
    l3_effective_count: hist(ladderValue('L3')),
    l4_effective_count: hist(ladderValue('L4')),
    annual_variance: hist(risk.vol * risk.vol),
    calibrated: false,
    instrument_betas: unavailable('not_calibrated', '本地引擎未逐标的校准 Beta'),
    l4_market_source_share: unavailable('not_calibrated', '本地引擎未拆分市场风险来源'),
    l4_largest_source: unavailable('not_calibrated', '本地引擎未拆分最大风险来源'),
  }
}

function buildInputSummary(
  plan: PortfolioPlanInput,
  d: Diagnosis,
  ids: Map<string, number>,
): PlanInputSummary {
  const skipped = new Set(d.meta.skipped.map((item) => item.ticker))
  const seen = new Set<string>()
  const holdings: PlanInputSummary['holdings'] = plan.holdings.map((holding, inputIndex) => {
    const duplicate = seen.has(holding.symbol)
    seen.add(holding.symbol)
    const zeroWeight = Number(holding.weight ?? 1) === 0
    const status = duplicate
      ? 'duplicate'
      : zeroWeight
        ? 'zero_weight'
        : skipped.has(holding.symbol)
          ? 'unresolved'
          : 'resolved'
    return {
      input_index: inputIndex,
      input_symbol: holding.symbol,
      input_weight: holding.weight == null ? null : String(holding.weight),
      normalized_symbol: holding.symbol,
      instrument_id: status === 'resolved' ? ids.get(holding.symbol) ?? null : null,
      name: d.comp.top.find((item) => item.ticker === holding.symbol)?.name ?? null,
      status,
      merged_into_input_index: null,
    }
  })
  const calculationHoldings: CalculationHolding[] = d.comp.top.flatMap((item) => {
    const instrumentId = ids.get(item.ticker)
    return instrumentId == null ? [] : [{
      instrument_id: instrumentId,
      symbol: item.ticker,
      name: item.name,
      input_share: item.weight,
      calculation_weight: item.weight,
    }]
  })
  const unresolvedCount = holdings.filter((holding) => holding.status === 'unresolved').length
  const unresolvedWeight = plan.holdings.length > 0 ? unresolvedCount / plan.holdings.length : 0
  return {
    weight_mode: plan.holdings.every((holding) => holding.weight == null) ? 'equal' : 'user',
    holdings,
    calculation_holdings: calculationHoldings,
    input_weight: 1,
    resolved_weight: 1 - unresolvedWeight,
    unresolved_weight: unresolvedWeight,
    calculation_coverage_ratio: 1 - unresolvedWeight,
    normalized_within_resolved_subset: unresolvedWeight > 0,
  }
}

function buildOptions(d: Diagnosis): ResolvedCalculationOptions {
  return {
    industry_scheme: 'mock_single_layer',
    industry_scheme_version: MOCK_SPEC_VERSION,
    benchmark_instrument_id: null,
    benchmark_version: null,
    correlation_window: { start: d.meta.window.start, end: d.meta.window.end },
    beta_window: { start: d.meta.window.start, end: d.meta.window.end },
    replay_start: d.meta.window.start,
    stats_window: { start: d.meta.window.start, end: d.meta.window.end },
  }
}

function buildPlanResult(plan: PortfolioPlanInput): PlanResult {
  const engine = mockDiagnose(plan.holdings.map((holding) => ({
    ticker: holding.symbol,
    weight: Number(holding.weight ?? 1),
  })))
  const ids = assignInstrumentIds(engine.struct.matrix.tickers)
  const input = buildInputSummary(plan, engine, ids)
  return {
    plan_id: plan.plan_id,
    label: plan.label ?? null,
    run_status: 'partially_succeeded',
    error: null,
    cov: { requested: ['historical'], forward_model: null, primary: 'historical', computed: ['historical'] },
    section_a: ready(buildSectionA(engine)),
    section_b: ready(buildSectionB(engine, ids)),
    section_c: ready(buildSectionC(engine)),
    section_d: ready(buildSectionD(engine, ids)),
    stress_scenarios: unavailableSection('feature_not_available', '压力测试尚未开放'),
    input,
    blindspots: ready(engine.blindSpots.map((spot) => ({
      detector: spot.kind,
      status: spot.hit ? 'triggered' : 'not_triggered',
      severity: spot.hit ? 'medium' : null,
      message: spot.text,
      reason_code: 'not_applicable',
    }))),
    profile: ready({
      label: engine.label,
      top_findings: engine.tags.slice(0, 3),
      confidence: 'medium',
      data_status: 'degraded',
    }),
  }
}

/** 诊断入口：每个 plan 独立计算，保持 before/after 语义。 */
export function mockDiagnosisSnapshot(req: SnapshotRequest): DiagnosisResult {
  if (!req.plans.length) throw new Error('plans 不能为空')
  const plans = req.plans.map(buildPlanResult)
  const firstEngine = mockDiagnose(req.plans[0].holdings.map((holding) => ({
    ticker: holding.symbol,
    weight: Number(holding.weight ?? 1),
  })))
  const qualityPlans: PlanDataQuality[] = plans.map((plan) => ({
    plan_id: plan.plan_id,
    issues: plan.input.holdings
      .filter((holding) => holding.status === 'unresolved')
      .map((holding) => ({
        code: 'unresolved_symbol',
        reason: '标的未识别，未参与计算',
        paths: [`plans[${plan.plan_id}].holdings[${holding.input_index}].symbol`],
      })),
    coverage_summary: { input: plan.input.calculation_coverage_ratio },
    forced_disclosures: [],
  }))
  const intent = req.intent ?? (plans.length > 1 ? 'multi_portfolio' : 'single_portfolio')
  return {
    snapshot_id: generateIdempotencyKey(),
    schema_version: 'diagnosis.v1',
    spec_version: MOCK_SPEC_VERSION,
    as_of_date: firstEngine.meta.window.end,
    data_fingerprint: MOCK_FINGERPRINT,
    data_snapshot_at: `${MOCK_SNAPSHOT_DATE}T15:00:00+08:00`,
    resolved_intent: intent,
    report_mode: intent === 'single_instrument'
      ? 'single_instrument'
      : plans.length > 1 ? 'compare' : 'standard',
    requested_cov_methods: ['historical'],
    run_status: 'partially_succeeded',
    plans,
    comparison: unavailableSection<ComparisonSection>('feature_not_available', '离线 mock 不计算方案间差异'),
    disclosures: ['本报告基于 2026-07-29 的本地静态快照计算。', '本报告不代表用户真实收益。'],
    data_quality: { plans: qualityPlans, forced_disclosures: ['本报告不代表用户真实收益。'] },
    options: buildOptions(firstEngine),
    publication: null,
    base_snapshot_id: null,
    historical_result: false,
    mock: true,
  }
}

/** 标的搜索（mock）：从内置快照池检索，合成 instrument_id。 */
export function mockSearchSymbols(keyword?: string): SymbolSuggestion[] {
  return mockUniverseSearch(keyword).map((item) => ({
    instrument_id: ensureMockId(item.ticker),
    symbol: item.ticker,
    code: item.ticker.split('.')[0],
    name: item.name,
    exchange: item.ticker.endsWith('.SH') ? 'XSHG' : 'XSHE',
    asset_type: 'stock',
    pinyin: item.pinyin,
    industry: item.industry,
    mktcap: item.mktcap,
    pb: item.pb,
    close: item.close,
  }))
}

const mockIdByTicker = new Map<string, number>()
function ensureMockId(ticker: string): number {
  const existing = mockIdByTicker.get(ticker)
  if (existing != null) return existing
  const id = mockIdByTicker.size + 1
  mockIdByTicker.set(ticker, id)
  return id
}
