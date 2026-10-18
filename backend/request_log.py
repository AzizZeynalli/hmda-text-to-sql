"""Request records for evaluation: one JSON object per question, appended to a JSONL file.

Records hold the question, the model's raw reply, the SQL, each check's outcome and result metadata
(columns, row count, truncation), but not the result rows. They never hold the API key. The
default file is under data/, which is not committed.
"""
import json
from pathlib import Path

DEFAULT_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "logs" / "requests.jsonl"


class JsonlRecorder:
    def __init__(self, path=DEFAULT_LOG_PATH):
        self.path = Path(path)

    def record(self, entry):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(json.dumps(entry, default=str) + "\n")


class MemoryRecorder:
    def __init__(self):
        self.entries = []

    def record(self, entry):
        # Round-trip through JSON so tests see exactly what a file would contain.
        self.entries.append(json.loads(json.dumps(entry, default=str)))
