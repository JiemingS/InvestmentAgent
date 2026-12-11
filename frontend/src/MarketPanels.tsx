import { lazy, Suspense, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from 'react'
import * as echarts from 'echarts/core'
import { PieChart } from 'echarts/charts'
import { TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { loadHistory, loadMarket } from './api'
import type { MarketHistory, PortfolioHistory, Position, Trade } from './api'
import { readChartTheme } from './chartTheme'
import PortfolioValueChart from './PortfolioValueChart'
import { daysAgo, quoteTime } from './format'

const Candles = lazy(() => import('./Candles'))

echarts.use([PieChart, TooltipComponent, CanvasRenderer])
function chartOptions(theme: ReturnType<typeof readChartTheme>) {
  return {
    color: theme.series,
    textStyle: { color: theme.text },
  }
}

function tooltipColors(theme: ReturnType<typeof readChartTheme>) {
  return { backgroundColor: theme.surface, borderColor: theme.muted, textStyle: { color: theme.text } }
}

function initChart(host: HTMLDivElement) {
  const chart = echarts.init(host)
  const observer = new ResizeObserver(() => chart.resize())
  observer.observe(host)
  return { chart, dispose: () => { observer.disconnect(); chart.dispose() } }
}

function PortfolioCharts({ history, range, positions, failed, valuationLoading, valuationUnavailable }: {
  history: PortfolioHistory | null; range: ChartRange; positions: Position[]; failed: boolean
  valuationLoading: boolean; valuationUnavailable: boolean
}) {
  const allocationHost = useRef<HTMLDivElement>(null)
  const allocationChart = useRef<ReturnType<typeof echarts.init>>(null)
  const showHistory = Boolean(history?.points.some(point =>
    point.market_value !== null || point.remaining_cost_basis != null))
  const hasAllocation = positions.length > 0 && positions.every(position => position.market_value !== null)

  useLayoutEffect(() => {
    const allocation = initChart(allocationHost.current!)
    allocationChart.current = allocation.chart
    return allocation.dispose
  }, [])

  useLayoutEffect(() => {
    if (!hasAllocation) return
    const theme = readChartTheme(allocationHost.current!)
    allocationChart.current?.setOption({
      ...chartOptions(theme),
      animation: false,
      tooltip: { ...tooltipColors(theme), trigger: 'item', valueFormatter: (value: unknown) => usd.format(Number(value)) },
      series: [{
        type: 'pie', radius: ['46%', '72%'], label: { color: theme.text, formatter: '{b}\n{d}%' },
        data: positions.map(position => ({ name: position.symbol, value: Number(position.market_value) })),
      }],
    })
  }, [positions, hasAllocation])

  return <div className="market-grid">
    <section className="panel">
      <h2>Portfolio market value</h2>
      <div className="chart-frame" aria-busy={!history && !failed}>
        <PortfolioValueChart history={showHistory ? history : null} transitionKey={range} />
        {!showHistory && <p className="chart-placeholder muted">{failed ? 'Portfolio history unavailable.' :
          history ? 'No historical prices for the selected period.' : 'Loading portfolio history…'}</p>}
      </div>
      {history?.warnings.map(warning => <p className="chart-note" key={warning}>{warning}</p>)}
    </section>
    <section className="panel">
      <h2>Allocation by market value</h2>
      <div className="chart-frame" aria-busy={valuationLoading}>
        <div className="chart chart-content" data-ready={hasAllocation} ref={allocationHost}
          role="img" aria-hidden={!hasAllocation} aria-label="Current allocation by symbol" />
        {!hasAllocation && <p className="chart-placeholder muted">{valuationLoading ? 'Loading allocation…' :
          valuationUnavailable ? 'Allocation unavailable.' :
            positions.length ? 'Allocation requires a quote for every open position.' : 'No open positions.'}</p>}
      </div>
    </section>
  </div>
}

const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

const ranges = [
  ['week', '1 week'], ['1', '1 month'], ['3', '3 months'],
  ['6', '6 months'], ['12', '1 year'], ['all', 'ALL'],
] as const
export type ChartRange = typeof ranges[number][0]

function rangeStart(range: ChartRange, end: string, firstTrade: string | undefined) {
  if (range === 'week') return daysAgo(7)
  const date = new Date(`${range === 'all' ? firstTrade ?? end : end}T00:00:00Z`)
  if (range === 'all') {
    date.setUTCDate(date.getUTCDate() - 1)
  } else {
    const day = date.getUTCDate()
    date.setUTCDate(1)
    date.setUTCMonth(date.getUTCMonth() - Number(range))
    const lastDay = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).getUTCDate()
    date.setUTCDate(Math.min(day, lastDay))
  }
  return date.toISOString().slice(0, 10)
}

type RangeScope = Record<ChartRange, string>
type RangeResult<T> = { data?: T; error?: string }

function usePrefetchedRanges<T>(scope: object, range: ChartRange, enabled: boolean,
  load: (range: ChartRange, signal: AbortSignal) => Promise<T>) {
  const [cache, setCache] = useState<{ scope: object; results: Partial<Record<ChartRange, RangeResult<T>>> }>()
  const save = (target: object, key: ChartRange, result: RangeResult<T>) => {
    setCache(previous => ({
      scope: target, results: { ...(previous?.scope === target ? previous.results : {}), [key]: result },
    }))
  }
  const preload = useEffectEvent((controller: AbortController) => {
    const order = [range, ...ranges.map(([key]) => key).filter(key => key !== range)]
    for (const key of order) {
      load(key, controller.signal).then(data => {
        if (!controller.signal.aborted) save(scope, key, { data })
      }).catch(error => {
        if (!controller.signal.aborted) save(scope, key, { error: error.message })
      })
    }
  })
  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    preload(controller)
    return () => controller.abort()
  }, [scope, enabled])

  return cache?.scope === scope ? cache.results[range] : undefined
}

export default function MarketPanels({
  account, trades, positions, valuationLoading, valuationUnavailable, onRefresh, range, onRangeChange,
}: {
  account?: string
  trades: Trade[]
  positions: Position[]
  valuationLoading: boolean
  valuationUnavailable: boolean
  onRefresh: () => Promise<void>
  range: ChartRange
  onRangeChange: (range: ChartRange) => void
}) {
  const symbols = useMemo(() => [...new Set(trades.map(trade => trade.symbol))].sort(), [trades])
  const [selection, setSelection] = useState('')
  const symbol = symbols.includes(selection) ? selection : symbols[0]
  const end = daysAgo()
  const firstTrade = trades.reduce<string | undefined>((first, trade) =>
    trade.trade_date <= end && (!first || trade.trade_date < first) ? trade.trade_date : first, undefined)
  const starts = useMemo(() => Object.fromEntries(ranges.map(([key]) =>
    [key, rangeStart(key, end, firstTrade)])) as RangeScope, [end, firstTrade])
  const start = starts[range]
  const historyScope = useMemo(() => ({ starts, account, trades }), [starts, account, trades])
  const [marketRevision, setMarketRevision] = useState(0)
  const marketScope = useMemo(() => ({ starts, symbol, marketRevision }), [starts, symbol, marketRevision])
  const [refreshing, setRefreshing] = useState(false)
  const [refreshError, setRefreshError] = useState<string>()
  const forceController = useRef<AbortController>(null)
  const historyResult = usePrefetchedRanges(historyScope, range, true, async (key, signal) => {
    const start = starts[key]
    const data = await loadHistory(start, end, signal, account)
    // A weekend or holiday before the first trade has no market session, but the portfolio starts at zero.
    if (key === 'all' && firstTrade && data.points[0]?.date !== start) {
      return { ...data, points: [{ date: start, market_value: '0', remaining_cost_basis: '0' }, ...data.points] }
    }
    return data
  })
  const currentMarket = usePrefetchedRanges(marketScope, range, Boolean(symbol),
    (key, signal) => loadMarket(symbol, starts[key], end, signal))
  const history = historyResult?.data ?? null
  const historyError = historyResult?.error
  const market = currentMarket?.data
  const marketError = refreshError ?? currentMarket?.error
  const markers = useMemo(() => trades.filter(
    trade => trade.symbol === symbol && trade.trade_date >= start && trade.trade_date <= end,
  ), [trades, symbol, start, end])

  useEffect(() => () => {
    forceController.current?.abort()
    forceController.current = null
  }, [])

  async function forceRefresh() {
    if (!symbol) return
    const controller = new AbortController()
    forceController.current = controller
    setRefreshing(true)
    setRefreshError(undefined)
    try {
      await loadMarket(symbol, start, end, controller.signal, true)
      if (!controller.signal.aborted) {
        setMarketRevision(revision => revision + 1)
        await onRefresh()
      }
    } catch (error) {
      if (!controller.signal.aborted) setRefreshError(error instanceof Error ? error.message : String(error))
    } finally {
      if (forceController.current === controller) {
        forceController.current = null
        setRefreshing(false)
      }
    }
  }

  return <section className="market-section" aria-label="Market charts">
    <div className="section-bar">
      <h2>Market charts</h2>
      <label>Range<select value={range} disabled={refreshing} onChange={event => {
        const selected = ranges.find(([value]) => value === event.target.value)
        if (selected) {
          setRefreshError(undefined)
          onRangeChange(selected[0])
        }
      }}>
        {ranges.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
    </div>
    {historyError && <p className="feedback error" role="alert">{historyError}</p>}
    <PortfolioCharts history={history} range={range} positions={positions} failed={Boolean(historyError)}
      valuationLoading={valuationLoading} valuationUnavailable={valuationUnavailable} />
    {symbol && <section className="panel">
      <div className="section-bar">
        <h2>Daily prices</h2>
        <div className="chart-controls">
          <label>Symbol<select value={symbol} disabled={refreshing} onChange={event => { setRefreshError(undefined); setSelection(event.target.value) }}>
            {symbols.map(item => <option key={item}>{item}</option>)}
          </select></label>
          <button className="secondary" type="button" disabled={refreshing || !currentMarket} onClick={() => void forceRefresh()}>
            {refreshing ? 'Refreshing…' : 'Refresh prices'}
          </button>
        </div>
      </div>
      {marketError && <p className="feedback error" role="alert">{marketError}</p>}
      {market?.warning && <p className="chart-note" role="status">{market.warning}</p>}
      {market?.as_of && <p className="chart-note">
        {market.provider} · {market.is_stale ? 'Stale cache · ' : ''}
        {market.bars.at(-1)?.is_final ? 'Daily close' : 'Partial daily bar'} · {quoteTime(market.as_of)}
      </p>}
      <div className="chart-frame candles" aria-busy={!currentMarket || refreshing}>
        {market && market.bars.length > 0 && <div key={range} className="chart-content chart-enter">
          <Suspense fallback={<p className="chart-placeholder muted">Loading price chart…</p>}>
            <Candles history={market} trades={markers} />
          </Suspense>
        </div>}
        {!market?.bars.length && <p className="chart-placeholder muted">
          {currentMarket ? 'No cached daily bars for this range.' : 'Loading prices…'}
        </p>}
      </div>
    </section>}
  </section>
}
