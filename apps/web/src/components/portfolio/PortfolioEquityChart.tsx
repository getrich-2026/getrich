import { useEffect, useRef } from 'react'
import * as echarts from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { ReplaySeries } from '@/types/diagnosis'
import { drawdownFromReplay } from '@/types/diagnosis'

echarts.use([LineChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer])

/* 组合买入并持有回放：组合净值 + 回撤子图（v1.1.0：无基准线，基准对比靠标量指标） */
export default function PortfolioEquityChart({ replay }: {
  replay: ReplaySeries
}) {
  const chartRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!chartRef.current) return
    const chart = echarts.init(chartRef.current)
    const { dates, nav } = replay
    const drawdown = drawdownFromReplay(replay)

    chart.setOption({
      animation: true,
      animationDuration: 500,
      grid: [
        { left: 56, right: 20, top: 36, height: '56%' },
        { left: 56, right: 20, top: '74%', height: '16%' },
      ],
      xAxis: [
        {
          type: 'category', data: dates, gridIndex: 0,
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: {
            color: '#9CA3AF', fontSize: 11,
            interval: Math.max(0, Math.floor(dates.length / 6) - 1),
          },
        },
        {
          type: 'category', data: dates, gridIndex: 1,
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: { show: false },
        },
      ],
      yAxis: [
        {
          type: 'value', gridIndex: 0, scale: true,
          axisLine: { show: false }, axisTick: { show: false },
          splitLine: { lineStyle: { color: '#F0F0F0' } },
          axisLabel: { color: '#9CA3AF', fontSize: 11, formatter: (v: number) => v.toFixed(2) },
        },
        {
          type: 'value', gridIndex: 1,
          axisLine: { show: false }, axisTick: { show: false },
          splitLine: { show: false },
          axisLabel: { color: '#9CA3AF', fontSize: 11, formatter: (v: number) => `${(v * 100).toFixed(0)}%` },
        },
      ],
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#fff',
        borderColor: 'transparent',
        borderRadius: 8,
        padding: [12, 16],
        textStyle: { color: '#1A1D24', fontSize: 12 },
        extraCssText: 'box-shadow: 0 4px 12px rgba(0,0,0,0.08);',
        formatter: (params: unknown) => {
          interface TipItem { axisValue?: string; seriesName?: string; marker?: string; value?: unknown }
          const items = (Array.isArray(params) ? params : [params]) as TipItem[]
          const date = items[0]?.axisValue ?? ''
          const lines = items
            .filter((p) => p.seriesName !== '回撤')
            .map((p) =>
              `<div style="display:flex;justify-content:space-between;gap:24px;margin-top:4px">
                <span style="color:#9CA3AF">${p.marker ?? ''}${p.seriesName ?? ''}</span>
                <span style="font-weight:600">${Number(p.value).toFixed(4)}</span>
              </div>`
            ).join('')
          return `<div style="font-size:11px;color:#9CA3AF;margin-bottom:2px">${date}</div>${lines}`
        },
      },
      legend: {
        data: ['组合净值'],
        right: 0, top: 0,
        textStyle: { color: '#6B7280', fontSize: 12 },
        itemWidth: 16, itemHeight: 2,
      },
      series: [
        {
          name: '组合净值', type: 'line', data: nav,
          smooth: false, symbol: 'none',
          lineStyle: { color: '#E8473F', width: 2 },
          xAxisIndex: 0, yAxisIndex: 0,
        },
        {
          name: '回撤', type: 'line', data: drawdown,
          smooth: false, symbol: 'none',
          lineStyle: { color: '#E8473F', width: 0 },
          areaStyle: { color: 'rgba(232, 71, 63, 0.15)' },
          xAxisIndex: 1, yAxisIndex: 1,
        },
      ],
    }, true)

    const handleResize = () => chart.resize()
    window.addEventListener('resize', handleResize)
    return () => {
      window.removeEventListener('resize', handleResize)
      chart.dispose()
    }
  }, [replay])

  return <div ref={chartRef} style={{ width: '100%', height: 340 }} />
}
