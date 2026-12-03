"""Provider-side tool-call validation errors (Groq 400 tool_use_failed) are retried, not fatal."""
import asyncio

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src.codepilot.resilience import ToolCallValidationRetryMiddleware, is_tool_call_validation_error

GROQ_ERR = ("Error code: 400 - {'error': {'message': \"Tool call validation failed: tool call validation failed: "
            "parameters for tool write_file did not match schema: errors: [missing properties: 'file_path']\", "
            "'type': 'invalid_request_error', 'code': 'tool_use_failed'}}")


class FlakyModel(BaseChatModel):
    """Raises the Groq-style validation error `failures` times, then answers."""
    failures: int = 1
    calls: int = 0
    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "flaky"

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        self.calls += 1
        self.seen.append(list(messages))
        if self.calls <= self.failures:
            raise RuntimeError(GROQ_ERR)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])


def test_detects_validation_errors():
    assert is_tool_call_validation_error(RuntimeError(GROQ_ERR))
    assert not is_tool_call_validation_error(RuntimeError("Error code: 429 - rate limit"))


@pytest.mark.parametrize("use_async", [False, True])
def test_agent_recovers_from_rejected_tool_call(use_async):
    model, logs = FlakyModel(failures=2, seen=[]), []
    agent = create_agent(model, tools=[], middleware=[ToolCallValidationRetryMiddleware(lambda s, t: logs.append(t), "Coder")])
    inp = {"messages": [HumanMessage("hi")]}
    out = asyncio.run(agent.ainvoke(inp)) if use_async else agent.invoke(inp)
    assert out["messages"][-1].content == "done"
    assert model.calls == 3 and len(logs) == 2
    assert "REJECTED" in model.seen[-1][-1].content and "file_path" in model.seen[-1][-1].content


def test_gives_up_after_max_retries():
    model = FlakyModel(failures=5, seen=[])
    agent = create_agent(model, tools=[], middleware=[ToolCallValidationRetryMiddleware(None, "Coder", max_retries=2)])
    with pytest.raises(RuntimeError):            # gives up after max_retries (+1 final attempt)
        agent.invoke({"messages": [HumanMessage("hi")]})
    assert model.calls == 3
