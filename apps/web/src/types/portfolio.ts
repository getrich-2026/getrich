/* 持仓诊断 - 类型定义（与后端 portfolio_engine.py 输出对齐） */

export interface UniverseItem {
  ticker: string
  name: string
  pinyin: string | null
  industry: string | null
  mktcap: number | null
  pb: number | null
  close: number | null
  roe?: number | null
}

export interface Holding {
  ticker: string
  weight: number
}

export interface DiagWindow { start: string; end: string; days: number }

export interface DiagMeta {
  window: DiagWindow
  source: string
  benchmark: string
  benchmarkName: string
  skipped: { ticker: string; reason: string }[]
  filledDays: Record<string, number>
  mock?: boolean
}

export interface NameWeight { name: string; weight: number }

export interface CompTop {
  ticker: string
  name: string
  industry: string
  weight: number
  mktcap: number | null
  pb: number | null
}

export interface Comp {
  industry: NameWeight[]
  size: NameWeight[]
  style: NameWeight[]
  top: CompTop[]
  hhi: number
  top1: number
  top3: number
  maxIndustry: NameWeight
}

export interface CorrMatrix {
  tickers: string[]
  names: string[]
  corr: number[][]
}

export interface LadderItem { level: string; value: number; question: string }

export interface Struct {
  matrix: CorrMatrix
  avgCorr: number
  highPairs: { a: string; b: string; corr: number }[]
  ladder: LadderItem[]
  pseudoDiversified: boolean
}

export interface RiskContrib { ticker: string; name: string; rc: number }
export interface StressIndustry { name: string; weight: number; shock: number; impact: number }
export interface StressHistory { date: string; benchRet: number; portRet: number }

export interface Risk {
  vol: number
  beta: number
  maxDD: number
  curDD: number
  var95: number
  cvar95: number
  volPercentile: number
  annRet: number
  riskContrib: RiskContrib[]
  stressIndustry: StressIndustry[]
  stressHistory: StressHistory[]
}

export interface Attr {
  r2: number
  idioShare: number
  totalRet: number
  benchTotalRet: number
  betaContrib: number
  alphaResid: number
}

export interface DiagSeries {
  dates: string[]
  portfolio: number[]
  benchmark: number[]
  drawdown: number[]
}

export interface BlindSpot { kind: string; hit: boolean; text: string }

export interface SingleStock {
  ticker: string
  name: string
  industry: string
  mktcap: number | null
  pb: number | null
  roe: number | null
  close: number | null
  vol: number
  beta: number
  r2: number
  maxDD: number
  totalRet: number
}

export interface Diagnosis {
  meta: DiagMeta
  single: boolean
  label: string
  tags: string[]
  verdict: string
  blindSpots: BlindSpot[]
  comp: Comp
  struct: Struct
  risk: Risk
  attr: Attr
  series: DiagSeries
  singleStock?: SingleStock
}

export interface CompareRow {
  label: string
  before: string
  after: string
  delta: number
  better: 'up' | 'down' | 'na'
}

export interface CompareOverlap {
  ticker: string
  name: string
  corrWithBefore: number
  industryDup: boolean
}

export interface IntentGap { intent: string; achieved: boolean; text: string }

export interface CompareResult {
  rows: CompareRow[]
  overlap: CompareOverlap[]
  intentGap: IntentGap | null
  after: Diagnosis
  mock?: boolean
}

export type CompareIntent = 'diversify' | 'derisk' | 'aggressive'
