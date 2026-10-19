import { formatCell } from '../format'
import type { JsonValue } from '../types'

type ResultTableProps = {
  columns: string[]
  rows: JsonValue[][]
  truncated: boolean
  rowLimit: number | null
}

export default function ResultTable({ columns, rows, truncated, rowLimit }: ResultTableProps) {
  if (rows.length === 0) {
    return <p className="note">The query ran but returned no rows.</p>
  }

  const numeric = columns.map((_, i) => rows.every((row) => row[i] === null || typeof row[i] === 'number'))

  return (
    <>
      {truncated && (
        <p className="note warning" role="note">
          Only the first {rowLimit ?? rows.length} rows are shown; the full result was longer.
        </p>
      )}
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {columns.map((column, i) => (
                <th key={i} scope="col" className={numeric[i] ? 'num' : undefined}>
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, r) => (
              <tr key={r}>
                {row.map((cell, i) => (
                  <td key={i} className={[numeric[i] && 'num', cell === null && 'null'].filter(Boolean).join(' ') || undefined}>
                    {formatCell(cell)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="caption">
        {rows.length} {rows.length === 1 ? 'row' : 'rows'}
      </p>
    </>
  )
}
