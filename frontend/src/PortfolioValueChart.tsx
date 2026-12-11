import { useLayoutEffect, useRef, useState } from 'react'
import * as echarts from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { readChartTheme } from './chartTheme'
import type { PortfolioHistory } from './api'

echarts.use([LineChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer])

export default function PortfolioValueChart({ history, chinese = false, transitionKey }: {
  history: PortfolioHistory | null
  chinese?: boolean
  transitionKey?: string
}) {
  const host = useRef<HTMLDivElement>(null)
  const [showValue, setShowValue] = useState(true)
  const [showCost, setShowCost] = useState(true)
  const [dynamicAxis, setDynamicAxis] = useState(true)
  const valueLabel = chinese ? '市值' : 'Market value'
  const costLabel = chinese ? '持仓成本' : 'Remaining cost basis'
  const hasCost = Boolean(history?.points.some(point => point.remaining_cost_basis != null))
  useLayoutEffect(() => {
    if (!history) return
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
      legend: { show: false, selected: { [valueLabel]: showValue, [costLabel]: showCost } },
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
        type: 'value', scale: dynamicAxis,
        axisLabel: { color: theme.muted, formatter: (value: number) => compact.format(value) },
        splitLine: { lineStyle: { color: theme.border } },
      },
      series: [{
        type: 'line', name: valueLabel, showSymbol: history.points.length === 1 || history.points.some(point => point.market_value === null),
        symbolSize: 5,
        connectNulls: false, lineStyle: { width: 2 }, areaStyle: { opacity: 0.18 },
        data: history.points.map(point => point.market_value === null ? null : Number(point.market_value)),
      }, ...(hasCost ? [{
        type: 'line' as const, name: costLabel, showSymbol: history.points.length === 1,
        symbolSize: 5, step: 'end' as const, lineStyle: { width: 2, type: 'dashed' as const },
        data: history.points.map(point => point.remaining_cost_basis == null ? null : Number(point.remaining_cost_basis)),
      }] : [])],
    })
    return () => { observer.disconnect(); chart.dispose() }
  }, [history, chinese, valueLabel, costLabel, hasCost, showValue, showCost, dynamicAxis, transitionKey])

  if (!history) return null

  return <>
    <div className="portfolio-chart-legend" role="group" aria-label={chinese ? '图表显示设置' : 'Chart display options'}>
      <label>
        <input type="checkbox" checked={showValue} onChange={event => setShowValue(event.target.checked)} />
        <span className="portfolio-legend-line" aria-hidden="true" />
        {valueLabel}
      </label>
      {hasCost && <label>
        <input type="checkbox" checked={showCost} onChange={event => setShowCost(event.target.checked)} />
        <span className="portfolio-legend-line cost" aria-hidden="true" />
        {costLabel}
      </label>}
      <label>
        <input type="checkbox" checked={dynamicAxis} onChange={event => setDynamicAxis(event.target.checked)} />
        {chinese ? '动态 Y 轴' : 'Dynamic Y-axis'}
      </label>
    </div>
    <div key={transitionKey} className={transitionKey ? 'chart chart-content chart-enter' : 'chart chart-content'}
      data-ready="true" ref={host} role="img"
      aria-label={chinese ? '按交易日绘制的持仓历史图表' : 'Portfolio history by trading day'} />
  </>
}
