"""Per-task context and the custom tools each agent role gets.

State transitions are driven by tools (deterministic), not by the LLM promising to update a state.
HITL gates are enforced inside the tools, before any side effect.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from langchain_core.tools import tool

from . import repo_map as rm
from .config import Config
from .github_client import kebab
from .guardrails import Guardrails
from .hitl import ask_human
from .models import IllegalTransition, Task, TaskState, WorkingMemory
from .sandbox import compute_changes, make_backend, prepare_sandbox, unified_diff
from .testparse import parse_test_output

COMMIT_PREFIX = {"bug_fix": "fix", "feature_addition": "feat", "dependency_update": "chore",
                 "documentation": "docs", "config_change": "chore"}


@dataclass
class TaskContext:
    cfg: Config
    task: Task
    wm: WorkingMemory
    workspace: Path
    gateway: object
    emit: Callable[[str, str], None]            # (source, text) -> UI log
    notify: Callable[[Task], None]              # task changed -> UI refresh
    guard: Guardrails = None                    # type: ignore[assignment]
    entries: dict = field(default_factory=dict)
    baseline: list[str] = field(default_factory=list)
    retry_approved: bool = False
    _shell: object = None

    def __post_init__(self):
        (self.workspace / "sandbox").mkdir(parents=True, exist_ok=True)
        (self.workspace / "working").mkdir(parents=True, exist_ok=True)
        self.guard = Guardrails(self.workspace / "sandbox")

    # -- helpers
    def backend(self, role: str):
        return make_backend(self.workspace, self.cfg.repo_path, role, self.guard, self.emit)

    @property
    def shell(self):
        if self._shell is None:
            self._shell = self.backend("tester").default
        return self._shell

    def advance(self, state: TaskState) -> None:
        old = self.task.state
        try:
            self.task.transition(state)
        except IllegalTransition:
            return
        if old != state:
            self.emit("State", f"{old.value} → {state.value}")
            self.notify(self.task)

    def fail(self, reason: str) -> None:
        self.task.error = reason
        self.advance(TaskState.FAILED)
        self.emit("Orchestrator", f"❌ {self.task.label} FAILED: {reason}")

    def write_working(self, name: str, content: str) -> None:
        (self.workspace / "working" / name).write_text(content)

    def sync_working_memory(self) -> None:
        self.write_working("memory.json", json.dumps(self.wm.snapshot(), indent=2, default=str))

    def query_text(self) -> str:
        return f"{self.task.title}\n{self.task.body}"[:3000]

    def changes(self) -> dict:
        return compute_changes(self.cfg.repo_path, self.workspace / "sandbox", self.baseline)


# ---------------------------------------------------------------- orchestrator
def orchestrator_tools(ctx: TaskContext) -> list:
    @tool
    def fail_task(reason: str) -> str:
        """Mark the task FAILED when it cannot be completed (e.g. tests keep failing, merge conflict, human rejected)."""
        ctx.fail(reason)
        return "Task marked FAILED. Stop now and give a short final report."

    @tool
    def get_working_memory() -> str:
        """Return the task-scoped working memory (issue, relevant files, retries, test results...) as JSON."""
        ctx.wm.retry_count = ctx.task.retries
        return json.dumps(ctx.wm.snapshot(), indent=2, default=str)

    return [fail_task, get_working_memory, *ctx.gateway.toolkit_tools()]


# ---------------------------------------------------------------- repo exploration (deterministic, no LLM)
# Used directly by the Orchestrator by default; wrapped as tools for the optional repo-explorer subagent
# (Config.use_explorer_agent).
def build_repo_map_for_task(ctx: TaskContext) -> rm.RepoMap:
    """Load/refresh the cached Repo Map and write it to /repo_map.md in the task workspace."""
    ctx.advance(TaskState.EXPLORING)
    m = rm.load_or_build(ctx.cfg.repo_path, ctx.cfg.repo_map_budget, ctx.cfg.data_dir / "cache")
    ctx.entries = m.entries
    (ctx.workspace / "repo_map.md").write_text(m.text)
    ctx.wm.repo_map_path, ctx.wm.repo_map_tokens = "/repo_map.md", m.tokens
    ctx.sync_working_memory()
    return m


def find_relevant_files_for_task(ctx: TaskContext, query: str = "") -> list[tuple[str, float]]:
    """Retrieve the top-K relevant files and save them to /working/relevant_files.json."""
    if not ctx.entries:
        ctx.entries = rm.load_or_build(ctx.cfg.repo_path, ctx.cfg.repo_map_budget, ctx.cfg.data_dir / "cache").entries
    res, used = rm.find_relevant(ctx.entries, ctx.cfg.repo_path, ctx.cfg.data_dir,
                                 query or ctx.query_text(), ctx.wm.retrieval_strategy, ctx.cfg.top_k)
    ctx.wm.relevant_files = [p for p, _ in res]
    ctx.wm.retrieval_strategy = used
    ctx.write_working("relevant_files.json", json.dumps([{"path": p, "score": round(s, 3)} for p, s in res], indent=1))
    ctx.sync_working_memory()
    ctx.emit("RepoExplorer", f"Found {len(res)} relevant files ({used})")
    return res


def explorer_tools(ctx: TaskContext) -> list:
    @tool
    def build_repo_map() -> str:
        """Build (or load from cache) the token-budgeted Repo Map and store it at /repo_map.md in the shared filesystem."""
        m = build_repo_map_for_task(ctx)
        return (f"Repo Map written to /repo_map.md ({len(m.entries)} files, {m.tokens}/{ctx.cfg.repo_map_budget} tokens, "
                f"{m.detail}, {m.source}). Read it with read_file; real files live under /repo/.")

    @tool
    def find_relevant_files(query: str = "") -> str:
        """Return the top-K most relevant files for the task using the strategy chosen by the Orchestrator
        (keyword over summaries, or ChromaDB embeddings). Leave query empty to use the task text."""
        res = find_relevant_files_for_task(ctx, query)
        used = ctx.wm.retrieval_strategy
        if not res:
            return (f"strategy={used}\nNo existing files matched. If the task is to CREATE something new, that is fine: "
                    "pick a sensible location from /repo_map.md (mirror the existing package/test layout) and report it.")
        return f"strategy={used}\n" + "\n".join(f"/repo/{p}  (score {s:.2f})" for p, s in res) + \
               "\nSaved to /working/relevant_files.json. Use read_file to load only what you need."

    return [build_repo_map, find_relevant_files]


# ---------------------------------------------------------------- coder
def coder_tools(ctx: TaskContext) -> list:
    @tool
    def prepare_sandbox_copy(extra_files: list[str] | None = None) -> str:
        """Copy the relevant file subset (from /working/relevant_files.json, plus extra_files) into /sandbox/.
        Edit ONLY files under /sandbox/. Call once before editing."""
        files = list(dict.fromkeys(ctx.wm.relevant_files + (extra_files or [])))
        # An empty list is legitimate for "create a new file" tasks: the sandbox then holds only config
        # files, and new files written under /sandbox/ are picked up by make_diff/commit as additions.
        ctx.baseline = prepare_sandbox(ctx.cfg.repo_path, ctx.workspace / "sandbox", files)
        ctx.advance(TaskState.IMPLEMENTING)
        note = "" if files else (" No existing files matched, so this looks like a NEW-FILE task: create files under "
                                 "/sandbox/ following the layout in /repo_map.md (e.g. /sandbox/demo/new_module.py).")
        return f"Sandbox ready at /sandbox/ with {len(ctx.baseline)} files: " + ", ".join(ctx.baseline[:40]) + note

    @tool
    def make_diff() -> str:
        """Generate the unified diff of /sandbox/ vs the repo and write it to /working/proposed_diff.txt for review."""
        ch = ctx.changes()
        diff = unified_diff(ctx.cfg.repo_path, ch)
        ctx.write_working("proposed_diff.txt", diff or "(no changes)\n")
        ctx.wm.current_diff_path = "/working/proposed_diff.txt"
        ctx.wm.files_modified = sorted(ch)
        ctx.task.files_modified = sorted(ch)
        ctx.sync_working_memory()
        ctx.notify(ctx.task)
        return f"Diff written to /working/proposed_diff.txt — {len(ch)} files changed: {', '.join(sorted(ch))}"

    @tool
    def request_human_approval(operation: str, reason: str, command: str = "", path: str = "") -> str:
        """Ask the human to approve an operation the guardrails blocked. Explain exactly what you want to do and why.
        Pass the exact `command` or `path` so approval applies to that one operation."""
        ok = ask_human("blocked_operation", f"{operation} — {reason}", f"command: {command}\npath: {path}", "Coder")
        if ok:
            if command:
                ctx.guard.grant("cmd", command)
            if path:
                ctx.guard.grant("path", path)
            return "APPROVED by human. Retry the exact same operation now (approval is single-use)."
        return "REJECTED by human. Find another approach that avoids this operation."

    return [prepare_sandbox_copy, make_diff, request_human_approval]


# ---------------------------------------------------------------- test agent
def test_tools(ctx: TaskContext) -> list:
    @tool
    def run_tests(command: str = "") -> str:
        """Run the test suite inside /sandbox/ (default command from config), parse the output, and report.
        A failing run counts as a retry (max 3); a third attempt after 2 failures needs human approval."""
        if ctx.task.retries >= ctx.cfg.max_retries:
            return f"MAX RETRIES ({ctx.cfg.max_retries}) REACHED. Do not run again; report failure to the Coder/Orchestrator."
        if ctx.wm.test_failures >= 2 and not ctx.retry_approved:
            if not ask_human("retry_after_failures", f"{ctx.wm.test_failures} test runs have failed; allow another retry?",
                             json.dumps(ctx.wm.test_results, indent=1)[:3000], "Test Agent"):
                return "Human REJECTED further retries. Stop and report that the task cannot be completed."
            ctx.retry_approved = True
        ctx.advance(TaskState.TESTING)
        res = ctx.shell.execute(command or ctx.cfg.test_command)
        rep = parse_test_output(res["output"] if isinstance(res, dict) else res.output,
                                res["exit_code"] if isinstance(res, dict) else res.exit_code)
        ctx.wm.test_results = rep.to_dict()
        ctx.write_working("test_results.json", json.dumps(rep.to_dict(), indent=1))
        ctx.emit("TestAgent", ("✓ " if rep.passed else "✗ ") + rep.summary().splitlines()[0])
        if rep.passed:
            return rep.summary()
        ctx.wm.test_failures += 1
        ctx.task.retries += 1
        ctx.wm.retry_count = ctx.task.retries
        ctx.advance(TaskState.IMPLEMENTING)           # back to IMPLEMENTING for the retry
        ctx.sync_working_memory()
        return rep.summary() + f"\n(retry {ctx.task.retries}/{ctx.cfg.max_retries})"

    return [run_tests]


# ---------------------------------------------------------------- PR agent
def pr_tools(ctx: TaskContext) -> list:
    def ref() -> str:
        return str(ctx.task.issue_number) if ctx.task.issue_number is not None else ctx.task.id

    @tool
    def create_branch() -> str:
        """Create the working branch codepilot/issue-{number}-{slug} from the default branch."""
        t = ctx.task
        name = f"codepilot/issue-{t.issue_number}-{kebab(t.title)}" if t.issue_number is not None \
            else f"codepilot/task-{t.id}-{kebab(t.title)}"
        name = ctx.gateway.create_branch(name) or name     # may come back as name_v1 if it already existed
        t.branch = name
        return f"Created branch {name}"

    @tool
    def commit_changes(summary: str, what_changed: list[str], why: str) -> str:
        """Commit all sandbox changes in ONE structured commit:
        '<type>(#N): summary' + bullets (what, why) + 'Closes #N'. Needs approval if > 5 files."""
        ch = ctx.changes()
        if not ch:
            return "Nothing to commit: sandbox has no changes vs the repo."
        if len(ch) > ctx.cfg.approval_file_threshold:
            if not ask_human("large_commit", f"Commit touches {len(ch)} files (> {ctx.cfg.approval_file_threshold})",
                             "\n".join(sorted(ch)), "PR Agent"):
                ctx.fail("Human rejected the large commit")
                return "Human REJECTED the commit. Stop."
        t = ctx.task
        prefix = COMMIT_PREFIX.get(t.task_type.value if t.task_type else "", "fix")
        closes = f"- Closes #{t.issue_number}" if t.issue_number is not None else "- Manual task (no linked issue)"
        msg = f"{prefix}(#{ref()}): {summary}\n\n" + "\n".join(f"- {w}" for w in what_changed) + f"\n- {why}\n{closes}"
        sha = ctx.gateway.commit_files(t.branch, ch, msg)
        t.files_modified = sorted(ch)
        return f"Committed {len(ch)} files as {sha[:8]}"

    @tool
    def open_pull_request(approach: str, issue_summary: str = "") -> str:
        """Open the PR to the default branch with title '[CodePilot] <issue title>', structured body, labels
        codepilot-generated + needs-review, and a review request to the issue reporter. HITL-gated for main/master."""
        t = ctx.task
        base = ctx.gateway.default_branch
        if base in ("main", "master"):
            if not ask_human("open_pr_to_default", f"Open PR to {base} ({len(t.files_modified)} files changed)",
                             f"branch: {t.branch}\nfiles: {', '.join(t.files_modified)}\napproach: {approach}", "PR Agent"):
                ctx.fail("Human rejected opening the PR")
                return "Human REJECTED opening the PR. Stop."
        t.approach = approach
        tr = ctx.wm.test_results
        tests = (f"{tr.get('n_passed', 0)} passed, {tr.get('n_failed', 0)} failed, {tr.get('n_errors', 0)} errors"
                 if tr else "no test results recorded")
        link = f"Closes #{t.issue_number} — {t.url}" if t.issue_number is not None else "_Manual task — no linked issue._"
        body = (f"## Issue summary\n{issue_summary or t.body[:600] or t.title}\n\n## Implementation approach\n{approach}\n\n"
                f"## Files changed\n" + "\n".join(f"- `{f}`" for f in t.files_modified) +
                f"\n\n## Test results\n{tests}\n\n## Original issue\n{link}\n\n---\n_Generated by CodePilot "
                f"(skill: {t.skill_name}, retries: {t.retries})_")
        number, url = ctx.gateway.create_pull_request(f"[CodePilot] {t.title}", body, t.branch)
        t.pr_number, t.pr_url = number, url
        ctx.gateway.add_labels(number, ["codepilot-generated", "needs-review"])
        if t.reporter:
            try:
                ctx.gateway.request_review(number, t.reporter)
            except Exception as e:  # reporter may lack access or be the PR author
                ctx.emit("PRAgent", f"review request skipped: {e}")
        if ctx.gateway.is_mergeable(number) is False:        # never auto-resolve conflicts
            ctx.fail(f"Merge conflict on PR #{number} — human intervention required")
            ctx.emit("PRAgent", f"⚠ merge conflict on {url}; NOT resolving automatically")
            return "MERGE CONFLICT. Do not attempt to resolve. Task FAILED; stop."
        ctx.advance(TaskState.PR_OPENED)
        return f"Opened PR #{number}: {url}"

    return [create_branch, commit_changes, open_pull_request]
