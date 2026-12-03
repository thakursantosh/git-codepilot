"""Per-task log file for post-mortems: <data_dir>/logs/<started>-<task id>.log

Contains, with timestamps:
- everything shown in the UI log while the task runs;
- full (untruncated) model messages, tool-call arguments and tool results;
- HTTP/retry lines from the LLM client libraries (shows rate-limit 429s and retry waits);
- the traceback if the task crashes.

Logs live outside the task workspace (which is deleted when a task succeeds), so every task keeps its log.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

DETAIL_LIMIT = 20_000          # chars per detail entry (a whole file read can be huge)
# Loggers of the HTTP / LLM client libraries: request lines, status codes, "Retrying request ... in Ns".
CLIENT_LOGGERS = ("httpx", "groq", "openai", "anthropic", "google_genai", "langchain_google_genai")


def _stamp() -> str:
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t % 1 * 1000):03d}"


class _Handler(logging.Handler):
    def __init__(self, log: "TaskLog"):
        super().__init__(logging.INFO)
        self.log = log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.log.write(f"lib:{record.name}", record.getMessage())
        except Exception:
            pass


class TaskLog:
    def __init__(self, logs_dir: Path, task_id: str, header: dict):
        logs_dir.mkdir(parents=True, exist_ok=True)
        self.path = logs_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{task_id}.log"
        self._fh = self.path.open("a", encoding="utf-8", buffering=1)      # line-buffered: survives crashes
        self._lock = threading.Lock()                                      # tools run in worker threads
        self._fh.write("=" * 100 + "\n" + "\n".join(f"{k}: {v}" for k, v in header.items()) + "\n" + "=" * 100 + "\n")
        self._handler = _Handler(self)
        self._saved_levels: dict[str, int] = {}
        for name in CLIENT_LOGGERS:
            lg = logging.getLogger(name)
            self._saved_levels[name] = lg.level
            if lg.getEffectiveLevel() > logging.INFO:
                lg.setLevel(logging.INFO)
            lg.addHandler(self._handler)

    def write(self, source: str, text: str) -> None:
        if self._fh is None:
            return
        lines = str(text).rstrip("\n").splitlines() or [""]
        out = f"{_stamp()} [{source}] {lines[0]}\n" + "".join(f"{'':>14}{l}\n" for l in lines[1:])
        with self._lock:
            if self._fh is not None:
                self._fh.write(out)

    def detail(self, source: str, label: str, text: str) -> None:
        """File-only, untruncated (up to DETAIL_LIMIT) content."""
        text = str(text)
        if len(text) > DETAIL_LIMIT:
            text = text[:DETAIL_LIMIT] + f"\n…[{len(text) - DETAIL_LIMIT} more chars truncated]"
        self.write(source, f"{label}:\n{text}")

    def close(self) -> None:
        for name, level in self._saved_levels.items():
            lg = logging.getLogger(name)
            lg.removeHandler(self._handler)
            lg.setLevel(level)
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None
