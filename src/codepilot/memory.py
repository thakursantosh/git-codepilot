"""Three memory tiers.

* Episodic  — LangGraph Memory Store (session summaries; last 3 read at startup)
* Semantic  — ChromaDB lessons keyed by repo + issue type (JSON fallback if chromadb is absent)
* Working   — see models.WorkingMemory (task-scoped, in RAM)
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path


class EpisodicMemory:
    def __init__(self, data_dir: Path, repo_slug: str):
        from langgraph.store.memory import InMemoryStore
        self.path = Path(data_dir) / "sessions.json"
        self.ns = ("codepilot", "sessions", repo_slug)
        self.store = InMemoryStore()
        self.session_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        self.started = time.time()
        self.tasks: list[dict] = []
        if self.path.exists():                      # persist across process restarts
            for s in json.loads(self.path.read_text()).get(repo_slug, []):
                self.store.put(self.ns, s["session_id"], s)

    def record_task(self, task) -> None:
        self.tasks.append({"issue_id": task.issue_number, "task_id": task.id,
                           "task_type": task.task_type.value if task.task_type else None,
                           "files_modified": list(task.files_modified), "outcome": task.state.value,
                           "duration_s": round(task.duration, 1), "title": task.title,
                           "pr_url": task.pr_url, "error": task.error})

    def recent_sessions(self, n: int = 3) -> list[dict]:
        items = [i.value for i in self.store.search(self.ns, limit=200)]
        return sorted(items, key=lambda s: s["started"], reverse=True)[:n]

    def recently_failed_ids(self, n: int = 3) -> set[int]:
        return {t["issue_id"] for s in self.recent_sessions(n) for t in s["tasks"]
                if t["outcome"] == "FAILED" and t["issue_id"] is not None}

    def end_session(self) -> dict:
        summary = {"session_id": self.session_id, "started": self.started, "ended": time.time(),
                   "tasks": self.tasks,
                   "totals": {o: sum(1 for t in self.tasks if t["outcome"] == o) for o in ("DONE", "FAILED")}}
        if self.tasks:
            self.store.put(self.ns, self.session_id, summary)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            allsessions = json.loads(self.path.read_text()) if self.path.exists() else {}
            allsessions[self.ns[-1]] = [i.value for i in self.store.search(self.ns, limit=200)]
            self.path.write_text(json.dumps(allsessions, indent=1))
        return summary


def _tok(s: str) -> set[str]:
    return {w for w in re.split(r"\W+", s.lower()) if len(w) > 2}


class SemanticMemory:
    """Cross-session 'lessons learned', created after a PR is *merged*."""

    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.col = None
        try:
            import chromadb
            self.col = chromadb.PersistentClient(path=str(self.dir / "chroma")).get_or_create_collection("lessons")
        except Exception:
            self._fallback = self.dir / "lessons.json"

    def add_lesson(self, repo: str, issue_type: str, issue: str, files: list[str], approach: str) -> None:
        doc = f"{issue}\nApproach: {approach}"
        meta = {"repo": repo, "issue_type": issue_type, "files": json.dumps(files), "approach": approach[:1500],
                "issue": issue[:500]}
        if self.col is not None:
            self.col.add(ids=[uuid.uuid4().hex], documents=[doc], metadatas=[meta])
        else:
            data = json.loads(self._fallback.read_text()) if self._fallback.exists() else []
            data.append({"doc": doc, **meta})
            self._fallback.write_text(json.dumps(data))

    def similar(self, repo: str, issue_type: str, query: str, k: int = 3) -> list[dict]:
        def fmt(meta: dict) -> dict:
            return {"issue": meta["issue"], "issue_type": meta["issue_type"],
                    "files": json.loads(meta["files"]), "approach": meta["approach"]}
        out: list[dict] = []
        if self.col is not None:
            if self.col.count() == 0:
                return []
            for where in ({"$and": [{"repo": repo}, {"issue_type": issue_type}]}, {"repo": repo}):
                res = self.col.query(query_texts=[query], n_results=k, where=where)
                for m in res["metadatas"][0]:
                    if fmt(m) not in out:
                        out.append(fmt(m))
                if len(out) >= k:
                    break
            return out[:k]
        if not self._fallback.exists():
            return []
        q = _tok(query)
        data = [d for d in json.loads(self._fallback.read_text()) if d["repo"] == repo]
        data.sort(key=lambda d: (d["issue_type"] == issue_type, len(q & _tok(d["doc"]))), reverse=True)
        return [fmt(d) for d in data[:k]]


class PendingLessons:
    """PRs opened by CodePilot whose lessons are extracted only once they are merged."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "pending_lessons.json"

    def _load(self) -> list[dict]:
        return json.loads(self.path.read_text()) if self.path.exists() else []

    def add(self, item: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._load() + [item]))

    def pop_where(self, is_merged) -> list[dict]:
        keep, ready = [], []
        for it in self._load():
            (ready if is_merged(it["pr_number"]) else keep).append(it)
        if ready:
            self.path.write_text(json.dumps(keep))
        return ready
