"""Request records for evaluation: one JSON object per question, appended to a JSONL file.

Records hold the question, the model's raw reply, the SQL, each check's outcome and result metadata
(columns, row count, truncation), but not the result rows. They never hold the API key. The
default file is under data/, which is not committed.

JsonlRecorder is safe to share between threads (the API handles requests concurrently): each
record is written as one line under a lock, so lines never interleave.
"""
import json
import threading
from pathlib import Path

DEFAULT_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "logs" / "requests.jsonl"


class JsonlRecorder:
    def __init__(self, path=DEFAULT_LOG_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, entry):
        line = json.dumps(entry, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as file:
                file.write(line)


class MemoryRecorder:
    def __init__(self):
        self.entries = []

    def record(self, entry):
        # Round-trip through JSON so tests see exactly what a file would contain.
        self.entries.append(json.loads(json.dumps(entry, default=str)))
