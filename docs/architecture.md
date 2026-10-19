# Architecture

```mermaid
flowchart TD
    UI["React UI"] --> API["FastAPI"]
    API --> Pipeline["Shared Python pipeline"]
    Eval["Evaluation runner"] --> Pipeline
    Pipeline --> Model["Sonnet"]
    Model -->|SQL| Checks["SQL guard and population check"]
    Checks -->|Accepted| DB[("DuckDB")]
    DB --> Response["Response: results, summary or message"]
    Model -->|Clarification, refusal or error| Response
    Checks -->|Rejected| Response
    Response --> API
    Response --> Eval
    API --> UI
```

FastAPI serves the built React interface. The model receives schema descriptions and domain rules, and each question gets exactly one model call, with no retries. Accepted queries execute through restricted DuckDB connections; execution failures return errors. Every number shown comes from the executed query: summaries are written by code from the result rows, not by the model. A validated loader builds DuckDB from the original CSV and preserves all rows. Evaluation compares pipeline results with independent CSV-based reference calculations.