import type { JsonValue } from './types'

// Presentation only: values are shown as the backend sent them, with long decimals shortened.
// Integers are left ungrouped because many HMDA columns are codes, not quantities.
export function formatCell(value: JsonValue): string {
  if (value === null) return '—'
  if (typeof value === 'number') {
    if (Number.isInteger(value)) return String(value)
    return Math.abs(value) >= 1
      ? value.toLocaleString('en-US', { maximumFractionDigits: 2, useGrouping: false })
      : value.toLocaleString('en-US', { maximumSignificantDigits: 3 })
  }
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}
