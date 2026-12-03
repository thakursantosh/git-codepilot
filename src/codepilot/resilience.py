"""Model-call resilience: recover from provider-side tool-call validation errors instead of failing the task.

Some providers (Groq in particular) validate the model's tool call against the tool schema on the SERVER and return
HTTP 400 ``tool_use_failed`` when it does not match (e.g. ``write_file(path=...)`` instead of ``file_path=...``).
That exception would otherwise propagate out of the agent graph and fail the whole task. Here we feed the error
back to the model and retry the same step a few times.
"""
from __future__ import annotations

from typing import Callable

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage

MAX_TOOL_CALL_RETRIES = 3
_MARKERS = ("tool_use_failed", "tool call validation failed", "did not match schema")


def is_tool_call_validation_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(m in text for m in _MARKERS)


def _correction(exc: BaseException) -> HumanMessage:
    return HumanMessage(content=(
        "Your previous tool call was REJECTED by the API before it ran:\n"
        f"{str(exc)[:1200]}\n\n"
        "Call the tool again using EXACTLY the parameter names in its schema (for example "
        "write_file(file_path=..., content=...), read_file(file_path=...), edit_file(file_path=..., old_string=..., "
        "new_string=...)). Remember: /repo/ is read-only; write only under /sandbox/ or /working/."))


class ToolCallValidationRetryMiddleware(AgentMiddleware):
    """Retries a model call when the provider rejects a malformed tool call, telling the model what was wrong."""

    def __init__(self, emit: Callable[[str, str], None] | None = None, agent: str = "Agent",
                 max_retries: int = MAX_TOOL_CALL_RETRIES):
        super().__init__()
        self.emit, self.agent, self.max_retries = emit, agent, max_retries

    @property
    def name(self) -> str:                       # unique per agent so stacking several agents never clashes
        return f"ToolCallValidationRetry[{self.agent}]"

    def _note(self, attempt: int, exc: BaseException) -> None:
        if self.emit:
            self.emit("Resilience", f"{self.agent}: malformed tool call rejected by the API "
                                    f"(retry {attempt}/{self.max_retries}): {str(exc)[:200]}")

    def wrap_model_call(self, request, handler):
        for attempt in range(1, self.max_retries + 1):
            try:
                return handler(request)
            except Exception as exc:
                if not is_tool_call_validation_error(exc):
                    raise
                self._note(attempt, exc)
                request = request.override(messages=[*request.messages, _correction(exc)])
        return handler(request)

    async def awrap_model_call(self, request, handler):
        for attempt in range(1, self.max_retries + 1):
            try:
                return await handler(request)
            except Exception as exc:
                if not is_tool_call_validation_error(exc):
                    raise
                self._note(attempt, exc)
                request = request.override(messages=[*request.messages, _correction(exc)])
        return await handler(request)
