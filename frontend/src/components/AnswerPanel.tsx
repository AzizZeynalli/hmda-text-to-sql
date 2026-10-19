import type { AskResponse, PipelineStatus } from '../types'
import ResultTable from './ResultTable'
import SqlPanel from './SqlPanel'

type AnswerPanelProps = {
  question: string
  result: AskResponse
  onUseOption: (option: string) => void
}

// Headings for statuses where no rows were produced. The detail text always comes from the
// backend's error message; these only say which step stopped the request.
const FAILURE_TITLES: Partial<Record<PipelineStatus, string>> = {
  sql_rejected: 'The generated query was rejected by the safety checks',
  population_unverified: 'The records this query covers could not be verified',
  population_mismatch: 'The query did not match the records it said it would use',
  execution_failed: 'The query could not be run',
  model_error: 'The model could not answer this question',
}

export default function AnswerPanel({ question, result, onUseOption }: AnswerPanelProps) {
  return (
    <section className="panel" aria-labelledby="result-heading">
      <h2 id="result-heading">Result</h2>
      <p className="asked">
        <span>You asked:</span> {question}
      </p>

      {result.status === 'answered' && (
        <>
          {result.answer_text ? (
            <p className="answer">{result.answer_text}</p>
          ) : (
            result.answer_note && <p className="note">{result.answer_note}</p>
          )}
          <h3>Underlying numbers</h3>
          <ResultTable
            columns={result.columns}
            rows={result.rows}
            truncated={result.truncated}
            rowLimit={result.row_limit}
          />
        </>
      )}

      {result.status === 'clarification' && result.clarification && (
        <div className="callout info">
          <h3>Can you clarify?</h3>
          <p>{result.clarification.question}</p>
          {result.clarification.options.length > 0 && (
            <ul className="options">
              {result.clarification.options.map((option) => (
                <li key={option}>
                  <button type="button" className="secondary" onClick={() => onUseOption(option)}>
                    {option}
                  </button>
                </li>
              ))}
            </ul>
          )}
          <p className="note">
            Pick an option to add it to your question, or edit the question above, then ask again.
          </p>
        </div>
      )}

      {result.status === 'refused' && result.refusal && (
        <div className="callout info">
          <h3>This question can't be answered from this data</h3>
          <p>{result.refusal.message}</p>
        </div>
      )}

      {result.error && (
        <div className="callout error" role="alert">
          <h3>{FAILURE_TITLES[result.status] ?? 'The question could not be completed'}</h3>
          <p>{result.error.message}</p>
        </div>
      )}

      <SqlPanel result={result} />
    </section>
  )
}
