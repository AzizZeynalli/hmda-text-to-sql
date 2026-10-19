import { useRef, useState } from 'react'
import { askQuestion } from './api'
import type { AskResponse } from './types'
import AnswerPanel from './components/AnswerPanel'
import QuestionForm from './components/QuestionForm'

function App() {
  const [question, setQuestion] = useState('')
  const [submittedQuestion, setSubmittedQuestion] = useState('')
  const [loading, setLoading] = useState(false)
  const [result, setResult] = useState<AskResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  async function handleSubmit() {
    const text = question.trim()
    if (!text || loading) return

    setLoading(true)
    setError(null)
    setResult(null)
    setSubmittedQuestion(text)

    try {
      setResult(await askQuestion(text))
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Something went wrong.')
    } finally {
      setLoading(false)
    }
  }

  // Adds the chosen clarification to the question without sending it, so asking again
  // (a paid model call) stays the user's decision.
  function handleUseOption(option: string) {
    setQuestion(`${submittedQuestion} (${option})`)
    textareaRef.current?.focus()
  }

  return (
    <main>
      <header>
        <h1>HMDA Explorer</h1>
        <p className="lede">
          Ask about 2024 mortgage records from Los Angeles and Santa Barbara counties.
        </p>
      </header>

      <QuestionForm
        question={question}
        loading={loading}
        onQuestionChange={setQuestion}
        onSubmit={handleSubmit}
        textareaRef={textareaRef}
      />

      {error && (
        <div className="callout error" role="alert">
          {error}
        </div>
      )}

      {result && (
        <AnswerPanel question={submittedQuestion} result={result} onUseOption={handleUseOption} />
      )}
    </main>
  )
}

export default App
