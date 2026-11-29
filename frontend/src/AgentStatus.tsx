import { useEffect, useRef, useState } from 'react'
import { request } from './api'
import { quoteTime } from './format'

type RunState = 'idle' | 'queued' | 'running' | 'waiting' | 'retrying' | 'completed' | 'failed' | 'skipped' | 'interrupted' | 'partial'

type CacheInfo = {
  resource: string
  state: 'hit' | 'refreshed' | 'stale' | 'unavailable' | 'mixed'
  data_at?: string | null
  checked_at?: string | null
  expires_at?: string | null
  retry_at?: string | null
  error_code?: string | null
}

type AgentRun = {
  id: string
  agent: string
  status: RunState
  tool?: string | null
  attempt?: number | null
  max_attempts?: number | null
  duration_ms?: number | null
  retry_in_ms?: number | null
  error_code?: string | null
  cache: CacheInfo[]
}

type RunStage = 'planning' | 'research' | 'synthesis' | 'supplemental_research' | 'formatting' | 'finished'

export type WorkflowStatus = {
  version: 1
  origin: 'request'
  run_id: string
  executor: 'legacy' | 'langgraph'
  stage: RunStage
  status: RunState
  elapsed_ms: number
  research_round: number
  agents: AgentRun[]
  error_code?: string | null
}

type BackgroundJob = {
  id: string
  origin: 'background'
  status: RunState
  last_outcome?: 'completed' | 'partial' | 'failed' | 'interrupted' | null
  started_at?: string | null
  finished_at?: string | null
  next_run_at?: string | null
  elapsed_ms?: number | null
  error_code?: string | null
  cache: CacheInfo[]
}

type SystemStatus = {
  version: 1
  executor: 'langgraph'
  background: BackgroundJob[]
  requests?: WorkflowStatus[]
  recent?: WorkflowStatus[]
  pending_approvals?: number
  runtime?: { connected: boolean; model: string; embedding_model: string; waiting: number; running: number; capacity: number }
}

const agents: Record<string, string> = {
  supervisor: 'Supervisor', portfolio: 'Portfolio', economic: 'Economic', news: 'News',
  polymarket: 'Polymarket', general: 'General', synthesis: 'Synthesis', final_output: 'Final output',
}

const stages: Record<RunStage, string> = {
  planning: 'Planning', research: 'Research', synthesis: 'Synthesis', supplemental_research: 'Supplemental research',
  formatting: 'Formatting', finished: 'Finished',
}

const cacheLabels: Record<CacheInfo['state'], string> = {
  hit: 'Cached', refreshed: 'Refreshed', stale: 'Stale data', unavailable: 'Unavailable', mixed: 'Mixed cache results',
}

function humanize(value: string) {
  const text = value.replaceAll('_', ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

function formatDuration(ms: number) {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`
}

function CacheDetails({ cache, live = false }: { cache: CacheInfo[]; live?: boolean }) {
  return cache.length > 0 && <details className="agent-cache-details">
    <summary>Data freshness</summary>
    <ul className="agent-status-list">
      {cache.map(item => {
        const expired = live && item.expires_at && Date.parse(item.expires_at) <= Date.now()
        return <li key={item.resource}>
          <span>{humanize(item.resource)} · {expired ? 'Cache expired' : cacheLabels[item.state]}</span>
          {item.data_at && <small>Data as of {quoteTime(item.data_at)}</small>}
          {item.checked_at && item.checked_at !== item.data_at && <small>Checked {quoteTime(item.checked_at)}</small>}
          {item.expires_at && <small>{expired ? 'Expired' : 'Expires'} {quoteTime(item.expires_at)}</small>}
          {item.retry_at && <small>Retry eligible {quoteTime(item.retry_at)}</small>}
          {item.error_code && <small>{humanize(item.error_code)}</small>}
        </li>
      })}
    </ul>
  </details>
}

export function requestProgress(workflow?: WorkflowStatus | null) {
  if (!workflow || workflow.stage === 'finished') return null
  const active = [...new Set(workflow.agents.filter(agent =>
    agent.status === 'running' || agent.status === 'retrying' || agent.status === 'waiting',
  ).map(agent => agents[agent.agent] ?? humanize(agent.agent)))]
  return [stages[workflow.stage], ...active].join(' · ')
}

export function RequestStatus({ workflow }: { workflow: WorkflowStatus }) {
  return <>
    <p className="agent-status-caption">
      {workflow.executor === 'langgraph' ? 'LangGraph' : 'Legacy'} · {stages[workflow.stage]} · {stateLabel(workflow.status, workflow.error_code)}
    </p>
    <small>{workflow.research_round > 0 && `Research round ${workflow.research_round} · `}
      {formatDuration(workflow.elapsed_ms)}</small>
    {workflow.error_code && <small>{humanize(workflow.error_code)}</small>}
    <ul className="agent-status-list">
      {workflow.agents.map(agent => <li key={agent.id}>
        <span>{agents[agent.agent] ?? humanize(agent.agent)} · {humanize(agent.status)}</span>
        {agent.tool && <small>{humanize(agent.tool)}</small>}
        {!!agent.attempt && !!agent.max_attempts && agent.max_attempts > 1 &&
          <small>Attempt {agent.attempt} of {agent.max_attempts}</small>}
        {agent.retry_in_ms != null && <small>Retry delay {formatDuration(agent.retry_in_ms)}</small>}
        {agent.duration_ms != null && <small>{formatDuration(agent.duration_ms)}</small>}
        {agent.error_code && <small>{humanize(agent.error_code)}</small>}
        <CacheDetails cache={agent.cache} />
      </li>)}
    </ul>
  </>
}

const statusEvent = 'investment-agent:workflow'
const activeStates = ['running', 'retrying', 'waiting', 'queued', 'planning']
type DashboardEvent = WorkflowStatus | { pending: boolean }

export function publishSubmission(pending: boolean) {
  window.dispatchEvent(new CustomEvent<DashboardEvent>(statusEvent, { detail: { pending } }))
}

export function publishWorkflow(workflow: WorkflowStatus) {
  window.dispatchEvent(new CustomEvent(statusEvent, { detail: workflow }))
}

function stateLabel(state: string, code?: string | null) {
  if (state === 'interrupted' && code === 'request_cancelled') return 'Cancelled'
  if (state === 'interrupted' && code === 'approval_required') return 'Waiting'
  return humanize(state)
}

export function AgentDashboard() {
  const [open, setOpen] = useState(false)
  const [status, setStatus] = useState<SystemStatus | null>(null)
  const frameSequence = useRef(0)
  const [submission, setSubmission] = useState<{ pending: boolean; live: WorkflowStatus | null }>({
    pending: false, live: null,
  })
  const [unavailable, setUnavailable] = useState(false)

  useEffect(() => {
    function receive(event: Event) {
      frameSequence.current++
      const detail = (event as CustomEvent<DashboardEvent>).detail
      setSubmission(current => 'pending' in detail
        ? { pending: detail.pending, live: !detail.pending && current.live?.stage === 'finished' ? current.live : null }
        : { ...current, live: detail })
    }
    window.addEventListener(statusEvent, receive)
    return () => window.removeEventListener(statusEvent, receive)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      const beforeFetch = frameSequence.current
      try {
        const result = await request<SystemStatus>('/agent/status', { signal: controller.signal })
        if (result.version !== 1) throw new Error('Unknown status version')
        if (!controller.signal.aborted) {
          setStatus(result)
          // A poll can lag behind a streamed frame, including the terminal frame.
          if (beforeFetch === frameSequence.current) {
            setSubmission(current => {
              const live = current.live
              const acknowledged = live?.stage === 'finished' && result.recent?.some(run =>
                run.run_id === live.run_id && run.status === live.status && run.elapsed_ms === live.elapsed_ms)
              return !current.pending && acknowledged ? { ...current, live: null } : current
            })
          }
          setUnavailable(false)
        }
      } catch {
        if (!controller.signal.aborted) {
          setUnavailable(true)
        }
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(refresh, open ? 750 : 1500)
      }
    }
    void refresh()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [open])

  const { live, pending } = submission
  const starting = pending && !live
  const requests = (status?.requests ?? []).filter(run => live?.run_id !== run.run_id)
  if (live && live.stage !== 'finished') requests.push(live)
  const latest = live?.stage === 'finished' ? live
    : pending || requests.length ? undefined : status?.recent?.at(-1)
  const connected = !unavailable || pending || !!live
  const jobs = status?.background ?? []
  const activeCount = Number(starting) + requests.length + jobs.filter(job => job.status === 'running').length
  const approvalCount = status?.pending_approvals ?? 0
  const runtime = status?.runtime
  return <aside className="agent-dashboard" aria-label="Agent system status">
    <button type="button" className="agent-dashboard-toggle" aria-expanded={open}
      aria-controls="agent-dashboard-status" onClick={() => setOpen(value => !value)}>
      <span>Agent status</span>
      <small>{!connected ? 'Disconnected' : activeCount ? `${activeCount} active` :
        approvalCount ? `${approvalCount} awaiting approval` : status ? 'Idle' : 'Connecting'}</small>
      <span aria-hidden="true">{open ? '−' : '+'}</span>
    </button>
    <div id="agent-dashboard-status" hidden={!open} className="agent-dashboard-content">
      {unavailable && <p role="status">Status connection lost. Reconnecting…</p>}
      <ul className="agent-dashboard-rows">
        {Object.entries(agents).map(([id, name]) => {
          const chat = requests.flatMap(run => id === 'supervisor'
            ? [run.stage === 'planning' ? 'planning' : run.stage === 'supplemental_research' ? 'supplemental research' : run.status]
            : run.agents.filter(agent => agent.agent === id).map(agent => agent.status))
          if (starting && id === 'supervisor') chat.push('planning')
          const background = jobs.find(item => item.id === id)
          const job = background && !['idle', 'waiting', 'skipped'].includes(background.status) ? background : null
          const task = latest?.agents.find(agent => agent.agent === id)
          const last = latest && (id === 'supervisor' ? stateLabel(latest.status, latest.error_code)
            : task && stateLabel(task.status, task.error_code))
          const waiting = id === 'supervisor' && approvalCount > 0
          const current = [
            ...[...new Set(chat)].map(state => `Chat · ${humanize(state)}`),
            ...(job ? [`Background · ${humanize(job.status)}`] : []),
            ...(waiting ? [`Chat · Waiting (${approvalCount})`] : []),
          ]
          const highlighted = chat.some(state => state !== 'queued' && activeStates.includes(state)) || waiting
            || job?.status === 'running' || job?.status === 'retrying'
          return <li key={id} data-agent={id} data-active={connected && highlighted}>
            <span>{name}</span>
            <span>{!connected ? 'Unknown' : current.join(' / ') || 'Idle'}</span>
            {connected && last && <small data-failed={last === 'Failed'}>Last chat · {last}</small>}
            {!unavailable && background?.last_outcome && !job &&
              <small>Background · {humanize(background.last_outcome)}</small>}
          </li>
        })}
      </ul>
      <details>
        <summary>Background tasks</summary>
        <section aria-label="Background tasks">
          {status && <small>Active executor · LangGraph</small>}
          <ul className="agent-status-list">
            {jobs.map(job => <li key={job.id}>
              <span>{agents[job.id] ?? humanize(job.id)} · {humanize(job.status)}</span>
              {job.last_outcome && <small data-failed={job.last_outcome === 'failed'}>Last result · {humanize(job.last_outcome)}</small>}
              {job.next_run_at && <small>Next check {quoteTime(job.next_run_at)}</small>}
              {job.error_code && <small>{humanize(job.error_code)}</small>}
              <CacheDetails cache={job.cache} live />
            </li>)}
          </ul>
        </section>
      </details>
      <footer>
        <small>Ollama · {unavailable || !runtime ? 'Unknown' : runtime.connected ? 'Connected' : 'Offline'}</small>
        {runtime && !unavailable && <>
          <small>LLM · {runtime.model}</small>
          <small>Embedding · {runtime.embedding_model}</small>
          <small>Inference · {runtime.running}/{runtime.capacity} running · {runtime.waiting} queued</small>
        </>}
      </footer>
    </div>
  </aside>
}
