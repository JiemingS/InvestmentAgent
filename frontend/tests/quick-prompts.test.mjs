import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { after, before, test } from 'node:test'
import { chromium } from 'playwright-core'
import { createServer } from 'vite'

const now = '2026-11-22T16:30:00Z'
const entry = (title, prompt) => ({ id: randomUUID(), title, prompt })
const chat = title => ({ id: randomUUID(), title, updated_at: now, turns: [] })
const tool = { id: 1, tool: 'get_transactions', status: 'ok', at: now, detail: 'One saved transaction.' }
const answer = {
  model: 'gemma4:31b', status: 'complete', completed_at: now, sections: [],
  direct_answer: 'This is the saved answer.', sources: [], warnings: [],
}
let browser, server, origin

before(async () => {
  server = await createServer({ server: { host: '127.0.0.1', port: 0 } })
  await server.listen()
  origin = 'http://127.0.0.1:' + server.httpServer.address().port
  browser = await chromium.launch(process.env.CHROME_PATH
    ? { executablePath: process.env.CHROME_PATH }
    : { channel: 'chrome' })
})

after(async () => {
  await browser?.close()
  await server?.close()
})

async function fixture({ prompts = [], chats = [], waitForSend, workflowFrames = [], result = answer,
  systemStatus = { version: 1, executor: 'langgraph', background: [] } } = {}, testContext) {
  const context = await browser.newContext({ viewport: { width: 850, height: 820 } })
  testContext.after(() => context.close())
  const page = await context.newPage()
  const sent = []
  let created = 0
  await page.addInitScript(() => sessionStorage.setItem('investment-agent.active-view', 'agent'))
  await page.route('**/api/agent/**', async route => {
    const pathname = new URL(route.request().url()).pathname
    const method = route.request().method()
    const body = route.request().postDataJSON()
    const respond = (json, status = 200) => route.fulfill({ json, status })
    if (pathname === '/api/agent/status') return respond(systemStatus)
    if (pathname === '/api/agent/quick-prompts') {
      if (method === 'GET') return respond(prompts)
      const item = entry(body.title, body.prompt)
      prompts.push(item)
      return respond(item, 201)
    }
    if (pathname.startsWith('/api/agent/quick-prompts/')) {
      const id = pathname.split('/').at(-1)
      if (id === 'order') {
        prompts = body.ids.map(wanted => prompts.find(item => item.id === wanted))
        return respond(prompts)
      }
      const index = prompts.findIndex(item => item.id === id)
      if (method === 'DELETE') {
        prompts.splice(index, 1)
        return route.fulfill({ status: 204 })
      }
      prompts[index] = { ...prompts[index], ...body }
      return respond(prompts[index])
    }
    if (pathname === '/api/agent/conversations') {
      if (method === 'GET') return respond(chats)
      const item = chat('New chat')
      created++
      chats.unshift(item)
      return respond(item, 201)
    }
    const [, , , , id, operation] = pathname.split('/')
    const current = chats.find(item => item.id === id)
    if (!current) return respond({ detail: 'Not found' }, 404)
    if (!operation) return respond(current)
    assert.equal(operation, 'messages')
    sent.push({ conversation: id, ...body })
    await waitForSend
    current.turns.push({
      id: body.id, question: body.question, created_at: now, status: 'complete',
      error: null, activity: [tool], result,
    })
    return route.fulfill({
      contentType: 'application/x-ndjson',
      body: [
        ...workflowFrames.map(workflow => JSON.stringify({ type: 'workflow', workflow })),
        JSON.stringify({ type: 'activity', activity: tool }),
        JSON.stringify({ type: 'result', result }),
      ].join('\n') + '\n',
    })
  })
  await page.goto(origin)
  const quick = page.getByRole('region', { name: 'Quick Prompts' })
  await quick.getByRole('button', { name: 'Manage' }).waitFor()
  return { page, quick, sent, created: () => created }
}

test('shows live request status separately from background cache and retains source links', async t => {
  const cache = { resource: 'calendar_bls', state: 'stale', data_at: now, retry_at: now,
    error_code: 'calendar_refresh_failed' }
  const active = {
    run_id: randomUUID(), version: 1, origin: 'request', executor: 'langgraph',
    stage: 'supplemental_research', status: 'running', research_round: 1, elapsed_ms: 155,
    agents: [{ id: 'general-1', agent: 'general', status: 'retrying', attempt: 1, max_attempts: 2,
      tool: 'web_search', retry_in_ms: 500, error_code: 'temporary_failure', cache: [] }],
  }
  const final = { ...active, stage: 'finished', status: 'completed', elapsed_ms: 900,
    agents: [{ ...active.agents[0], status: 'completed', attempt: 2, retry_in_ms: null,
      cache: [{ resource: 'search', state: 'refreshed', checked_at: now, expires_at: now }] }],
  }
  const { page } = await fixture({
    workflowFrames: [active, final],
    systemStatus: { version: 1, executor: 'langgraph', recent: [
      { ...final, run_id: 'previous', status: 'failed',
        agents: [{ id: 'synthesis', agent: 'synthesis', status: 'failed', cache: [] }] },
    ], background: [
      { id: 'economic', origin: 'background', status: 'waiting', last_outcome: 'partial',
        error_code: 'partial_refresh', next_run_at: now, cache: [cache] },
    ] },
    result: { ...answer, workflow: final, direct_answer: null,
      sections: [{ title: 'Local evidence', items: [{ text: 'The source supports the answer.', citations: ['E1'] }] }],
      sources: [{ id: 'E1', kind: 'news', title: 'Example source', url: 'https://example.com/public',
        retrieved_at: now, stale: false }] },
  }, t)
  await page.evaluate(() => {
    const original = window.fetch.bind(window)
    window.fetch = async (url, options) => {
      const response = await original(url, options)
      if (typeof url !== 'string' || !url.includes('/messages?stream=true&events=v1')) return response
      const lines = (await response.text()).trimEnd().split('\n')
      const encoder = new TextEncoder()
      return new Response(new ReadableStream({
        start(controller) {
          window.startTestAgentStream = () => controller.enqueue(encoder.encode(lines[0] + '\n'))
          window.releaseTestAgentStream = () => {
            controller.enqueue(encoder.encode(lines.slice(1).join('\n') + '\n'))
            controller.close()
          }
        },
      }), { status: response.status, headers: response.headers })
    }
  })
  await page.getByText('Agent activity', { exact: true }).click()
  const dashboard = page.getByRole('complementary', { name: 'Agent system status' })
  await dashboard.getByRole('button', { name: /Agent status/ }).click()
  await dashboard.getByText('Background tasks', { exact: true }).click()
  const background = page.getByRole('region', { name: 'Background tasks' })
  await background.getByText('Active executor · LangGraph', { exact: true }).waitFor()
  await background.getByText('Economic · Waiting', { exact: true }).waitFor()
  await background.getByText('Data freshness', { exact: true }).click()
  await background.getByText('Calendar bls · Stale data', { exact: true }).waitFor()
  await dashboard.getByText('Last chat · Failed').first().waitFor()

  await page.getByLabel('Your question').fill('Search for camera news')
  await page.getByRole('button', { name: 'Ask Gemma' }).click()
  await dashboard.getByText('Chat · Planning').waitFor()
  assert.equal(await dashboard.getByText('Last chat · Failed').count(), 0)
  await page.waitForFunction(() => typeof window.startTestAgentStream === 'function')
  await page.evaluate(() => window.startTestAgentStream())
  await dashboard.getByText('Chat · Retrying').waitFor()
  const request = page.getByRole('region', { name: 'Current request' })
  await request.getByText('General · Retrying', { exact: true }).waitFor()
  await request.getByText('Attempt 1 of 2', { exact: true }).waitFor()
  await request.getByText('Retry delay 500 ms', { exact: true }).waitFor()
  assert.equal(await request.getByText('Economic · Waiting', { exact: true }).count(), 0)
  await page.evaluate(() => window.releaseTestAgentStream())
  await request.getByText('General · Completed', { exact: true }).waitFor()
  await dashboard.locator('[data-agent="general"]').getByText('Last chat · Completed').waitFor()
  assert.equal(await dashboard.getByText('Last chat · Failed').count(), 0)
  await request.getByText('Data freshness', { exact: true }).click()
  await request.getByText('Search · Refreshed', { exact: true }).waitFor()
  const citation = page.locator('.citation', { hasText: 'E1' })
  await citation.waitFor()
  assert.match(await citation.getAttribute('href'), /^#agent-source-.*-E1$/)
  assert.equal(await page.getByRole('link', { name: 'Example source' }).getAttribute('href'), 'https://example.com/public')
})

test('renders synthesized analysis in model order with a cited comparison table', async t => {
  const { page } = await fixture({
    result: {
      ...answer, mode: 'hybrid', direct_answer: null, sections: [],
      paragraphs: [
        { text: 'I would keep the purchase funds in cash.', citations: ['E1'] },
        { heading: 'Tradeoffs', text: '| Option | Main risk |\n| --- | --- |\n| Cash | Missed upside |',
          citations: ['E1'] },
      ],
      sources: [{ id: 'E1', kind: 'portfolio', title: 'Portfolio evidence', text: 'Cash is needed for a purchase.',
        retrieved_at: now, stale: false }],
    },
  }, t)
  await page.getByLabel('Your question').fill('How should I set aside the purchase funds?')
  await page.getByRole('button', { name: 'Ask Gemma' }).click()
  await page.getByText('I would keep the purchase funds in cash.').waitFor()
  await page.getByRole('columnheader', { name: 'Main risk' }).waitFor()
  await page.getByRole('cell', { name: 'Missed upside' }).waitFor()
  const opening = await page.getByText('I would keep the purchase funds in cash.').evaluate(
    paragraph => Boolean(paragraph.compareDocumentPosition(document.querySelector('.agent-analysis-table')) &
      Node.DOCUMENT_POSITION_FOLLOWING))
  assert.equal(opening, true)
  const citation = page.locator('.agent-analysis-table').getByRole('link', { name: 'Source E1' })
  await citation.click()
  const source = page.locator(':target')
  await source.getByText('View evidence').click()
  await source.getByText('Cash is needed for a purchase.').waitFor()
})

test('keeps concurrent chat and background work visible in the global dashboard', async t => {
  const running = agent => ({ id: agent, agent, status: 'running', cache: [] })
  const { page } = await fixture({ systemStatus: {
    version: 1, executor: 'langgraph',
    requests: [{ run_id: 'one', stage: 'supplemental_research', status: 'running',
      agents: [running('portfolio'), running('general')] }],
    recent: [{ run_id: 'two', stage: 'finished', status: 'failed',
      agents: [{ ...running('portfolio'), status: 'failed' }] }],
    background: [{ id: 'economic', status: 'running', cache: [] }],
    runtime: { connected: true, model: 'gemma4:31b', embedding_model: 'bge-m3', waiting: 2, running: 1, capacity: 1 },
  } }, t)
  await page.getByRole('button', { name: 'Settings' }).click()
  const dashboard = page.getByRole('complementary', { name: 'Agent system status' })
  const toggle = dashboard.getByRole('button', { name: /Agent status/ })
  await toggle.click()
  await dashboard.locator('[data-agent="portfolio"][data-active="true"]').getByText('Chat · Running').waitFor()
  await dashboard.locator('[data-agent="general"][data-active="true"]').waitFor()
  await dashboard.locator('[data-agent="economic"][data-active="true"]').getByText('Background · Running').waitFor()
  await dashboard.getByText('Chat · Supplemental research').waitFor()
  assert.equal(await dashboard.getByText('Last chat · Failed').count(), 0)
  await dashboard.getByText('Inference · 1/1 running · 2 queued').waitFor()
  await toggle.click()
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
})

async function visibleTurns(page, count) {
  await page.waitForFunction(expected => document.querySelectorAll('.agent-turn').length === expected, count)
}

test('manage prompts and restore their display order on reload', async t => {
  const { page, quick } = await fixture({}, t)
  await quick.getByRole('button', { name: 'Manage' }).click()
  for (const [title, prompt] of [['Alpha', 'Body A'], ['Beta', 'Body B']]) {
    await quick.getByRole('button', { name: 'Add prompt' }).click()
    await quick.getByLabel('Prompt title').fill(title)
    await quick.getByLabel('Prompt text').fill(prompt)
    await quick.getByRole('button', { name: 'Save prompt' }).click()
    await quick.getByRole('button', { name: title, exact: true }).waitFor()
  }
  await quick.getByRole('button', { name: 'Edit Alpha' }).click()
  await quick.getByLabel('Prompt title').fill('Edited')
  await quick.getByLabel('Prompt text').fill('Edited full body')
  await quick.getByRole('button', { name: 'Save prompt' }).click()
  await quick.getByRole('button', { name: 'Move Beta up' }).click()
  await page.waitForFunction(() => document.querySelector('.quick-prompt-chip')?.textContent === 'Beta')
  await page.reload()
  await quick.getByRole('button', { name: 'Edited', exact: true }).waitFor()
  assert.deepEqual(await quick.locator('.quick-prompt-chip').allTextContents(), ['Beta', 'Edited'])
  await quick.getByRole('button', { name: 'Manage' }).click()
  await quick.getByRole('button', { name: 'Edit Edited' }).click()
  assert.equal(await quick.getByLabel('Prompt text').inputValue(), 'Edited full body')
  page.once('dialog', dialog => dialog.accept())
  await quick.getByRole('button', { name: 'Delete Beta' }).click()
  await quick.getByRole('button', { name: 'Beta', exact: true }).waitFor({ state: 'detached' })
})

test('sends the full prompt in the selected chat without replacing drafts or history', async t => {
  const first = chat('First conversation')
  const second = chat('Second conversation')
  second.turns.push({
    id: randomUUID(), question: 'An earlier question.', created_at: now,
    status: 'complete', activity: [tool], result: answer, error: null,
  })
  const saved = entry('Public update', 'A full public prompt.\nKeep this second line.')
  const { page, quick, sent, created } = await fixture({ prompts: [saved], chats: [first, second] }, t)
  await page.getByText('Conversation history', { exact: true }).click()
  await page.getByRole('button', { name: second.title }).click()
  await page.getByText('An earlier question.', { exact: true }).waitFor()
  await page.getByLabel('Your question').fill('An unsent draft')
  await quick.getByRole('button', { name: saved.title }).click()
  await visibleTurns(page, 2)
  await page.waitForFunction(() => document.querySelectorAll('.agent-direct').length === 2)
  assert.equal(sent.length, 1)
  assert.equal(sent[0].conversation, second.id)
  assert.equal(sent[0].question, saved.prompt)
  assert.equal(created(), 0)
  assert.equal(await page.getByLabel('Your question').inputValue(), 'An unsent draft')
  await page.reload()
  await page.waitForFunction(() => document.querySelectorAll('.agent-direct').length === 2)
  assert.equal(await page.locator('.agent-turn').count(), 2)
  assert.equal(await page.getByText('Tool activity', { exact: true }).count(), 2)
  assert.equal(await page.locator('.agent-question p').last().textContent(), saved.prompt)
})

test('one click creates one conversation and rapid duplicate clicks send once', async t => {
  const saved = entry('Clock', 'What is the time in UTC?')
  let finish
  const waitForSend = new Promise(resolve => { finish = resolve })
  const { page, quick, sent, created } = await fixture({ prompts: [saved], waitForSend }, t)
  try {
    const button = quick.getByRole('button', { name: 'Clock', exact: true })
    await page.waitForFunction(() => !document.querySelector('.quick-prompt-chip')?.disabled)
    await button.evaluate(element => { element.click(); element.click() })
    await page.getByText('Working on the local analysis…', { exact: true }).waitFor()
    assert.equal(await button.isDisabled(), true)
    assert.equal(created(), 1)
    finish()
    await page.getByText(answer.direct_answer, { exact: true }).waitFor()
    assert.equal(sent.length, 1)
    assert.equal(sent[0].question, saved.prompt)
    assert.equal(await page.locator('.agent-turn').count(), 1)
  } finally {
    finish()
  }
})
