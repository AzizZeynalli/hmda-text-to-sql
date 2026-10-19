import type { AskResponse, Population } from '../types'

function describePopulation(population: Population): string {
  return population.scope === 'codes'
    ? `action_taken in (${population.codes.join(', ')})`
    : population.scope
}

// How the answer was produced: the model's explanation and assumptions, the population the
// backend verified from the SQL, and the SQL itself. Shown for any response that has SQL.
export default function SqlPanel({ result }: { result: AskResponse }) {
  if (!result.sql) return null

  return (
    <details className="sql-panel">
      <summary>How this was answered</summary>
      {result.explanation && <p>{result.explanation}</p>}
      {result.assumptions.length > 0 && (
        <>
          <h4>Model-proposed assumptions</h4>
          <ul>
            {result.assumptions.map((assumption) => (
              <li key={assumption}>{assumption}</li>
            ))}
          </ul>
        </>
      )}
      {result.population && (
        <p>
          <strong>Population checked against the SQL:</strong>{' '}
          <code>{describePopulation(result.population)}</code>
        </p>
      )}
      <h4>SQL</h4>
      <pre>
        <code>{result.sql}</code>
      </pre>
    </details>
  )
}
