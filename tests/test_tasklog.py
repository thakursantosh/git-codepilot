import logging

from src.codepilot.tasklog import DETAIL_LIMIT, TaskLog


def test_task_log_captures_ui_details_and_client_logs(tmp_path):
    before = logging.getLogger("httpx").level
    log = TaskLog(tmp_path, "abc123", {"task": "Issue #1: demo", "model": "groq:x"})
    log.write("Coder", "line one\nline two")
    log.detail("Coder", "tool result read_file", "x" * (DETAIL_LIMIT + 10))
    logging.getLogger("httpx").info('HTTP Request: POST https://api.groq.com/... "HTTP/1.1 429 Too Many Requests"')
    logging.getLogger("groq").info("Retrying request to /openai/v1/chat/completions in 41.0 seconds")
    log.close()
    log.write("Coder", "after close is ignored")

    text = log.path.read_text(encoding="utf-8")
    assert log.path.name.endswith("-abc123.log")
    assert "task: Issue #1: demo" in text and "[Coder] line one" in text and "line two" in text
    assert "429 Too Many Requests" in text and "Retrying request" in text
    assert "10 more chars truncated" in text and "after close" not in text
    assert logging.getLogger("httpx").level == before
    assert not any(type(h).__name__ == "_Handler" for h in logging.getLogger("httpx").handlers)
