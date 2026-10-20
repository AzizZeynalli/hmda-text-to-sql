# Correctness follow-up

Post-submission work

## Summary meaning

A familiar column name alone must not authorize a summary.

- record_count or application_count must come from a supported COUNT expression.
- mean_loan_amount must come from AVG(applications.loan_amount).
- median_loan_amount must come from MEDIAN(applications.loan_amount).
- Start with direct aggregates and plain label joins.
- Computed expressions, unclear column lineage or unsupported query shapes
  keep the result table with a fallback note.
- This checks supported metric expressions, not whether the SQL answers
  the user's question or whether every join preserves record counts.

Examples:
- COUNT(*) AS record_count: eligible.
- SUM(loan_amount) AS record_count: no summary.
- AVG(action_taken) AS mean_loan_amount: no summary.
- Valid SQL with unsupported expressions: keep rows, no summary.

## Denial-query failure

Save the exact failing SQL and error from the request log as a regression
fixture. Remove secrets or machine-specific paths.

First reproduce the UNION ORDER BY failure offline. Explain the proposed
fix before implementing it.

Do not silently rewrite generated SQL, weaken validation or introduce
automatic retries. Any prompt change gets a new prompt version.

Preserve the original failure and all later outcomes. New live checks
must be recorded separately from the frozen evaluations.