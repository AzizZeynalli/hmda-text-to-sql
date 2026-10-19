// Offline UI tests: fetch is replaced with canned /api/ask responses, so no request leaves the
// test process and no model call is made.
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import App from './App'
import type { AskResponse } from './types'

const SQL = 'SELECT loan_type, AVG(loan_amount) AS mean_loan_amount FROM loans WHERE action_taken = 1 GROUP BY 1'

function response(overrides: Partial<AskResponse> = {}): AskResponse {
  return {
    id: 'abc',
    status: 'answered',
    answer_text: null,
    answer_note: null,
    sql: null,
    explanation: null,
    assumptions: [],
    declared_population: null,
    population: null,
    columns: [],
    rows: [],
    truncated: false,
    row_limit: null,
    clarification: null,
    refusal: null,
    error: null,
    ...overrides,
  }
}

function mockFetch(...replies: (Response | Error)[]) {
  const fetchMock = vi.fn()
  for (const reply of replies) {
    if (reply instanceof Error) fetchMock.mockRejectedValueOnce(reply)
    else fetchMock.mockResolvedValueOnce(reply)
  }
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })

async function ask(question = 'What is the average loan amount by loan type?') {
  const user = userEvent.setup()
  render(<App />)
  await user.type(screen.getByLabelText(/ask a question/i), question)
  await user.click(screen.getByRole('button', { name: /ask question/i }))
  return user
}

describe('App', () => {
  it('posts the trimmed question to /api/ask and renders the summary, table and SQL', async () => {
    const fetchMock = mockFetch(
      json(
        response({
          answer_text: 'Conventional loans had the highest average.\nAmounts are rounded.',
          sql: SQL,
          explanation: 'Averages originated loans by loan type.',
          assumptions: ['Only originated loans are counted.'],
          population: { scope: 'codes', codes: [1] },
          columns: ['loan_type', 'mean_loan_amount', 'rate'],
          rows: [
            [1, 612345.6789, 0.012345],
            [2, 401000, null],
          ],
        }),
      ),
    )

    await ask('  What is the average loan amount by loan type?  ')

    expect(fetchMock).toHaveBeenCalledWith('/api/ask', expect.objectContaining({ method: 'POST' }))
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      question: 'What is the average loan amount by loan type?',
    })

    expect(await screen.findByText(/Conventional loans had the highest average/)).toBeInTheDocument()

    const table = screen.getByRole('table')
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'loan_type',
      'mean_loan_amount',
      'rate',
    ])
    const cells = within(table).getAllByRole('cell').map((td) => td.textContent)
    expect(cells).toEqual(['1', '612345.68', '0.0123', '2', '401000', '—'])
    expect(screen.getByText('2 rows')).toBeInTheDocument()
    expect(screen.queryByText(/JSON|"columns"/)).not.toBeInTheDocument()

    expect(screen.getByText('Only originated loans are counted.')).toBeInTheDocument()
    expect(screen.getByText('action_taken in (1)')).toBeInTheDocument()
    expect(screen.getByText(SQL)).toBeInTheDocument()
  })

  it('shows a loading state and blocks resubmission while the request is pending', async () => {
    let resolve!: (value: Response) => void
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((r) => (resolve = r))))

    await ask()

    expect(screen.getByRole('status')).toHaveTextContent(/writing and running the query/i)
    expect(screen.getByRole('button', { name: /asking/i })).toBeDisabled()
    expect(screen.getByLabelText(/ask a question/i)).toBeDisabled()

    resolve(json(response({ columns: ['n'], rows: [[1]] })))
    expect(await screen.findByRole('table')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('')
    expect(screen.getByRole('button', { name: /ask question/i })).toBeEnabled()
  })

  it('says so when an answered query returns no rows', async () => {
    mockFetch(json(response({ columns: ['loan_type'], rows: [], answer_note: 'No summary for this result.' })))
    await ask()
    expect(await screen.findByText(/returned no rows/i)).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows the fallback note when there is no written summary', async () => {
    mockFetch(
      json(
        response({
          answer_note: 'No plain-language summary is available for this kind of result yet; see the rows.',
          columns: ['n'],
          rows: [[42]],
        }),
      ),
    )
    await ask()
    expect(await screen.findByText(/no plain-language summary is available/i)).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: '42' })).toBeInTheDocument()
  })

  it('warns when the result was truncated', async () => {
    mockFetch(json(response({ columns: ['n'], rows: [[1], [2]], truncated: true, row_limit: 2 })))
    await ask()
    expect(await screen.findByText(/only the first 2 rows are shown/i)).toBeInTheDocument()
  })

  it('shows clarification options and adds the chosen one to the question without sending it', async () => {
    const fetchMock = mockFetch(
      json(
        response({
          status: 'clarification',
          clarification: {
            question: 'Which applications should be included?',
            options: ['Originated loans only', 'All applications'],
          },
        }),
      ),
    )
    const user = await ask('average loan amount')

    expect(await screen.findByText('Which applications should be included?')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Originated loans only' }))

    expect(screen.getByLabelText(/ask a question/i)).toHaveValue('average loan amount (Originated loans only)')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows the refusal message', async () => {
    mockFetch(
      json(
        response({
          status: 'refused',
          refusal: { reason: 'out_of_scope', message: 'The data has no information about credit scores.' },
        }),
      ),
    )
    await ask('What is the average credit score?')
    expect(await screen.findByText(/can't be answered from this data/i)).toBeInTheDocument()
    expect(screen.getByText('The data has no information about credit scores.')).toBeInTheDocument()
  })

  it('shows pipeline errors from an HTTP 200 body, with the rejected SQL', async () => {
    mockFetch(
      json(
        response({
          status: 'sql_rejected',
          sql: 'DROP TABLE loans',
          error: { stage: 'guard', category: 'not_select', message: 'Only SELECT queries are allowed.' },
        }),
      ),
    )
    await ask()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(/rejected by the safety checks/i)
    expect(alert).toHaveTextContent('Only SELECT queries are allowed.')
    expect(screen.getByText('DROP TABLE loans')).toBeInTheDocument()
  })

  it.each([
    [new Response('{"detail":[]}', { status: 422 }), /between 1 and 2,000 characters/],
    [new Response('{"detail":"busy"}', { status: 503, headers: { 'Retry-After': '5' } }), /try again in 5 seconds/],
    [new Response('Internal Server Error', { status: 500 }), /could not complete the request \(HTTP 500\)/],
    [new Response('<!doctype html><html></html>', { status: 200 }), /not valid JSON/],
    [new TypeError('Failed to fetch'), /could not reach the server/i],
  ])('reports transport failure %#', async (reply, message) => {
    mockFetch(reply)
    await ask()
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    expect(screen.queryByRole('heading', { name: 'Result' })).not.toBeInTheDocument()
  })

  it('clears the previous result when a new question is asked', async () => {
    mockFetch(
      json(response({ columns: ['n'], rows: [[1]] })),
      new Response('', { status: 500 }),
    )
    const user = await ask()
    expect(await screen.findByRole('table')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /ask question/i }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/HTTP 500/)
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('does not send a whitespace-only question', async () => {
    const fetchMock = mockFetch()
    const user = userEvent.setup()
    render(<App />)
    await user.type(screen.getByLabelText(/ask a question/i), '   ')
    expect(screen.getByRole('button', { name: /ask question/i })).toBeDisabled()
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
