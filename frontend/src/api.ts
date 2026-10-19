import type { AskResponse } from './types'

export const MAX_QUESTION_LENGTH = 2000

// Every pipeline outcome (answered, clarification, refusal, rejected SQL, model error) arrives as
// HTTP 200 with its status in the body. Only transport problems throw.
export async function askQuestion(question: string): Promise<AskResponse> {
  const trimmed = question.trim()

  if (!trimmed) {
    throw new Error('Please enter a question.')
  }

  if (trimmed.length > MAX_QUESTION_LENGTH) {
    throw new Error('Please keep your question to 2,000 characters or fewer.')
  }

  let response: Response

  try {
    response = await fetch('/api/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question: trimmed }),
    })
  } catch {
    throw new Error(
      'Could not reach the server. Check that the backend is running.',
    )
  }

  if (!response.ok) {
    throw new Error(httpErrorMessage(response))
  }

  // Without the dev proxy (or behind a misconfigured server) /api/ask can come back as the
  // index.html page with status 200, which would otherwise fail with a cryptic parse error.
  try {
    return (await response.json()) as AskResponse
  } catch {
    throw new Error(
      'The server sent a response that was not valid JSON. Check that the API is running behind /api.',
    )
  }
}

function httpErrorMessage(response: Response): string {
  switch (response.status) {
    case 422:
      return 'Please enter a question between 1 and 2,000 characters.'
    case 503: {
      const retryAfter = Number(response.headers.get('Retry-After'))
      return retryAfter > 0
        ? `The server is busy with other questions. Please try again in ${retryAfter} seconds.`
        : 'The server is busy with other questions. Please try again shortly.'
    }
    default:
      return `The server could not complete the request (HTTP ${response.status}).`
  }
}
