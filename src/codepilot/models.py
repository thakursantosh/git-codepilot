"""Task model, orchestrator state machine, and task-scoped working memory."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class TaskType(str, Enum):
    BUG_FIX = "bug_fix"
    FEATURE_ADDITION = "feature_addition"
    DEPENDENCY_UPDATE = "dependency_update"
    DOCUMENTATION = "documentation"
    CONFIG_CHANGE = "config_change"


class TaskState(str, Enum):
    TRIAGED = "TRIAGED"
    EXPLORING = "EXPLORING"
    IMPLEMENTING = "IMPLEMENTING"
    TESTING = "TESTING"
    PR_OPENED = "PR_OPENED"
    DONE = "DONE"
    FAILED = "FAILED"


S = TaskState
TRANSITIONS: dict[TaskState, set[TaskState]] = {
    S.TRIAGED: {S.EXPLORING, S.FAILED},
    S.EXPLORING: {S.IMPLEMENTING, S.FAILED},
    S.IMPLEMENTING: {S.TESTING, S.FAILED},
    S.TESTING: {S.IMPLEMENTING, S.PR_OPENED, S.FAILED},   # TESTING -> IMPLEMENTING == retry
    S.PR_OPENED: {S.DONE, S.FAILED},
    S.DONE: set(),
    S.FAILED: set(),
}
TERMINAL = {S.DONE, S.FAILED}


class IllegalTransition(Exception):
    pass


@dataclass
class Task:
    title: str
    body: str = ""
    issue_number: Optional[int] = None
    labels: list[str] = field(default_factory=list)
    reporter: Optional[str] = None
    url: str = ""
    source: str = "github"                      # "github" | "manual"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    task_type: Optional[TaskType] = None
    state: TaskState = TaskState.TRIAGED
    skill_name: str = ""
    retries: int = 0
    current_agent: str = "Orchestrator"
    todos: list[dict] = field(default_factory=list)
    branch: str = ""
    pr_number: Optional[int] = None
    pr_url: str = ""
    approach: str = ""
    files_modified: list[str] = field(default_factory=list)
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None

    @property
    def key(self) -> str:
        return str(self.issue_number) if self.issue_number is not None else self.id

    @property
    def label(self) -> str:
        return f"Issue #{self.issue_number}" if self.issue_number is not None else f"Task {self.id}"

    @property
    def duration(self) -> float:
        return (self.finished_at or time.time()) - self.started_at

    def transition(self, new: TaskState) -> None:
        if new == self.state:
            return
        if new not in TRANSITIONS[self.state]:
            raise IllegalTransition(f"{self.state.value} -> {new.value}")
        self.state = new
        if new in TERMINAL:
            self.finished_at = time.time()


@dataclass
class WorkingMemory:
    """Task-scoped, in-memory. Handed to subagents explicitly (as /working/memory.json),
    never inferred from conversation history. Cleared when the task is DONE/FAILED."""
    issue: dict[str, Any] = field(default_factory=dict)
    repo_map_path: str = ""
    repo_map_tokens: int = 0
    relevant_files: list[str] = field(default_factory=list)
    retrieval_strategy: str = "keyword"
    current_diff_path: str = ""
    files_modified: list[str] = field(default_factory=list)
    test_results: dict[str, Any] = field(default_factory=dict)
    test_failures: int = 0
    retry_count: int = 0
    lessons: list[dict] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def clear(self) -> None:
        self.__init__()  # type: ignore[misc]
