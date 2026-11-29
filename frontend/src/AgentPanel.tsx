import { Fragment, lazy, Suspense, useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { quoteTime } from './format'
import { request } from './api'
import type { PortfolioHistory } from './api'
import QuickPrompts from './QuickPrompts'
import { publishSubmission, publishWorkflow, RequestStatus, requestProgress } from './AgentStatus'
import type { WorkflowStatus } from './AgentStatus'

const PortfolioValueChart = lazy(() => import('./PortfolioValueChart'))

type Activity = {
  id: number
  tool: string
  status: 'running' | 'ok' | 'warning' | 'error' | 'timeout' | 'rejected'
  at: string
  detail: string | null
  arguments: Record<string, unknown> | null
  duration_ms: number | null
}

type Source = {
  id: string
  kind: 'portfolio' | 'market' | 'calendar' | 'news' | 'clock'
  text?: string
  title: string
  url: string | null
  observed_at: string | null
  retrieved_at: string
  fetched_at: string | null
  fetched_url: string | null
  stale: boolean
  excerpt: string | null
  fetch_error: string | null
}

type Answer = {
  model: string
  completed_at: string
  status: 'complete' | 'partial' | 'unavailable'
  mode: 'direct' | 'tool' | 'hybrid' | null
  direct_answer: string | null
  paragraphs?: { heading: string | null; text: string; citations: string[] }[]
  sections: { title: string; items: { text: string; citations: string[] }[] }[]
  sources: Source[]
  warnings: string[]
  portfolio_chart?: PortfolioHistory | null
  workflow?: WorkflowStatus | null
}

type StreamEvent =
  | { type: 'activity'; activity: Activity }
  | { type: 'workflow'; workflow: WorkflowStatus }
  | { type: 'result'; result: Answer }
  | { type: 'error'; message: string }
  | { type: 'waiting' }

type Turn = {
  id: string
  workflow?: WorkflowStatus
  question: string
  created_at: string
  status: 'pending' | 'complete' | 'failed' | 'interrupted'
  activity: Activity[]
  result: Answer | null
  error: string | null
  workflow_enabled?: boolean
  retired?: boolean
  pending_approval?: string | null
  prior_attempts?: Pick<Turn, 'status' | 'activity' | 'result' | 'error'>[]
}

type Conversation = { id: string; title: string; updated_at: string }
type Thread = Conversation & { turns: Turn[] }
const api = '/agent/conversations'
const selectionKey = 'investment-agent.selected-conversation'

const toolLabels: Record<string, string> = {
  get_local_datetime: 'Local date and time',
  get_portfolio: 'Local holdings',
  get_transactions: 'Local transactions',
  get_current_valuations: 'Current valuations',
  get_market_history: 'Market history',
  get_economic_events: 'Official economic calendars',
  web_search: 'Exa web search',
  web_fetch: 'Public page fetch',
  get_portfolio_history: 'Portfolio history',
  get_portfolio_performance: 'Portfolio performance',
  research_news: 'News research',
  get_prediction_markets: 'Prediction markets',
  verify_public_sources: 'Supplemental public search',
  review_evidence_gaps: 'Review evidence gaps',
  synthesize_research: 'Research synthesis',
  unknown_tool: 'Unrecognized tool',
}

const statusLabels = {
  running: 'Running', ok: 'Complete', warning: 'Source warning', error: 'Failed', timeout: 'Timed out', rejected: 'Rejected',
}

const example = 'Analyze my current VOO and QQQM holdings. Use recent daily prices, news from the past seven days, and economic events from the previous seven days and upcoming fourteen days.'

async function receive(
  conversation: string,
  turn: Pick<Turn, 'id' | 'question'> & { approval?: boolean },
  signal: AbortSignal,
  onEvent: (event: StreamEvent) => void,
) {
  const response = await fetch('/api' + api + '/' + conversation + '/messages?stream=true&events=v1', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(turn),
    signal,
  })
  if (!response.ok || !response.body) {
    const data = await response.json().catch(() => null)
    throw new Error(typeof data?.detail === 'string' ? data.detail : 'The local Agent API could not be reached.')
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  let finished = false
  function consume(line: string) {
    if (!line.trim()) return
    const event: StreamEvent = JSON.parse(line)
    onEvent(event)
    if (event.type === 'result' || event.type === 'error') finished = true
  }
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      pending += decoder.decode(value, { stream: true })
      const lines = pending.split('\n')
      pending = lines.pop() ?? ''
      lines.forEach(consume)
    }
    consume(pending + decoder.decode())
    if (!finished) throw new Error('The connection closed before the local analysis finished.')
  } finally {
    reader.releaseLock()
  }
}

function AnalysisParagraph({ text, references }: { text: string; references: ReactNode }) {
  const lines = text.trim().split(/\r?\n/)
  if (lines.every(line => line.startsWith('- '))) {
    return <ul className="research-copy">{lines.map((line, index) => <li key={index}>
      {line.slice(2)} {index === lines.length - 1 && references}
    </li>)}</ul>
  }

  if (lines.length >= 3 && lines.every(line => line.startsWith('|') && line.endsWith('|'))) {
    const [head, separator, ...rows] = lines.map(line => line.slice(1, -1).split('|').map(cell => cell.trim()))
    if (separator.every(cell => /^:?-{3,}:?$/.test(cell)) &&
        [separator, ...rows].every(row => row.length === head.length)) {
      return <div className="agent-analysis-table">
        <table>
          <thead><tr>{head.map((cell, index) => <th key={index} scope="col">{cell}</th>)}</tr></thead>
          <tbody>{rows.map((row, index) => <tr key={index}>
            {row.map((cell, column) => <td key={column}>{cell}</td>)}
          </tr>)}</tbody>
        </table>
        {references}
      </div>
    }
  }

  return <p className="agent-direct research-copy">{text} {references}</p>
}

function AnswerView({ turn, answer, question }: { turn: string; answer: Answer; question: string }) {
  const chinese = /[\u3400-\u9fff]/.test(question)
  const chart = answer.portfolio_chart
  const showChart = chart?.points.some(point => point.market_value !== null)
  function citations(ids: string[]) {
    return ids.map(id => <a key={id} className="citation"
      href={'#agent-source-' + turn + '-' + id} aria-label={(chinese ? '来源 ' : 'Source ') + id}>[{id}]</a>)
  }
  return <>
    <p className="muted">
      {chinese && answer.model === 'deterministic' ? '本地计算' : answer.model} · {quoteTime(answer.completed_at)}
      {answer.status === 'partial' ? (chinese ? ' · 部分数据可用' : ' · Partial evidence') :
        answer.status === 'unavailable' ? (chinese ? ' · 暂无可用数据' : ' · Evidence unavailable') : ''}
    </p>
    {answer.paragraphs?.map((paragraph, index) => <Fragment key={index}>
      {paragraph.heading && <h3>{paragraph.heading}</h3>}
      <AnalysisParagraph text={paragraph.text} references={citations(paragraph.citations)} />
    </Fragment>)}
    {answer.sections.map(section => <section className="agent-answer-section" key={section.title}>
      <h3>{section.title}</h3>
      <ul>{section.items.map((item, index) => <li key={index}>
        {item.text} {citations(item.citations)}
      </li>)}</ul>
    </section>)}
    {answer.direct_answer && <p className="agent-direct research-copy">{answer.direct_answer}</p>}
    {!answer.paragraphs?.length && !answer.sections.length && !answer.direct_answer && <p className="research-copy">No source-backed answer is available for this request.</p>}
    {chart && showChart && <section className="agent-answer-section">
      <h3>{chinese ? '历史市值曲线' : 'Historical portfolio market value'}</h3>
      <div className="chart-frame">
        <Suspense fallback={<p className="chart-placeholder muted">{chinese ? '正在加载图表…' : 'Loading chart…'}</p>}>
          <PortfolioValueChart history={chart} chinese={chinese} />
        </Suspense>
      </div>
    </section>}
    {answer.warnings.length > 0 && <section className="agent-answer-section">
      <h3>{chinese ? '数据限制' : 'Source limitations'}</h3>
      <ul>{answer.warnings.map(warning => <li key={warning}>{warning}</li>)}</ul>
    </section>}
    {answer.sources.length > 0 && <section className="agent-answer-section">
      <h3>{chinese ? '数据来源与更新时间' : 'Sources and freshness'}</h3>
      <ul className="agent-sources">{answer.sources.map(source => <li key={source.id} id={'agent-source-' + turn + '-' + source.id}>
        <strong>[{source.id}] {source.url
          ? <a href={source.url} target="_blank" rel="noreferrer">{source.title}</a> : source.title}</strong>
        <p className="muted">
          {source.stale ? (chinese ? '可能过期或不完整 · ' : 'Stale or incomplete · ') : ''}
          {source.observed_at && <>{source.kind === 'news' ? (chinese ? '发布' : 'Published') :
            source.kind === 'calendar' ? (chinese ? '预约时间' : 'Scheduled') : (chinese ? '截至' : 'As of')} {quoteTime(source.observed_at)} · </>}
          {chinese ? '更新' : source.kind === 'calendar' ? 'Verified' : 'Retrieved'} {quoteTime(source.retrieved_at)}
          {source.fetched_at && <> · Page fetched {quoteTime(source.fetched_at)}</>}
        </p>
        {source.text && source.kind !== 'news' && <details>
          <summary>{chinese ? '查看证据' : 'View evidence'}</summary>
          <p className="research-copy">{source.text}</p>
        </details>}
        {source.fetch_error && <p className="muted">{source.fetch_error}</p>}
        {source.excerpt && <details><summary>{source.fetched_at ? 'Public page excerpt' : 'Exa search excerpt'}</summary>
          {source.fetched_url && source.fetched_url !== source.url &&
            <a href={source.fetched_url} target="_blank" rel="noreferrer">Retrieved page</a>}
          <p className="research-copy">{source.excerpt}</p>
        </details>}
      </li>)}</ul>
    </section>}
  </>
}

function ToolActivity({ activity }: { activity: Activity[] }) {
  const latest = [...new Map(activity.map(item => [item.id, item])).values()]
  if (!latest.length) return <p className="muted">No tool activity yet.</p>
  return <ul className="agent-activity">{latest.map(item => <li key={item.id}>
      <strong>{toolLabels[item.tool] ?? item.tool}</strong> · {statusLabels[item.status]}
      <span className="muted"> · {quoteTime(item.at)}{item.duration_ms != null ? ' · ' + item.duration_ms + ' ms' : ''}</span>
      {item.detail && <p className="muted">{item.detail}</p>}
      {item.arguments && <p className="muted">{Object.entries(item.arguments).map(([key, value]) =>
        key + '=' + JSON.stringify(value)).join(' · ')}</p>}
    </li>)}</ul>
}

function ToolHistory({ activity, running = false }: { activity: Activity[]; running?: boolean }) {
  return activity.length > 0 && <details className="agent-answer-section" open={running}>
    <summary>Tool activity</summary>
    <ToolActivity activity={activity} />
  </details>
}

function errorText(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}

export default function AgentPanel() {
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [thread, setThread] = useState<Thread | null>(null)
  const [question, setQuestion] = useState('')
  const [pending, setPending] = useState<{ conversation: string; turn: string } | null>(null)
  const [sending, setSending] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const active = useRef<AbortController | null>(null)
  const selected = useRef<string | null>(null)
  const threadEnd = useRef<HTMLDivElement>(null)

  async function refreshList() {
    const latest = await request<Conversation[]>(api)
    setConversations(latest)
    return latest
  }

  async function open(id: string) {
    selected.current = id
    localStorage.setItem(selectionKey, id)
    setThread(null)
    setQuestion('')
    setError('')
    setLoading(true)
    try {
      const data = await request<Thread>(api + '/' + id)
      if (selected.current === id) setThread(data)
    } catch (reason) {
      if (selected.current === id) setError(errorText(reason))
    } finally {
      if (selected.current === id) setLoading(false)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    request<Conversation[]>(api, { signal: controller.signal }).then(items => {
      if (controller.signal.aborted) return
      setConversations(items)
      const restored = localStorage.getItem(selectionKey)
      const next = items.find(item => item.id === restored) ?? items[0]
      if (next) void open(next.id)
      else setLoading(false)
    }).catch(reason => {
      if (!controller.signal.aborted) { setError(errorText(reason)); setLoading(false) }
    })
    return () => { controller.abort(); active.current?.abort() }
  }, [])

  const viewedPending = thread?.turns.some(turn => turn.status === 'pending') ?? false
  const pollingID = viewedPending && thread && pending?.conversation !== thread.id ? thread.id : null
  useEffect(() => {
    if (!pollingID) return
    let stopped = false
    const timer = window.setInterval(() => {
      void request<Thread>(api + '/' + pollingID).then(data => {
        if (!stopped && selected.current === pollingID) setThread(data)
      }).catch(() => {})
    }, 1500)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [pollingID])

  useEffect(() => {
    threadEnd.current?.scrollIntoView({ block: 'end' })
  }, [thread?.id, thread?.turns.length, pending?.turn])

  async function newChat() {
    setError('')
    try {
      const item = await request<Conversation>(api, { method: 'POST' })
      await open(item.id)
      await refreshList()
    } catch (reason) {
      setError(errorText(reason))
    }
  }

  async function rename(item: Conversation) {
    const title = window.prompt('Conversation title', item.title)?.trim()
    if (!title || title === item.title) return
    setError('')
    try {
      const updated = await request<Conversation>(api + '/' + item.id, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }),
      })
      setThread(old => old?.id === item.id ? { ...old, ...updated } : old)
      await refreshList()
    } catch (reason) { setError(errorText(reason)) }
  }

  async function remove(item: Conversation) {
    if (!window.confirm('Delete “' + item.title + '” and its messages?')) return
    setError('')
    try {
      await request<void>(api + '/' + item.id, { method: 'DELETE' })
      const latest = await refreshList()
      if (selected.current === item.id) {
        if (latest.length) await open(latest[0].id)
        else {
          selected.current = null
          localStorage.removeItem(selectionKey)
          setThread(null)
          setQuestion('')
        }
      }
    } catch (reason) { setError(errorText(reason)) }
  }

  async function send(text: string, { retry, approval, preserveDraft = false }: { retry?: Turn; approval?: boolean; preserveDraft?: boolean } = {}) {
    if (!text || active.current || loading || viewedPending) return
    setError('')
    const controller = new AbortController()
    active.current = controller
    setSending(true)
    publishSubmission(true)
    let conversation = thread?.id
    let optimistic: Turn | undefined
    let failure: string | null = null
    let liveWorkflow: WorkflowStatus | undefined
    try {
      if (!conversation) {
        const item = await request<Conversation>(api, { method: 'POST' })
        conversation = item.id
        selected.current = item.id
        localStorage.setItem(selectionKey, item.id)
        setThread({ ...item, turns: [] })
        setConversations(old => [item, ...old])
      }
      const conversationID = conversation
      const id = retry?.id ?? crypto.randomUUID()
      optimistic = {
        id, question: text, created_at: retry?.created_at ?? new Date().toISOString(),
        status: 'pending', activity: [], result: null, error: null,
      }
      const update = (fn: (turn: Turn) => Turn) => setThread(old => old?.id === conversationID
        ? { ...old, turns: old.turns.map(turn => turn.id === id ? fn(turn) : turn) } : old)
      const initial = optimistic
      setThread(old => old?.id === conversationID ? {
        ...old,
        turns: retry ? old.turns.map(turn => turn.id === id ? initial : turn) : [...old.turns, initial],
      } : old)
      if (!retry && !preserveDraft) setQuestion('')
      setPending({ conversation: conversationID, turn: id })
      await receive(conversationID, { id, question: text, approval }, controller.signal, event => {
        if (event.type === 'workflow' && event.workflow.version === 1 && event.workflow.origin === 'request') {
          const workflow = event.workflow
          liveWorkflow = workflow
          publishWorkflow(workflow)
          update(turn => ({ ...turn, workflow }))
        }
        if (event.type === 'activity') update(turn => ({
          ...turn, activity: [...turn.activity.filter(item => item.id !== event.activity.id), event.activity].sort((a, b) => a.id - b.id),
        }))
        if (event.type === 'result') {
          if (event.result.workflow) publishWorkflow(event.result.workflow)
          update(turn => ({
            ...turn, result: event.result, workflow: event.result.workflow ?? turn.workflow,
            status: event.result.status === 'unavailable' ? 'failed' : 'complete',
          }))
        }
        if (event.type === 'error') {
          failure = event.message
          update(turn => ({ ...turn, error: event.message, status: 'failed' }))
        }
      })
    } catch (reason) {
      failure = controller.signal.aborted ? 'Generation cancelled.' : errorText(reason)
      if (selected.current === conversation || !conversation) setError(failure)
    } finally {
      if (conversation) {
        const id = conversation
        try {
          const data = await request<Thread>(api + '/' + id)
          if (selected.current === id) {
            if (optimistic && failure && !data.turns.some(turn => turn.id === optimistic?.id)) {
              data.turns.push({ ...optimistic, status: 'failed', error: failure })
            }
            const saved = data.turns.find(turn => turn.id === optimistic?.id)
            if (saved && !saved.result?.workflow && liveWorkflow && liveWorkflow.stage === 'finished') {
              saved.workflow = liveWorkflow
            }
            setThread(data)
          }
          await refreshList()
        } catch (reason) {
          if (selected.current === id) {
            setError(errorText(reason))
            setThread(old => old?.id === id ? { ...old, turns: old.turns.map(turn =>
              turn.id === optimistic?.id && turn.status === 'pending'
                ? { ...turn, status: 'interrupted', error: failure ?? 'Could not reload the saved response.' } : turn,
            ) } : old)
          }
        }
      }
      publishSubmission(false)
      active.current = null
      setPending(null)
      setSending(false)
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    void send(question.trim())
  }

  const turns = thread?.turns ?? []
  const workingHere = pending?.conversation === thread?.id && pending !== null
  const latestTurn = turns.at(-1)
  const latestWorkflow = latestTurn?.result?.workflow ?? latestTurn?.workflow
  const requestActivity = requestProgress(latestWorkflow)
  return <div className="agent-layout">
    <aside className="agent-sidebar" aria-label="Conversation history">
      <button type="button" className="agent-new-chat" disabled={loading}
        onClick={() => void newChat()}>New chat</button>
      <details className="agent-history-panel">
        <summary>Conversation history</summary>
        <ul className="agent-history">
          {conversations.map(item => <li key={item.id} className={thread?.id === item.id ? 'current-chat' : ''}>
            <button type="button" className="chat-title" title={item.title}
              aria-current={thread?.id === item.id ? 'page' : undefined}
              onClick={() => { if (selected.current !== item.id || !thread) void open(item.id) }}>{item.title}</button>
            {thread?.id === item.id && <div className="chat-actions">
              <button type="button" className="secondary" onClick={() => void rename(item)}>Rename</button>
              <button type="button" className="secondary delete" disabled={workingHere || viewedPending}
                onClick={() => void remove(item)}>Delete</button>
            </div>}
          </li>)}
        </ul>
      </details>
    </aside>
    <details className="agent-activity-panel">
      <summary>Agent activity{workingHere ? ` · ${requestActivity ?? 'Running'}` : ''}</summary>
      <section aria-label="Current request">
        <h3>Current request</h3>
        {latestWorkflow && <RequestStatus workflow={latestWorkflow} />}
        {latestTurn?.error && <p className="muted">{latestTurn.error}</p>}
        <ToolActivity activity={latestTurn?.activity ?? []} />
      </section>
    </details>
    <section className="agent-main" aria-label="Local Agent chat">
      <header className="agent-heading">
        <h1>{thread?.title ?? 'Local Investment Agent'}</h1>
        <p className="muted">Local Gemma · Conversation history saved on this computer</p>
      </header>
      {error && <p className="feedback error" role="alert">{error}</p>}
      <div className="agent-thread" aria-label="Conversation" aria-busy={loading}>
        {loading && <p role="status">Loading conversation…</p>}
        {turns.map((turn, index) => <article key={turn.id} className="agent-turn">
          <div className="agent-question"><strong>You</strong><span className="muted"> {quoteTime(turn.created_at)}</span>
            <p>{turn.question}</p>
          </div>
          <div className="agent-response">
            <strong>Local Agent</strong>
            <ToolHistory activity={turn.activity} running={turn.status === 'pending'} />
            {turn.status === 'pending' && <p className="feedback" role="status">
              {requestProgress(turn.workflow) ?? 'Working on the local analysis…'}
            </p>}
            {turn.error && <p className="feedback error" role="alert">{turn.error}</p>}
            {turn.result && <AnswerView turn={turn.id} answer={turn.result} question={turn.question} />}
            {!!turn.prior_attempts?.length && <details className="agent-answer-section">
              <summary>Previous attempts</summary>
              {turn.prior_attempts.map((attempt, index) => <section key={index} className="agent-answer-section">
                <p>Attempt {index + 1} · {attempt.status}</p>
                {attempt.error && <p className="muted">{attempt.error}</p>}
                <ToolHistory activity={attempt.activity} />
                {attempt.result && <AnswerView turn={turn.id + '-attempt-' + index} answer={attempt.result} question={turn.question} />}
              </section>)}
            </details>}
            {index === turns.length - 1 && (turn.status === 'interrupted' || (turn.status === 'failed' && (!turn.workflow_enabled || !turn.result))) &&
              (turn.pending_approval ? <>
                <button type="button" className="secondary" disabled={sending}
                  onClick={() => void send(turn.question, { retry: turn, approval: true })}>Approve and resume</button>
                <button type="button" className="secondary" disabled={sending}
                  onClick={() => void send(turn.question, { retry: turn, approval: false })}>Decline and resume</button>
              </> :
                <button type="button" className="secondary" disabled={sending}
                  onClick={() => void send(turn.question, turn.retired ? { preserveDraft: true } : { retry: turn })}>
                  {turn.retired ? 'Ask again' : turn.workflow_enabled && turn.status === 'interrupted' ? 'Resume' : 'Retry'}
                </button>)}
          </div>
        </article>)}
        <div ref={threadEnd} />
      </div>
      <div className="panel agent-composer">
        <QuickPrompts sendDisabled={loading || sending || viewedPending}
          onSend={text => void send(text, { preserveDraft: true })} />
        <form onSubmit={submit}>
          <label>Your question<textarea required maxLength={1600} rows={2} value={question}
            onChange={event => setQuestion(event.target.value)} placeholder="Ask about holdings, news, or economic releases" /></label>
          <div className="actions">
            <button type="submit" disabled={loading || sending || viewedPending || !question.trim()}>Ask Gemma</button>
            {workingHere && <button className="secondary" type="button" onClick={() => active.current?.abort()}>Cancel</button>}
            {!turns.length && <button className="secondary" type="button" onClick={() => setQuestion(example)}>Use VOO / QQQM example</button>}
          </div>
        </form>
      </div>
    </section>
  </div>
}
