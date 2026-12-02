"""Textual TUI (4 fixed panels) + a plain console UI for headless runs."""
from __future__ import annotations

import asyncio
import threading
from typing import Callable, Optional

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, RichLog, Static

from .models import Task

ICON = {"open": "●", "in-progress": "◐", "done": "✓", "failed": "✗", "skipped": "⤼"}
TODO_ICON = {"completed": "✓", "in_progress": "…", "pending": " "}


class PromptScreen(ModalScreen[str]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    CSS = "PromptScreen { align: center middle; } #dialog { width: 80%; height: auto; border: round $accent; padding: 1 2; background: $surface; }"

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("New task — describe what CodePilot should do (Enter = submit, Esc = cancel)")
            yield Input(placeholder="e.g. Add a --verbose flag to the CLI", id="task-input")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss("")


class DetailScreen(ModalScreen[None]):
    BINDINGS = [("escape", "close", "Close")]
    CSS = "DetailScreen { align: center middle; } #detail { width: 90%; height: 80%; border: round $warning; padding: 1 2; background: $surface; overflow-y: auto; }"

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        yield Static(self.text + "\n\n[Esc] close", id="detail", markup=False)

    def action_close(self) -> None:
        self.dismiss(None)


class TextualUI:
    """Thread-safe adapter: agent tools call log()/update_task() from executor threads."""

    def __init__(self, app: "CodePilotApp"):
        self.app = app
        self._thread = threading.get_ident()
        self._pending: Optional[tuple[dict, asyncio.Future]] = None

    def _safe(self, fn: Callable, *a) -> None:
        try:
            if threading.get_ident() == self._thread:
                fn(*a)
            else:
                self.app.call_from_thread(fn, *a)
        except Exception:
            pass

    def log(self, source: str, text: str) -> None:
        self._safe(self.app.write_log, source, text)

    def set_issues(self, rows) -> None:
        self._safe(self.app.render_issues, list(rows))

    def update_task(self, task: Task) -> None:
        self._safe(self.app.render_task, task)

    async def request_approval(self, payload: dict) -> dict:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending = (payload, fut)
        self.app.render_approval(payload)
        try:
            return await fut
        finally:
            self._pending = None
            self.app.render_approval(None)


class CodePilotApp(App):
    CSS = """
    Screen { layout: grid; grid-size: 2 2; grid-columns: 1fr 2fr; grid-rows: 1fr 1fr; }
    .panel { border: round $accent; padding: 0 1; }
    #approval { border: round $warning; }
    """
    BINDINGS = [("i", "new_task", "New task"), ("s", "skip_issue", "Skip issue"), ("q", "quit_app", "Quit"),
                ("l", "toggle_logs", "Logs"), ("a", "approve", "Approve"), ("r", "reject", "Reject"),
                ("v", "inspect", "Inspect")]

    def __init__(self, make_orchestrator):
        super().__init__()
        self.ui = TextualUI(self)
        self.orch = make_orchestrator(self.ui)
        self._rows: list[str] = []

    def compose(self) -> ComposeResult:
        yield DataTable(id="issues", classes="panel", cursor_type="row")
        yield Static("No active task.", id="active", classes="panel")
        yield RichLog(id="logs", classes="panel", wrap=True, markup=False, highlight=False)
        yield Static("No approval pending.", id="approval", classes="panel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#issues").border_title = "GitHub Issues"
        self.query_one("#active").border_title = "Active Task"
        self.query_one("#logs").border_title = "Agent Logs"
        self.query_one("#approval").border_title = "Human Approval"
        t = self.query_one("#issues", DataTable)
        t.add_columns("#", "Title", "Status")
        self.run_worker(self.orch.run(), exclusive=True)

    # ---- renderers (always on the app thread)
    def write_log(self, source: str, text: str) -> None:
        self.query_one("#logs", RichLog).write(f"[{source}] {text}")

    def render_issues(self, rows) -> None:
        t = self.query_one("#issues", DataTable)
        cur = t.cursor_row
        t.clear()
        self._rows = []
        for key, title, status in rows:
            t.add_row(f"#{key}", title[:34], f"{status} {ICON.get(status, '')}")
            self._rows.append(key)
        if self._rows:
            t.move_cursor(row=min(cur, len(self._rows) - 1))

    def render_task(self, task: Task) -> None:
        todos = "\n".join(f"        [{TODO_ICON.get(x.get('status'), ' ')}] {x.get('content', '')}" for x in task.todos)
        retry = f" (retry {task.retries}/3)" if task.retries else ""
        self.query_one("#active", Static).update(
            f"{task.label}: {task.title}\nStatus: {task.state.value}\nAgent: {task.current_agent}{retry}\n"
            f"Skill: {task.skill_name or '—'}\nType: {task.task_type.value if task.task_type else '—'}\n"
            + (f"PR: {task.pr_url}\n" if task.pr_url else "") + ("Todo:\n" + todos if todos else ""))

    def render_approval(self, payload: Optional[dict]) -> None:
        w = self.query_one("#approval", Static)
        if not payload:
            w.update("No approval pending.")
            return
        w.update(f"⚠ {payload.get('agent', '')}: {payload.get('summary')}\n({payload.get('gate', '')})\n\n"
                 f"> [a] approve   [r] reject   [v] inspect")

    # ---- actions
    def action_new_task(self) -> None:
        def done(text: Optional[str]) -> None:
            if text:
                self.orch.submit_manual_task(text)
        self.push_screen(PromptScreen(), done)

    def action_skip_issue(self) -> None:
        t = self.query_one("#issues", DataTable)
        if self._rows and 0 <= t.cursor_row < len(self._rows):
            self.orch.skip(self._rows[t.cursor_row])

    def action_toggle_logs(self) -> None:
        try:
            if self.screen.maximized:
                self.screen.minimize()
            else:
                self.screen.maximize(self.query_one("#logs"))
        except Exception:
            pass

    def _resolve(self, approved: bool) -> None:
        p = self.ui._pending
        if p and not p[1].done():
            p[1].set_result({"approved": approved})

    def action_approve(self) -> None:
        self._resolve(True)

    def action_reject(self) -> None:
        self._resolve(False)

    def action_inspect(self) -> None:
        p = self.ui._pending
        if p:
            self.push_screen(DetailScreen(f"{p[0].get('summary')}\n\n{p[0].get('details', '')}"))

    async def action_quit_app(self) -> None:
        await self.orch.shutdown()
        self.exit()


class ConsoleUI:
    """--headless mode: plain prints and stdin approvals (useful for CI demos and debugging)."""

    def log(self, source: str, text: str) -> None:
        print(f"[{source}] {text}", flush=True)

    def set_issues(self, rows) -> None:
        print("ISSUES: " + " | ".join(f"#{k} {s}" for k, _, s in rows), flush=True)

    def update_task(self, task: Task) -> None:
        pass

    async def request_approval(self, payload: dict) -> dict:
        print(f"\n⚠ APPROVAL NEEDED ({payload.get('gate')}): {payload.get('summary')}\n{payload.get('details', '')[:1500]}")
        ans = await asyncio.to_thread(input, "approve? [y/N] ")
        return {"approved": ans.strip().lower() in ("y", "yes")}
