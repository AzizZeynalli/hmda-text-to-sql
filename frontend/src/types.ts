export type Population = {
  scope: 'codes' | 'all' | 'none'
  codes: number[]
}

export type PipelineStatus =
  | 'answered'
  | 'clarification'
  | 'refused'
  | 'sql_rejected'
  | 'population_unverified'
  | 'population_mismatch'
  | 'execution_failed'
  | 'model_error'

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue }

export type AskResponse = {
  id: string
  status: PipelineStatus
  answer_text: string | null
  answer_note: string | null
  sql: string | null
  explanation: string | null
  assumptions: string[]
  declared_population: Population | null
  population: Population | null
  columns: string[]
  rows: JsonValue[][]
  truncated: boolean
  row_limit: number | null

  clarification: {
    question: string
    options: string[]
  } | null

  refusal: {
    reason: string
    message: string
  } | null

  error: {
    stage: string
    category: string
    message: string
  } | null
}