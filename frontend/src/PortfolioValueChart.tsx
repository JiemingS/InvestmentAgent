import { useLayoutEffect, useRef } from 'react'
import * as echarts from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { readChartTheme } from './chartTheme'
import type { PortfolioHistory } from './api'

echarts.use([LineChart, GridComponent, TooltipComponent, CanvasRenderer])

export default function PortfolioValueChart({ history, chinese = false }: {
  history: PortfolioHistory
  chinese?: boolean
}) {
  const host = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const element = host.current!
    const theme = readChartTheme(element)
    const chart = echarts.init(element)
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(element)
    const currency = { style: 'currency', currency: 'USD' } as const
    const usd = new Intl.NumberFormat('en-US', currency)
    const compact = new Intl.NumberFormat('en-US', { ...currency, notation: 'compact' })
    chart.setOption({
      animation: false,
      color: theme.series,
      textStyle: { color: theme.text },
      grid: { left: 12, right: 20, top: 24, bottom: 12, containLabel: true },
      tooltip: {
        backgroundColor: theme.surface, borderColor: theme.muted, textStyle: { color: theme.text },
        trigger: 'axis', axisPointer: { lineStyle: { color: theme.focus } },
        valueFormatter: (value: unknown) => value == null ? (chinese ? '暂无估值' : 'Unavailable') : usd.format(Number(value)),
      },
      xAxis: {
        type: 'category', boundaryGap: false, axisLine: { lineStyle: { color: theme.muted } },
        axisLabel: { color: theme.muted }, data: history.points.map(point => point.date),
      },
      yAxis: {
        type: 'value', axisLabel: { color: theme.muted, formatter: (value: number) => compact.format(value) },
        splitLine: { lineStyle: { color: theme.border } },
      },
      series: [{
        type: 'line', name: chinese ? '市值' : 'Market value', showSymbol: history.points.length === 1 || history.points.some(point => point.market_value === null),
        symbolSize: 5,
        connectNulls: false, lineStyle: { width: 2 }, areaStyle: { opacity: 0.18 },
        data: history.points.map(point => point.market_value === null ? null : Number(point.market_value)),
      }],
    })
    return () => { observer.disconnect(); chart.dispose() }
  }, [history, chinese])

  return <div className="chart chart-content" data-ready="true" ref={host} role="img"
    aria-label={chinese ? '按交易日绘制的历史市值曲线' : 'Historical market value by trading day'} />
}
