"""Human-in-the-loop gates, implemented with LangGraph interrupts (works from inside nested subagents)."""
from __future__ import annotations

from langgraph.types import interrupt

GATES = {
    "open_pr_to_default": "Opening a PR to main/master (irreversible without revert)",
    "large_commit": "Commit touching more than 5 files (risk of unintended scope)",
    "git_push": "execute call containing `git push` (network operation)",
    "retry_after_failures": "Retry after 2 failed test runs (prevents infinite loops)",
    "blocked_operation": "Coder requested a guardrail-blocked operation",
}


def ask_human(kind: str, summary: str, details: str = "", agent: str = "") -> bool:
    """Pause the whole graph and wait for approve/reject from the TUI. Call BEFORE any side effects:
    LangGraph re-runs the node from its start on resume."""
    decision = interrupt({"kind": kind, "gate": GATES.get(kind, kind), "summary": summary,
                          "details": details[:6000], "agent": agent})
    if isinstance(decision, dict):
        return bool(decision.get("approved"))
    return str(decision).strip().lower() in ("approve", "approved", "yes", "y", "true")
