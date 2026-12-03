"""Scripted stand-in for the LLM (--mock-llm): runs the whole agent pipeline with zero tokens and no rate limits.

It exercises the plumbing (state machine, tools, guardrails, sandbox, HITL, TUI, GitHub gateway) — NOT the AI's
reasoning. Every agent follows a fixed script, and the "code change" is a canned marker file in the sandbox.

How it works: all agents share one model instance, so each call works out which agent is asking (from the
"You are the ..." line in its system prompt) and how many tool calls that agent has already made in this
conversation, then returns the next scripted tool call. Plain prompts with no system message (the triage
classifier) get a fixed task-type label.
"""
from __future__ import annotations

import uuid
from typing import Any, Callable, Optional

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

MOCK_FILE = "/sandbox/CODEPILOT_MOCK_CHANGE.md"
CLASSIFY_LABEL = "bug_fix"

# system-prompt marker -> agent key (see prompts.py). First match wins: the more specific
# "no explorer" orchestrator marker must come before the generic orchestrator one.
AGENT_MARKERS = {
    "Repo exploration is already done": "orchestrator_direct",
    "You are the CodePilot Orchestrator": "orchestrator",
    "You are the Repo Explorer": "explorer",
    "You are the Coder": "coder",
    "You are the Test Agent": "tester",
    "You are the PR Agent": "pr",
}

Step = Callable[[list[BaseMessage]], tuple[str, dict]]   # messages -> (tool name, args)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict)) if isinstance(content, list) else str(content)


def _tool_results(messages: list[BaseMessage]) -> list[str]:
    return [_text(m.content) for m in messages if isinstance(m, ToolMessage)]


def _last_result(messages: list[BaseMessage]) -> str:
    res = _tool_results(messages)
    return res[-1] if res else ""


def _tests_passed(messages: list[BaseMessage]) -> bool:
    return any("PASSED:" in r for r in _tool_results(messages))


def _fixed(name: str, **args) -> Step:
    return lambda _msgs: (name, args)


def _orchestrator_gate(messages: list[BaseMessage]) -> tuple[str, dict]:
    if _tests_passed(messages):
        return "task", {"subagent_type": "pr-agent",
                        "description": "Tests passed. Create the branch, commit the sandbox changes and open the PR."}
    return "fail_task", {"reason": "[mock-llm] tests did not pass; not opening a PR"}


SCRIPTS: dict[str, list[Step]] = {
    "orchestrator": [
        _fixed("get_working_memory"),
        _fixed("task", subagent_type="repo-explorer",
               description="Build the Repo Map and find the files relevant to the task in /working/memory.json."),
        _fixed("task", subagent_type="coder",
               description="Implement the change using /working/relevant_files.json and verify it with the test-agent."),
        _fixed("read_file", file_path="/working/proposed_diff.txt"),
        _orchestrator_gate,
    ],
    "orchestrator_direct": [            # Config.use_explorer_agent=False: exploration already done
        _fixed("get_working_memory"),
        _fixed("task", subagent_type="coder",
               description="Implement the change using /working/relevant_files.json and verify it with the test-agent."),
        _fixed("read_file", file_path="/working/proposed_diff.txt"),
        _orchestrator_gate,
    ],
    "explorer": [
        _fixed("build_repo_map"),
        _fixed("find_relevant_files"),
    ],
    "coder": [
        _fixed("prepare_sandbox_copy"),
        _fixed("write_file", file_path=MOCK_FILE,
               content="# CodePilot mock change\n\nWritten by the scripted --mock-llm model to exercise the pipeline.\n"),
        _fixed("task", subagent_type="test-agent", description="Run the test suite in /sandbox/ and report the result."),
        _fixed("make_diff"),
    ],
    "tester": [
        _fixed("run_tests"),
    ],
    "pr": [
        _fixed("create_branch"),
        _fixed("commit_changes", summary="add CodePilot mock change marker",
               what_changed=[f"Add {MOCK_FILE.removeprefix('/sandbox/')} (scripted --mock-llm change)"],
               why="Exercise the CodePilot pipeline end to end without calling an LLM"),
        _fixed("open_pull_request", approach="Scripted --mock-llm run: no real implementation was attempted.",
               issue_summary="Mock run of the CodePilot pipeline."),
    ],
}


def _final_answer(agent: str, messages: list[BaseMessage]) -> str:
    last = _last_result(messages)
    if agent == "tester":
        return last.splitlines()[0] if last else "No test result."          # e.g. "PASSED: 4 passed, ..."
    if agent == "coder":
        report = next((r for r in reversed(_tool_results(messages)) if "PASSED:" in r or "FAILED:" in r), "no test report")
        return f"[mock-llm] Wrote {MOCK_FILE}. Test report: {report.splitlines()[0]}"
    return f"[mock-llm] {agent} done. {last[:300]}"


def _which_agent(messages: list[BaseMessage]) -> Optional[str]:
    system = "\n".join(_text(m.content) for m in messages if isinstance(m, SystemMessage))
    for marker, agent in AGENT_MARKERS.items():
        if marker in system:
            return agent
    return None


class MockToolCallingModel(BaseChatModel):
    """Deterministic, tool-calling fake chat model. See module docstring."""

    @property
    def _llm_type(self) -> str:
        return "codepilot-mock"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "MockToolCallingModel":
        return self                     # scripts already know the tool names

    def _generate(self, messages: list[BaseMessage], stop: Optional[list[str]] = None,
                  run_manager: Any = None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.next_message(messages))])

    @staticmethod
    def next_message(messages: list[BaseMessage]) -> AIMessage:
        agent = _which_agent(messages)
        if agent is None:               # triage classifier: plain prompt, label only
            return AIMessage(content=CLASSIFY_LABEL)
        script = SCRIPTS[agent]
        step = sum(1 for m in messages if isinstance(m, AIMessage) and m.tool_calls)
        if step >= len(script):
            return AIMessage(content=_final_answer(agent, messages))
        name, args = script[step](messages)
        call = {"name": name, "args": args, "id": f"mock_{uuid.uuid4().hex[:12]}", "type": "tool_call"}
        return AIMessage(content="", tool_calls=[call])
