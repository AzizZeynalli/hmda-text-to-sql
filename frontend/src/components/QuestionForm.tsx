import type { RefObject } from 'react'
import { MAX_QUESTION_LENGTH } from '../api'

type QuestionFormProps = {
  question: string
  loading: boolean
  onQuestionChange: (value: string) => void
  onSubmit: () => void
  textareaRef?: RefObject<HTMLTextAreaElement | null>
}

export default function QuestionForm({
  question,
  loading,
  onQuestionChange,
  onSubmit,
  textareaRef,
}: QuestionFormProps) {
  const canSubmit = !loading && question.trim().length > 0

  return (
    <form
      className="question-form"
      onSubmit={(event) => {
        event.preventDefault()
        if (canSubmit) onSubmit()
      }}
    >
      <label htmlFor="question">Ask a question about the mortgage data</label>
      <textarea
        id="question"
        ref={textareaRef}
        value={question}
        onChange={(event) => onQuestionChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
            event.preventDefault()
            if (canSubmit) onSubmit()
          }
        }}
        placeholder="What were the main denial reasons?"
        maxLength={MAX_QUESTION_LENGTH}
        rows={3}
        disabled={loading}
        required
      />
      <div className="form-row">
        <button type="submit" disabled={!canSubmit}>
          {loading ? 'Asking…' : 'Ask question'}
        </button>
        <p role="status" className="status">
          {loading ? (
            <>
              <span className="spinner" aria-hidden="true" /> Writing and running the query…
            </>
          ) : (
            ''
          )}
        </p>
      </div>
    </form>
  )
}
