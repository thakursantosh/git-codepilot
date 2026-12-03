"""Orchestrator: polling loop, triage/classification, per-task agent graph, streaming, HITL, memory."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import traceback
from typing import Any, Optional, Protocol

from . import prompts
from . import repo_map as rm
from .config import Config
from .github_client import make_gateway
from .memory import EpisodicMemory, PendingLessons, SemanticMemory
from .models import TERMINAL, Task, TaskState, TaskType, WorkingMemory
from langchain.agents.middleware import TodoListMiddleware
from .resilience import ToolCallValidationRetryMiddleware
from .skills import SkillRegistry
from .tasklog import TaskLog
from .tools import (TaskContext, build_repo_map_for_task, coder_tools, explorer_tools, find_relevant_files_for_task,
                    orchestrator_tools, pr_tools, test_tools)

MAX_NUDGES = 3
NUDGE = ("You stopped before the task is finished (current state: {state}). Do not ask questions or summarise. "
         "Continue the procedure now by calling tools: write_todos if not done, then delegate with the `task` tool in "
         "order: {order}. The task is only complete after pr-agent opens the pull request. "
         "If it cannot be completed, call fail_task(reason).")

AGENT_NAMES = {"repo-explorer": "Repo Explorer", "coder": "Coder", "test-agent": "Test Agent", "pr-agent": "PR Agent"}


class UI(Protocol):
    def log(self, source: str, text: str) -> None: ...
    def set_issues(self, rows: list[tuple[str, str, str]]) -> None: ...
    def update_task(self, task: Task) -> None: ...
    async def request_approval(self, payload: dict) -> dict: ...


class SkipRequested(Exception):
    pass


class _TeeUI:
    """Forwards everything to the real UI; log lines are also written to the current task's log file."""

    def __init__(self, ui: UI):
        self._ui, self.task_log = ui, None

    def log(self, source: str, text: str) -> None:
        if self.task_log:
            self.task_log.write(source, text)
        self._ui.log(source, text)

    def __getattr__(self, name):
        return getattr(self._ui, name)


def heuristic_type(title: str, body: str, labels: list[str]) -> TaskType:
    text = f"{title} {body}".lower()
    ls = " ".join(labels).lower()
    if "depend" in ls or any(k in text for k in ("bump ", "upgrade ", "dependabot", "update dependency")):
        return TaskType.DEPENDENCY_UPDATE
    if "doc" in ls or any(k in text for k in ("readme", "documentation", "docstring", "typo in doc")):
        return TaskType.DOCUMENTATION
    if "config" in ls or any(k in text for k in ("config", "timeout setting", "ci ", "workflow yaml", "env var")):
        return TaskType.CONFIG_CHANGE
    if "bug" in ls or any(k in text for k in ("crash", "error", "exception", "fails", "broken", "traceback", "regression")):
        return TaskType.BUG_FIX
    if "enhancement" in ls or "feature" in ls or any(k in text for k in ("add ", "support ", "implement ", "feature")):
        return TaskType.FEATURE_ADDITION
    return TaskType.BUG_FIX


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


class Orchestrator:
    def __init__(self, cfg: Config, ui: UI, gateway=None):
        self.cfg, self.ui = cfg, _TeeUI(ui)
        self.gateway = gateway or make_gateway(cfg)
        self.skills = SkillRegistry()
        self.episodic = EpisodicMemory(cfg.data_dir, cfg.repo_slug)
        self.semantic = SemanticMemory(cfg.data_dir)
        self.pending = PendingLessons(cfg.data_dir)
        self.queue: asyncio.Queue[Task] = asyncio.Queue()
        self.status: dict[str, tuple[str, str]] = {}          # key -> (title, status)
        self.in_progress: set[str] = set()                    # working-memory: issues being processed
        self.skipped: set[str] = set()
        self.queued: set[str] = set()
        self.failed_recent = self.episodic.recently_failed_ids(3)
        self._model = None
        self._runners: list[asyncio.Task] = []
        self._cancel: Optional[asyncio.Event] = None
        self._current: Optional[Task] = None
        self._poll_now: Optional[asyncio.Event] = None

    # ------------------------------------------------------------------ public API
    async def run(self) -> None:
        self._cancel, self._poll_now = asyncio.Event(), asyncio.Event()
        self.ui.log("Orchestrator", f"Session {self.episodic.session_id} started. "
                                    f"Last 3 sessions failed issues (will not retry): {sorted(self.failed_recent) or 'none'}")
        self.ui.log("Orchestrator", f"Auto-summarisation of old turns: {'ON (deepagents default)' if self.cfg.summarization else 'OFF'}")
        if self.cfg.use_mock_llm:
            self.ui.log("Orchestrator", "MOCK LLM: agents follow a fixed script and commit a canned marker file "
                                        "(no tokens used)."
                        + ("" if self.cfg.use_mock_github else " ⚠ Real GitHub is ON: this creates a real branch, "
                           "commit and PR. Add --mock-github to stay offline."))
        self._runners = [asyncio.create_task(self._poller()), asyncio.create_task(self._worker())]
        await asyncio.gather(*self._runners, return_exceptions=True)

    def submit_manual_task(self, text: str) -> None:
        t = Task(title=text.strip().splitlines()[0][:80], body=text.strip(), source="manual")
        self.status[t.key] = (t.title, "open")
        self.queued.add(t.key)
        self.queue.put_nowait(t)
        self._push_issues()
        self.ui.log("Orchestrator", f"Manual task queued: {t.title}")

    def skip(self, key: str) -> None:
        self.skipped.add(key)
        if self._current and self._current.key == key and self._cancel:
            self._cancel.set()
        elif key in self.status:
            self.status[key] = (self.status[key][0], "skipped")
        self._push_issues()

    def poll_now(self) -> None:
        if self._poll_now:
            self._poll_now.set()

    async def shutdown(self) -> None:
        for r in self._runners:
            r.cancel()
        await asyncio.gather(*self._runners, return_exceptions=True)
        s = self.episodic.end_session()
        self.ui.log("Orchestrator", f"Session summary saved: {s['totals']}")

    # ------------------------------------------------------------------ polling
    def _push_issues(self) -> None:
        rows = [(k, t, s) for k, (t, s) in self.status.items()]
        self.ui.set_issues(rows)

    async def _poller(self) -> None:
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.ui.log("Orchestrator", f"poll error: {type(e).__name__}: {e}")
            try:
                await asyncio.wait_for(self._poll_now.wait(), timeout=self.cfg.poll_interval_minutes * 60)
            except asyncio.TimeoutError:
                pass
            self._poll_now.clear()

    async def _poll_once(self) -> None:
        self.ui.log("Orchestrator", "Polling GitHub for open, unassigned issues…")
        issues = await asyncio.to_thread(self.gateway.list_candidate_issues)
        m = await asyncio.to_thread(rm.load_or_build, self.cfg.repo_path, self.cfg.repo_map_budget, self.cfg.data_dir / "cache")
        for it in issues:
            key = str(it["number"])
            if key in self.in_progress or key in self.queued or key in self.skipped or key in self.status \
                    and self.status[key][1] in ("done", "failed", "skipped"):
                continue
            if it["number"] in self.failed_recent:
                self.status[key] = (it["title"], "failed")
                continue
            labelled = self.cfg.assignable_label in it["labels"]
            score = rm.score_complexity(it["title"], it["body"], m.entries)
            if not labelled and score > self.cfg.complexity_threshold:
                self.ui.log("Orchestrator", f"#{key} skipped: complexity {score} > {self.cfg.complexity_threshold}")
                continue
            task = Task(title=it["title"], body=it["body"], issue_number=it["number"], labels=it["labels"],
                        reporter=it.get("reporter"), url=it.get("url", ""))
            self.status[key] = (task.title, "open")
            self.queued.add(key)
            await self.queue.put(task)
            self.ui.log("Orchestrator", f"#{key} queued ({'labelled' if labelled else f'complexity {score}'})")
        await asyncio.to_thread(self._harvest_lessons)
        self._push_issues()

    def _harvest_lessons(self) -> None:
        """Semantic memory: lessons are extracted only from PRs that were actually merged."""
        try:
            for it in self.pending.pop_where(self.gateway.is_merged):
                self.semantic.add_lesson(self.cfg.repo_slug, it["task_type"], f"{it['title']}\n{it['body']}",
                                         it["files"], it["approach"])
                self.ui.log("Memory", f"Lesson stored from merged PR #{it['pr_number']}")
        except Exception as e:
            self.ui.log("Memory", f"lesson harvesting skipped: {e}")

    async def _worker(self) -> None:
        while True:
            task = await self.queue.get()
            self.queued.discard(task.key)
            if task.key in self.skipped:
                continue
            await self._process(task)

    # ------------------------------------------------------------------ one task
    def _get_model(self):
        if self._model is None and self.cfg.use_mock_llm:
            from .mock_llm import MockToolCallingModel
            self._model = MockToolCallingModel()
        if self._model is None:
            from langchain.chat_models import init_chat_model
            self._model = init_chat_model(self.cfg.model, max_retries=10)
        return self._model

    async def classify(self, task: Task) -> TaskType:
        # I have commented out the following code in order to save tokens.
        # The heuristic is good enough for now, and the LLM classification is not critical.
        
        # prompt = ("Classify this software task as exactly one of: bug_fix, feature_addition, dependency_update, "
        #           "documentation, config_change. Reply with the label only.\n\n"
        #           f"Title: {task.title}\nLabels: {task.labels}\nBody: {task.body[:1500]}")
        # try:
        #     out = _text((await self._get_model().ainvoke(prompt)).content).strip().lower()
        #     for t in TaskType:
        #         if t.value in out:
        #             return t
        # except Exception as e:
        #     self.ui.log("Orchestrator", f"LLM classification unavailable ({type(e).__name__}); using heuristic")
        return heuristic_type(task.title, task.body, task.labels)

    async def _process(self, task: Task) -> None:
        from deepagents import create_deep_agent   # imported lazily so unit tests need no deepagents
        from langgraph.checkpoint.memory import MemorySaver

        self._current = task
        self._cancel.clear()
        self.in_progress.add(task.key)
        self.status[task.key] = (task.title, "in-progress")
        self._push_issues()
        wm = WorkingMemory(issue={"number": task.issue_number, "title": task.title, "body": task.body,
                                  "labels": task.labels, "reporter": task.reporter, "url": task.url})
        workspace = self.cfg.data_dir / "work" / task.id
        tlog = TaskLog(self.cfg.data_dir / "logs", task.id, {
            "task": f"{task.label}: {task.title}", "task_id": task.id, "source": task.source,
            "issue_url": task.url or "-", "model": "mock-llm" if self.cfg.use_mock_llm else self.cfg.model,
            "repo": self.cfg.repo_path, "explorer_agent": self.cfg.use_explorer_agent,
            "started": time.strftime("%Y-%m-%d %H:%M:%S"), "body": task.body[:3000]})
        self.ui.task_log = tlog
        self.ui.log("Orchestrator", f"{task.label} log file: {tlog.path}")
        ctx = TaskContext(self.cfg, task, wm, workspace, self.gateway,
                          emit=lambda s, t: self.ui.log(s, t), notify=self.ui.update_task)
        try:
            # ---- triage: classify -> skill -> lessons -> retrieval strategy
            task.task_type = await self.classify(task)
            skill = self.skills.for_task_type(task.task_type)
            task.skill_name = skill.name
            entries = (await asyncio.to_thread(rm.load_or_build, self.cfg.repo_path, self.cfg.repo_map_budget,
                                               self.cfg.data_dir / "cache")).entries
            ctx.entries = entries
            wm.retrieval_strategy = rm.choose_strategy(entries, ctx.query_text())
            wm.lessons = await asyncio.to_thread(self.semantic.similar, self.cfg.repo_slug, task.task_type.value,
                                                 ctx.query_text(), 3)
            ctx.sync_working_memory()
            self.ui.update_task(task)
            self.ui.log("Orchestrator", f"{task.label} TRIAGED as {task.task_type.value} → skill {skill.name}; "
                                        f"retrieval={wm.retrieval_strategy}; {len(wm.lessons)} similar lessons")

            if self.cfg.use_explorer_agent:
                explore_note = "Exploration: delegate to repo-explorer first.\n"
            else:
                # Deterministic exploration (no LLM): cached Repo Map + keyword/ChromaDB retrieval.
                m = await asyncio.to_thread(build_repo_map_for_task, ctx)
                res = await asyncio.to_thread(find_relevant_files_for_task, ctx)
                self.ui.log("Orchestrator", f"Repo Map {m.tokens} tokens ({m.source}); "
                                            f"{len(res)} relevant files ({wm.retrieval_strategy}) — explorer agent skipped")
                explore_note = ("Exploration done: /repo_map.md and /working/relevant_files.json are ready. "
                                + ("" if res else "No existing files matched; if the task creates something new, "
                                                  "the coder should pick a location following /repo_map.md. ")
                                + "Start with the coder.\n")

            agent = self._build_agent(ctx, skill, create_deep_agent, MemorySaver())
            brief = (f"New task for you ({task.label}: {task.title}).\n"
                     f"Type: {task.task_type.value}. Skill (already loaded into the coder): {skill.name}.\n"
                     f"Retrieval strategy chosen: {wm.retrieval_strategy}. Max retries: {self.cfg.max_retries}.\n"
                     + explore_note +
                     f"Working memory: /working/memory.json. Issue text:\n---\n{task.body[:3000] or task.title}\n---\n"
                     f"Begin: get_working_memory, write_todos, then delegate.")
            self._detail("Orchestrator", "brief", brief)
            await self._drive(agent, ctx, {"messages": [{"role": "user", "content": brief}]}, task.id)
        except SkipRequested:
            ctx.fail("skipped by user")
        except asyncio.CancelledError:
            ctx.fail("cancelled (shutdown)")
            raise
        except Exception as e:
            tlog.write("Traceback", traceback.format_exc())
            ctx.fail(f"{type(e).__name__}: {e}")
        finally:
            try:
                await self._finish(ctx)
            finally:
                tlog.write("Orchestrator", f"final state={task.state.value} error={task.error or '-'} "
                                             f"files={task.files_modified} pr={task.pr_url or '-'}")
                self.ui.task_log = None
                tlog.close()

    def _build_agent(self, ctx: TaskContext, skill, create_deep_agent, checkpointer):
        model = self._get_model()

        def retry_mw(agent: str):   # recover from provider-rejected (malformed) tool calls instead of failing
            return ToolCallValidationRetryMiddleware(ctx.emit, agent)

        tester = create_deep_agent(model=model, tools=test_tools(ctx), system_prompt=prompts.TESTER,
                                   backend=ctx.backend("tester"), name="test-agent",
                                   middleware=[retry_mw("Test Agent")])
        lessons = "\n".join(f"- Past issue: {l['issue'][:150]} | files: {l['files']} | approach that worked: {l['approach'][:300]}"
                            for l in ctx.wm.lessons) or "- (none yet)"
        coder_prompt = prompts.CODER + skill.to_prompt() + "\n\n## Lessons from similar past tasks\n" + lessons
        coder = create_deep_agent(
            model=model, tools=coder_tools(ctx), system_prompt=coder_prompt, backend=ctx.backend("coder"), name="coder",
            middleware=[TodoListMiddleware(), retry_mw("Coder")],
            subagents=[{"name": "test-agent", "description": "Writes tests, runs the suite in the sandbox, reports failures.",
                        "runnable": tester}])
        pr = create_deep_agent(model=model, tools=pr_tools(ctx), system_prompt=prompts.PR,
                               backend=ctx.backend("pr"), name="pr-agent", middleware=[retry_mw("PR Agent")])
        subs = [
            {"name": "coder", "description": "Implements the change in the sandbox, verifies with the test-agent.", "runnable": coder},
            {"name": "pr-agent", "description": "Creates branch, commit and pull request once tests pass.", "runnable": pr},
        ]
        system_prompt = prompts.ORCHESTRATOR_NO_EXPLORER
        if self.cfg.use_explorer_agent:
            explorer = create_deep_agent(model=model, tools=explorer_tools(ctx), system_prompt=prompts.EXPLORER,
                                         backend=ctx.backend("explorer"), name="repo-explorer",
                                         middleware=[retry_mw("Repo Explorer")])
            subs.insert(0, {"name": "repo-explorer", "description": "Maps the repo and finds relevant files for a task.",
                            "runnable": explorer})
            system_prompt = prompts.ORCHESTRATOR
        return create_deep_agent(model=model, tools=orchestrator_tools(ctx), system_prompt=system_prompt,
                                 subagents=subs, backend=ctx.backend("orchestrator"), checkpointer=checkpointer,
                                 middleware=[TodoListMiddleware(), retry_mw("Orchestrator")],
                                 store=self.episodic.store, name="orchestrator")

    # ------------------------------------------------------------------ streaming + HITL loop
    async def _drive(self, agent, ctx: TaskContext, first_input, thread_id: str) -> None:
        from langgraph.types import Command
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 250}
        stack = ["Orchestrator"]
        inp: Any = first_input
        nudges = 0
        while True:
            pending: dict[str, Any] = {}
            async for _ns, chunk in agent.astream(inp, config, stream_mode="updates", subgraphs=True):
                if self._cancel.is_set():
                    raise SkipRequested()
                if not isinstance(chunk, dict):
                    continue
                if "__interrupt__" in chunk:
                    for it in chunk["__interrupt__"]:
                        pending[getattr(it, "id", None) or str(len(pending))] = it
                    continue
                self._log_chunk(ctx, chunk, stack)
            if not pending:
                # The agent stopped talking. If the task has not reached PR_OPENED (or a terminal state), weaker
                # models have simply quit early: nudge them to continue, a bounded number of times.
                if ctx.task.state in (TaskState.PR_OPENED, TaskState.DONE, TaskState.FAILED) or nudges >= MAX_NUDGES:
                    return
                nudges += 1
                self.ui.log("Orchestrator", f"Agent stopped at {ctx.task.state.value} without finishing; "
                                            f"nudging it to continue ({nudges}/{MAX_NUDGES})")
                order = ("repo-explorer -> coder -> pr-agent" if self.cfg.use_explorer_agent
                         else "coder -> pr-agent")
                inp = {"messages": [{"role": "user", "content": NUDGE.format(state=ctx.task.state.value, order=order)}]}
                continue
            resumes = {}
            for iid, it in pending.items():
                payload = dict(it.value) if isinstance(it.value, dict) else {"summary": str(it.value)}
                payload["agent"] = payload.get("agent") or ctx.task.current_agent
                self.ui.log("HITL", f"⚠ approval needed: {payload.get('summary')}")
                resumes[iid] = await self.ui.request_approval(payload)
                self.ui.log("HITL", "approved ✓" if resumes[iid].get("approved") else "rejected ✗")
            inp = Command(resume=next(iter(resumes.values())) if len(resumes) == 1 else resumes)

    def _detail(self, source: str, label: str, text: str) -> None:
        if self.ui.task_log:                      # file only: full content for post-mortems
            self.ui.task_log.detail(source, label, text)

    def _log_chunk(self, ctx: TaskContext, chunk: dict, stack: list[str]) -> None:
        for _node, update in chunk.items():
            msgs = update.get("messages") if isinstance(update, dict) else None
            if not isinstance(msgs, list):
                continue
            for m in msgs:
                kind = getattr(m, "type", "")
                src = stack[-1]
                if kind == "ai":
                    txt = _text(m.content).strip()
                    if txt:
                        self.ui.log(src, txt[:600])
                        if len(txt) > 600:
                            self._detail(src, "full message", txt)
                    for tc in getattr(m, "tool_calls", []) or []:
                        name, args = tc.get("name"), tc.get("args", {})
                        self._detail(src, f"tool call {name}", json.dumps(args, default=str, indent=1))
                        if name == "task":
                            desc = str(args.get("description", ""))
                            if "```" in desc or len(desc) > 2500:
                                self.ui.log("Context", "⚠ delegation prompt looks like it contains raw file content/code")
                            who = AGENT_NAMES.get(args.get("subagent_type", ""), args.get("subagent_type", "subagent"))
                            self.ui.log(src, f"Spawning {who}…")
                            stack.append(who)
                            ctx.task.current_agent = who
                            self.ui.update_task(ctx.task)
                        elif name == "write_todos":
                            ctx.task.todos = args.get("todos", [])
                            self.ui.update_task(ctx.task)
                        else:
                            self.ui.log(src, f"→ {name}({json.dumps(args, default=str)[:140]})")
                elif kind == "tool":
                    self._detail(stack[-1], f"tool result {getattr(m, 'name', '')}", _text(m.content))
                    if getattr(m, "name", "") == "task":
                        if len(stack) > 1:
                            stack.pop()
                        ctx.task.current_agent = stack[-1]
                        self.ui.update_task(ctx.task)
                    else:
                        self.ui.log(stack[-1], f"← {_text(m.content).strip()[:160]}")

    # ------------------------------------------------------------------ wrap-up
    async def _finish(self, ctx: TaskContext) -> None:
        t = ctx.task
        if t.state == TaskState.PR_OPENED:
            ctx.advance(TaskState.DONE)
        elif t.state not in TERMINAL:
            ctx.fail("Agent finished without opening a PR")
        self.in_progress.discard(t.key)
        self.status[t.key] = (t.title, "done" if t.state == TaskState.DONE else
                              "skipped" if t.error == "skipped by user" else "failed")
        self.episodic.record_task(t)
        if t.state == TaskState.DONE and t.pr_number:
            self.pending.add({"pr_number": t.pr_number, "title": t.title, "body": t.body[:800],
                              "task_type": t.task_type.value, "files": t.files_modified, "approach": t.approach})
        self.ui.log("Orchestrator", f"{t.label} {t.state.value} in {t.duration:.0f}s" + (f" — {t.pr_url}" if t.pr_url else ""))
        self.ui.update_task(t)
        self._push_issues()
        ctx.wm.clear()                                     # working memory cleared on DONE/FAILED
        if t.state == TaskState.DONE:
            shutil.rmtree(ctx.workspace, ignore_errors=True)   # keep failed workspaces for post-mortem
        self._current = None
