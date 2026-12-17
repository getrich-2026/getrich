/**
 * 持仓诊断引擎 - 浏览器本地版（离线 mock 降级用）
 *
 * 与后端 portfolio_engine.py 公式完全对齐：
 * 样本 std/cov（ddof=1）、√244 年化、停牌前向填充（导出时已对齐）、
 * 买入并持有回放、Euler 风险分解、Jacobi 特征值有效数。
 */

import { MOCK_MARKET } from './portfolioData'
import type {
  UniverseItem, Holding, Diagnosis, CompareResult, CompareIntent,
  Comp, Struct, Risk, Attr, BlindSpot, NameWeight, SingleStock,
} from '@/types/portfolio'

const TRADING_DAYS = 244
const WINDOW_PRICES = TRADING_DAYS + 1
const EPS = 1e-12

const SIZE_BINS: [number, string][] = [[3000, '大盘(≥3000亿)'], [1000, '中盘(1000-3000亿)'], [0, '小盘(<1000亿)']]

interface NormItem { ticker: string; weight: number }

interface MockCtx {
  dates: string[]
  bench: number[]
  benchRet: number[]
  returns: Record<string, number[]>
  prices: Record<string, number[]>
  statics: Map<string, UniverseItem>
  filledDays: Record<string, number>
}

let ctxCache: MockCtx | null = null

function getCtx(): MockCtx {
  if (ctxCache) return ctxCache
  const m = MOCK_MARKET
  const dates = m.dates.slice(-WINDOW_PRICES)
  const bench = m.bench.slice(-WINDOW_PRICES)
  const offset = m.dates.length - WINDOW_PRICES
  const prices: Record<string, number[]> = {}
  const returns: Record<string, number[]> = {}
  for (const [ticker, vec] of Object.entries(m.bars)) {
    const px = vec.slice(offset)
    if (px.length < WINDOW_PRICES || Number.isNaN(px[0])) continue
    prices[ticker] = px
    returns[ticker] = px.slice(1).map((v, i) => v / px[i] - 1)
  }
  const benchRet = bench.slice(1).map((v, i) => v / bench[i] - 1)
  const statics = new Map(m.universe.map(u => [u.ticker, u]))
  ctxCache = { dates, bench, benchRet, returns, prices, statics, filledDays: m.filledDays }
  return ctxCache
}

/* ─── 基础统计 ────────────────────────────────────────────────────────────── */

const mean = (x: number[]) => x.reduce((a, b) => a + b, 0) / x.length

function std(x: number[]): number {
  const mu = mean(x)
  return Math.sqrt(x.reduce((s, v) => s + (v - mu) ** 2, 0) / (x.length - 1))
}

function cov(a: number[], b: number[]): number {
  const ma = mean(a), mb = mean(b)
  let s = 0
  for (let i = 0; i < a.length; i++) s += (a[i] - ma) * (b[i] - mb)
  return s / (a.length - 1)
}

function corr(a: number[], b: number[]): number {
  const sa = std(a), sb = std(b)
  if (sa < EPS || sb < EPS) return 0
  return cov(a, b) / (sa * sb)
}

/* 对称矩阵特征值（Jacobi 旋转） */
function eigenvaluesSymmetric(m: number[][]): number[] {
  const n = m.length
  const a = m.map(r => [...r])
  for (let iter = 0; iter < 100; iter++) {
    let off = 0
    for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) off += a[i][j] ** 2
    if (off < 1e-12) break
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        if (Math.abs(a[i][j]) < 1e-12) continue
        const theta = (a[j][j] - a[i][i]) / (2 * a[i][j])
        // theta=0（如初始对角全 1）时必须取 45° 旋转，否则 sign(0)=0 导致永不旋转
        const t = theta === 0 ? 1 : Math.sign(theta) / (Math.abs(theta) + Math.sqrt(theta ** 2 + 1))
        const c = 1 / Math.sqrt(t ** 2 + 1)
        const s = t * c
        for (let k = 0; k < n; k++) {
          const aik = a[i][k], ajk = a[j][k]
          a[i][k] = c * aik - s * ajk
          a[j][k] = s * aik + c * ajk
        }
        for (let k = 0; k < n; k++) {
          const aki = a[k][i], akj = a[k][j]
          a[k][i] = c * aki - s * akj
          a[k][j] = s * aki + c * akj
        }
      }
    }
  }
  return a.map((r, i) => Math.max(r[i], 0))
}

/* ─── 组合序列 ────────────────────────────────────────────────────────────── */

function normalize(holdings: Holding[], ctx: MockCtx): NormItem[] {
  const valid = holdings.filter(h => h.weight > 0 && ctx.returns[h.ticker])
  const total = valid.reduce((s, h) => s + h.weight, 0)
  if (total <= 0) return []
  return valid.map(h => ({ ticker: h.ticker, weight: h.weight / total }))
}

function portRet(items: NormItem[], ctx: MockCtx): number[] {
  const out = new Array(ctx.benchRet.length).fill(0)
  for (const it of items) {
    const r = ctx.returns[it.ticker]
    for (let i = 0; i < out.length; i++) out[i] += it.weight * r[i]
  }
  return out
}

function equityCurve(items: NormItem[], ctx: MockCtx): number[] {
  const out = new Array(ctx.dates.length).fill(0)
  for (const it of items) {
    const px = ctx.prices[it.ticker]
    const shares = it.weight / px[0]
    for (let i = 0; i < out.length; i++) out[i] += shares * px[i]
  }
  return out
}

function maxDrawdown(curve: number[]): { maxDD: number; series: number[] } {
  let peak = curve[0]
  let maxDD = 0
  const series = curve.map(v => {
    peak = Math.max(peak, v)
    const dd = v / peak - 1
    maxDD = Math.min(maxDD, dd)
    return dd
  })
  return { maxDD, series }
}

const classifySize = (mktcap: number | null): string => {
  const cap = mktcap ?? 0
  for (const [th, label] of SIZE_BINS) if (cap >= th) return label
  return SIZE_BINS[SIZE_BINS.length - 1][1]
}

const classifyStyle = (pb: number | null): string => {
  const v = pb ?? 999
  if (v < 2) return '价值(PB<2)'
  if (v <= 4) return '均衡(2≤PB≤4)'
  return '成长(PB>4)'
}

/* ─── 四段分析 ────────────────────────────────────────────────────────────── */

function computeComp(items: NormItem[], ctx: MockCtx): Comp {
  const industry = new Map<string, number>()
  const size = new Map<string, number>()
  const style = new Map<string, number>()
  for (const it of items) {
    const st = ctx.statics.get(it.ticker)!
    industry.set(st.industry ?? '-', (industry.get(st.industry ?? '-') ?? 0) + it.weight)
    const sz = classifySize(st.mktcap)
    size.set(sz, (size.get(sz) ?? 0) + it.weight)
    const sy = classifyStyle(st.pb)
    style.set(sy, (style.get(sy) ?? 0) + it.weight)
  }
  const ordered = [...items].sort((a, b) => b.weight - a.weight)
  const indList: NameWeight[] = [...industry.entries()]
    .map(([name, weight]) => ({ name, weight }))
    .sort((a, b) => b.weight - a.weight)
  return {
    industry: indList,
    size: [...size.entries()].map(([name, weight]) => ({ name, weight })),
    style: [...style.entries()].map(([name, weight]) => ({ name, weight })),
    top: ordered.map(it => {
      const st = ctx.statics.get(it.ticker)!
      return { ticker: it.ticker, name: st.name, industry: st.industry ?? '-', weight: it.weight, mktcap: st.mktcap, pb: st.pb }
    }),
    hhi: items.reduce((s, it) => s + it.weight ** 2, 0),
    top1: ordered[0]?.weight ?? 0,
    top3: ordered.slice(0, 3).reduce((s, it) => s + it.weight, 0),
    maxIndustry: indList[0] ?? { name: '-', weight: 0 },
  }
}

function computeStruct(items: NormItem[], ctx: MockCtx): Struct {
  const n = items.length
  const rets = items.map(it => ctx.returns[it.ticker])
  const names = items.map(it => ctx.statics.get(it.ticker)!.name)

  let matrix: number[][] = [[1]]
  let avgCorr = 0
  let highPairs: Struct['highPairs'] = []
  let l2 = 1, l3 = 1, l4 = 1

  if (n > 1) {
    matrix = Array.from({ length: n }, (_, i) =>
      Array.from({ length: n }, (_, j) => (i === j ? 1 : corr(rets[i], rets[j]))))
    const pairs: number[] = []
    highPairs = []
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        pairs.push(matrix[i][j])
        if (matrix[i][j] >= 0.7) highPairs.push({ a: names[i], b: names[j], corr: matrix[i][j] })
      }
    }
    highPairs.sort((a, b) => b.corr - a.corr)
    highPairs = highPairs.slice(0, 6)
    avgCorr = pairs.length ? mean(pairs) : 0

    l2 = 1 / items.reduce((s, it) => s + it.weight ** 2, 0)

    const p = portRet(items, ctx)
    const sp = std(p) || EPS
    const contrib = items.map((it, i) => (it.weight * cov(rets[i], p)) / sp)
    const csum = contrib.reduce((a, b) => a + b, 0) || EPS
    l3 = 1 / contrib.reduce((s, c) => s + (c / csum) ** 2, 0)

    const eig = eigenvaluesSymmetric(matrix)
    const s1 = eig.reduce((a, b) => a + b, 0)
    const s2 = eig.reduce((a, b) => a + b ** 2, 0)
    l4 = (s1 * s1) / (s2 || EPS)
  }

  const pseudo = n >= 6 && (avgCorr >= 0.55 || l4 / n <= 0.4)
  return {
    matrix: { tickers: items.map(it => it.ticker), names, corr: matrix },
    avgCorr,
    highPairs,
    ladder: [
      { level: 'L1', value: n, question: '我买了多少只？' },
      { level: 'L2', value: l2, question: '权重是否过于集中？' },
      { level: 'L3', value: l3, question: '真正有多少只在决定组合风险？' },
      { level: 'L4', value: l4, question: '实际上押注了几个独立风险？' },
    ],
    pseudoDiversified: pseudo,
  }
}

function computeRisk(items: NormItem[], ctx: MockCtx, comp: Comp): Risk & { _dd: number[] } {
  const r = portRet(items, ctx)
  const b = ctx.benchRet
  const curve = equityCurve(items, ctx)

  const vol = std(r) * Math.sqrt(TRADING_DAYS)
  const beta = cov(r, b) / (cov(b, b) || EPS)
  const { maxDD, series: ddSeries } = maxDrawdown(curve)
  const curDD = curve[curve.length - 1] / Math.max(...curve) - 1

  const sortedR = [...r].sort((x, y) => x - y)
  const var95 = sortedR[Math.floor(0.05 * (sortedR.length - 1))]
  const tail = sortedR.slice(0, Math.max(1, Math.floor(0.05 * sortedR.length)))
  const cvar95 = mean(tail)

  const rolling: number[] = []
  for (let i = 60; i <= r.length; i++) rolling.push(std(r.slice(i - 60, i)) * Math.sqrt(TRADING_DAYS))
  const lastVol = rolling[rolling.length - 1]
  const volPercentile = rolling.filter(v => v <= lastVol).length / rolling.length

  const totalRet = curve[curve.length - 1] / curve[0] - 1
  const annRet = Math.pow(1 + totalRet, TRADING_DAYS / r.length) - 1

  const vp = cov(r, r) || EPS
  const contrib = items.map(it => (it.weight * cov(ctx.returns[it.ticker], r)) / vp)
  const csum = contrib.reduce((a, b) => a + b, 0) || EPS
  const riskContrib = items
    .map((it, i) => ({ ticker: it.ticker, name: ctx.statics.get(it.ticker)!.name, rc: contrib[i] / csum }))
    .sort((x, y) => y.rc - x.rc)

  const stressIndustry = comp.industry.map(x => ({ name: x.name, weight: x.weight, shock: -0.2, impact: x.weight * -0.2 }))

  const worstIdx = b.map((v, i) => [v, i] as [number, number]).sort((x, y) => x[0] - y[0]).slice(0, 5)
  const stressHistory = worstIdx
    .map(([bv, i]) => ({ date: ctx.dates[i + 1], benchRet: bv, portRet: r[i] }))
    .sort((x, y) => x.date.localeCompare(y.date))

  return {
    vol, beta, maxDD, curDD, var95, cvar95, volPercentile, annRet,
    riskContrib, stressIndustry, stressHistory, _dd: ddSeries,
  }
}

function computeAttr(items: NormItem[], ctx: MockCtx): Attr {
  const r = portRet(items, ctx)
  const b = ctx.benchRet
  const c = corr(r, b)
  const r2 = c * c
  const curve = equityCurve(items, ctx)
  const totalRet = curve[curve.length - 1] / curve[0] - 1
  const benchTotalRet = ctx.bench[ctx.bench.length - 1] / ctx.bench[0] - 1
  const beta = cov(r, b) / (cov(b, b) || EPS)
  const betaContrib = beta * benchTotalRet
  return { r2, idioShare: 1 - r2, totalRet, benchTotalRet, betaContrib, alphaResid: totalRet - betaContrib }
}

/* ─── 分型 / 盲点 / 结论 ─────────────────────────────────────────────────── */

function computeBlindSpots(items: NormItem[], comp: Comp, struct: Struct): BlindSpot[] {
  const n = items.length
  const spots: BlindSpot[] = []
  const pseudo = struct.pseudoDiversified
  const avgPct = Math.round(struct.avgCorr * 100)
  const l4 = struct.ladder[3].value
  spots.push({
    kind: '伪分散', hit: pseudo,
    text: pseudo
      ? `持有 ${n} 只，但平均两两相关性 ${avgPct}%，独立风险源仅约 ${l4.toFixed(1)} 个——看着分散，实则同涨同跌。`
      : `平均两两相关性 ${avgPct}%，分散结构尚可。`,
  })
  const topStyle = [...comp.style].sort((a, b) => b.weight - a.weight)[0]
  const styleHit = !!topStyle && topStyle.weight >= 0.5 && n > 1
  spots.push({
    kind: '隐性风格押注', hit: styleHit,
    text: styleHit && topStyle
      ? `${(topStyle.weight * 100).toFixed(0)}% 仓位落在「${topStyle.name.split('(')[0]}」风格上，风格切换时可能集体回撤。`
      : '风格分布相对均衡，未见单一风格过半。',
  })
  const maxInd = comp.maxIndustry
  const indHit = maxInd.weight >= 0.35
  spots.push({
    kind: '行业集中', hit: indHit,
    text: indHit
      ? `「${maxInd.name}」占 ${(maxInd.weight * 100).toFixed(0)}%，行业政策/景气一变，组合直接承压。`
      : `最大行业「${maxInd.name}」占 ${(maxInd.weight * 100).toFixed(0)}%，行业依赖度可控。`,
  })
  const hp = struct.highPairs
  spots.push({
    kind: '高相关持仓对', hit: hp.length > 0,
    text: hp.length
      ? `${hp[0].a} 与 ${hp[0].b} 相关性高达 ${hp[0].corr.toFixed(2)}，近乎重复持仓。`
      : '无相关性超过 0.7 的持仓对。',
  })
  return spots
}

function archetype(comp: Comp, struct: Struct, risk: Risk): { label: string; tags: string[] } {
  let label = '均衡型'
  if (comp.top1 >= 0.3 || comp.top3 >= 0.6 || comp.hhi >= 0.18) label = '过度集中型'
  else if (struct.pseudoDiversified) label = '伪分散型'
  else if (comp.maxIndustry.weight >= 0.4) label = '行业押注型'
  else if (risk.vol >= 0.28 || risk.beta >= 1.2) label = '高波动进攻型'
  else if (risk.vol <= 0.15 && risk.beta <= 0.8) label = '防御稳健型'

  const tags = [label]
  if (risk.beta >= 1.1) tags.push('高Beta')
  if (risk.beta <= 0.85) tags.push('低Beta')
  const topStyle = [...comp.style].sort((a, b) => b.weight - a.weight)[0]
  if (topStyle) tags.push(topStyle.name.split('(')[0] + '偏袒')
  if (comp.maxIndustry.weight >= 0.3) tags.push(comp.maxIndustry.name + '重仓')
  return { label, tags }
}

function verdict(n: number, label: string, comp: Comp, risk: Risk, struct: Struct): string {
  if (n === 1) {
    const s = comp.top[0]
    return `这是一笔集中于「${s.name}」的单标的持仓，${s.industry}行业属性鲜明，风险收益完全取决于该个股。`
  }
  const parts = [`这是一个「${label}」组合`]
  const maxInd = comp.maxIndustry
  parts.push(`行业上${maxInd.weight >= 0.35 ? '重仓' : '侧重'}「${maxInd.name}」（${(maxInd.weight * 100).toFixed(0)}%）`)
  parts.push(risk.beta >= 1.1 ? '进攻属性较强' : risk.beta <= 0.85 ? '防御属性较强' : '与市场同向中性')
  if (struct.pseudoDiversified) parts.push(`且${n}只持仓实际仅约${struct.ladder[3].value.toFixed(1)}个独立风险源`)
  return parts.join('，') + '。'
}

function singleStock(items: NormItem[], ctx: MockCtx): SingleStock {
  const it = items[0]
  const st = ctx.statics.get(it.ticker)!
  const r = ctx.returns[it.ticker]
  const b = ctx.benchRet
  const px = ctx.prices[it.ticker]
  const curve = px.map(v => v / px[0])
  const { maxDD } = maxDrawdown(curve)
  const c = corr(r, b)
  return {
    ticker: it.ticker, name: st.name, industry: st.industry ?? '-',
    mktcap: st.mktcap, pb: st.pb, roe: st.roe ?? null, close: st.close,
    vol: std(r) * Math.sqrt(TRADING_DAYS),
    beta: cov(r, b) / (cov(b, b) || EPS),
    r2: c * c,
    maxDD,
    totalRet: curve[curve.length - 1] - 1,
  }
}

/* ─── 对外入口 ────────────────────────────────────────────────────────────── */

export function mockDiagnose(holdings: Holding[]): Diagnosis {
  const ctx = getCtx()
  const skipped = holdings
    .filter(h => !ctx.statics.has(h.ticker))
    .map(h => ({ ticker: h.ticker, reason: '未识别该证券代码/名称，已跳过' }))
  const noData = holdings
    .filter(h => ctx.statics.has(h.ticker) && !ctx.returns[h.ticker] && h.weight > 0)
    .map(h => ({ ticker: h.ticker, reason: '窗口内无可用行情，已跳过' }))

  const items = normalize(holdings, ctx)
  if (!items.length) throw new Error('有效持仓为空（权重需大于 0 且在标的池内）')

  const comp = computeComp(items, ctx)
  const struct = computeStruct(items, ctx)
  const riskFull = computeRisk(items, ctx, comp)
  const attr = computeAttr(items, ctx)
  const blindSpots = computeBlindSpots(items, comp, struct)
  const { label, tags } = archetype(comp, struct, riskFull)
  const curve = equityCurve(items, ctx)

  const { _dd, ...risk } = riskFull
  const single = items.length === 1
  const heldTickers = new Set(items.map(it => it.ticker))
  const filledDays: Record<string, number> = {}
  for (const [t, n] of Object.entries(ctx.filledDays)) if (heldTickers.has(t)) filledDays[t] = n

  const result: Diagnosis = {
    meta: {
      window: { start: ctx.dates[0], end: ctx.dates[ctx.dates.length - 1], days: ctx.benchRet.length },
      source: '前复权日线（本地 mock）',
      benchmark: MOCK_MARKET.benchmarkTicker,
      benchmarkName: MOCK_MARKET.benchmarkName,
      skipped: [...skipped, ...noData],
      filledDays,
      mock: true,
    },
    single,
    label,
    tags,
    verdict: verdict(items.length, label, comp, riskFull, struct),
    blindSpots,
    comp,
    struct,
    risk,
    attr,
    series: {
      dates: ctx.dates,
      portfolio: curve.map(v => v / curve[0]),
      benchmark: ctx.bench.map(v => v / ctx.bench[0]),
      drawdown: _dd,
    },
  }
  if (single) result.singleStock = singleStock(items, ctx)
  return result
}

const pct = (x: number) => `${(x * 100).toFixed(1)}%`

export function mockCompare(before: Holding[], after: Holding[], intent?: CompareIntent): CompareResult {
  const ctx = getCtx()
  const bItems = normalize(before, ctx)
  const aItems = normalize(after, ctx)
  if (!bItems.length || !aItems.length) throw new Error('有效持仓为空（权重需大于 0 且在标的池内）')

  const bDiag = mockDiagnose(before)
  const aDiag = mockDiagnose(after)

  const rows: CompareResult['rows'] = [
    { label: '名义持仓数', before: String(bItems.length), after: String(aItems.length), delta: aItems.length - bItems.length, better: 'na' },
    { label: '独立风险源(L4)', before: bDiag.struct.ladder[3].value.toFixed(1), after: aDiag.struct.ladder[3].value.toFixed(1), delta: aDiag.struct.ladder[3].value - bDiag.struct.ladder[3].value, better: 'up' },
    { label: '平均相关性', before: bDiag.struct.avgCorr.toFixed(2), after: aDiag.struct.avgCorr.toFixed(2), delta: aDiag.struct.avgCorr - bDiag.struct.avgCorr, better: 'down' },
    { label: '年化波动率', before: pct(bDiag.risk.vol), after: pct(aDiag.risk.vol), delta: aDiag.risk.vol - bDiag.risk.vol, better: 'down' },
    { label: '组合Beta', before: bDiag.risk.beta.toFixed(2), after: aDiag.risk.beta.toFixed(2), delta: aDiag.risk.beta - bDiag.risk.beta, better: 'na' },
    { label: '最大回撤(历史)', before: pct(bDiag.risk.maxDD), after: pct(aDiag.risk.maxDD), delta: aDiag.risk.maxDD - bDiag.risk.maxDD, better: 'down' },
    { label: 'CVaR95(单日)', before: pct(bDiag.risk.cvar95), after: pct(aDiag.risk.cvar95), delta: aDiag.risk.cvar95 - bDiag.risk.cvar95, better: 'down' },
    { label: 'HHI集中度', before: bDiag.comp.hhi.toFixed(3), after: aDiag.comp.hhi.toFixed(3), delta: aDiag.comp.hhi - bDiag.comp.hhi, better: 'down' },
    { label: '最大行业占比', before: pct(bDiag.comp.maxIndustry.weight), after: pct(aDiag.comp.maxIndustry.weight), delta: aDiag.comp.maxIndustry.weight - bDiag.comp.maxIndustry.weight, better: 'down' },
  ]

  const beforeTickers = new Set(bItems.map(it => it.ticker))
  const beforeRet = portRet(bItems, ctx)
  const overlap = aItems
    .filter(it => !beforeTickers.has(it.ticker))
    .map(it => ({
      ticker: it.ticker,
      name: ctx.statics.get(it.ticker)!.name,
      corrWithBefore: corr(ctx.returns[it.ticker], beforeRet),
      industryDup: bItems.some(x => ctx.statics.get(x.ticker)!.industry === ctx.statics.get(it.ticker)!.industry),
    }))

  let intentGap: CompareResult['intentGap'] = null
  if (intent) {
    const bs = bDiag.struct, as = aDiag.struct
    let achieved = false
    let text = ''
    if (intent === 'diversify') {
      achieved = as.ladder[3].value > bs.ladder[3].value + 0.05 && as.avgCorr <= bs.avgCorr + 0.01
      text = achieved
        ? `意图达成：独立风险源 ${bs.ladder[3].value.toFixed(1)} → ${as.ladder[3].value.toFixed(1)}，组合确实更分散了。`
        : `意图落空：想更分散，但独立风险源 ${bs.ladder[3].value.toFixed(1)} → ${as.ladder[3].value.toFixed(1)}（平均相关性 ${bs.avgCorr.toFixed(2)} → ${as.avgCorr.toFixed(2)}）。新增标的与旧持仓同涨同跌，相当于没分散。`
    } else if (intent === 'derisk') {
      achieved = aDiag.risk.vol < bDiag.risk.vol - 0.002
      text = achieved
        ? `意图达成：年化波动 ${pct(bDiag.risk.vol)} → ${pct(aDiag.risk.vol)}，风险下降了。`
        : `意图落空：想降风险，但年化波动 ${pct(bDiag.risk.vol)} → ${pct(aDiag.risk.vol)}，不降反升。`
    } else {
      achieved = aDiag.risk.beta > bDiag.risk.beta + 0.02
      text = achieved
        ? `意图达成：Beta ${bDiag.risk.beta.toFixed(2)} → ${aDiag.risk.beta.toFixed(2)}，弹性提高了（注意：这是双向弹性）。`
        : `意图落空：想提高弹性，但 Beta ${bDiag.risk.beta.toFixed(2)} → ${aDiag.risk.beta.toFixed(2)}，几乎没变。`
    }
    intentGap = { intent, achieved, text }
  }

  return { rows, overlap, intentGap, after: aDiag, mock: true }
}

export function mockUniverseSearch(keyword?: string): UniverseItem[] {
  const list = MOCK_MARKET.universe
  const kw = (keyword ?? '').trim().toLowerCase()
  const filtered = !kw
    ? list
    : list.filter(u =>
        u.ticker.toLowerCase().includes(kw) ||
        u.name.toLowerCase().includes(kw) ||
        (u.pinyin ?? '').toLowerCase().startsWith(kw))
  return filtered.slice(0, 50)
}
