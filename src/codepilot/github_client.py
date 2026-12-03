"""GitHub gateway.

Real implementation = LangChain's GitHubAPIWrapper/GitHubToolkit (branch + PR creation, issue tools) plus the
underlying PyGithub repo handle for what the toolkit does not expose (labels, assignee filtering, single
multi-file commits via the Git Data API, mergeability). MockGitHub lets you run everything offline.
"""
from __future__ import annotations

import re
import time
from typing import Optional

from .config import Config


class GitHubError(Exception):
    pass


def kebab(text: str, max_len: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].strip("-") or "change"


class LangChainGitHub:
    def __init__(self, cfg: Config):
        from langchain_community.utilities.github import GitHubAPIWrapper
        # Reads GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY, GITHUB_REPOSITORY, GITHUB_BRANCH, GITHUB_BASE_BRANCH
        self.wrapper = GitHubAPIWrapper()
        self.repo = self.wrapper.github_repo_instance
        self.default_branch = self.wrapper.github_base_branch or cfg.default_branch

    def toolkit_tools(self, names=("get issues", "get issue")):
        try:
            from langchain_community.agent_toolkits.github.toolkit import GitHubToolkit
            tk = GitHubToolkit.from_github_api_wrapper(self.wrapper)
            tools = [t for t in tk.get_tools() if t.name.lower() in names]
            # Toolkit names contain spaces ("Get Issues"); LLM APIs require ^[a-zA-Z0-9_-]+$
            for t in tools:
                t.name = t.name.lower().replace(" ", "_")
            return tools
        except Exception:
            return []

    def list_candidate_issues(self) -> list[dict]:
        out = []
        for i in self.repo.get_issues(state="open", assignee="none"):
            if i.pull_request is not None:
                continue
            out.append({"number": i.number, "title": i.title, "body": i.body or "", "url": i.html_url,
                        "labels": [l.name for l in i.labels], "reporter": i.user.login if i.user else None})
        return out

    def create_branch(self, name: str) -> str:
        """Create the branch; returns the name actually created (LangChain appends _v1, _v2... if it exists)."""
        res = str(self.wrapper.create_branch(name))
        # Match the success message itself: the branch name (from the issue title) may contain words like "error".
        m = re.match(r"Branch '(.+)' created successfully", res)
        if not m:
            raise GitHubError(res)
        return m.group(1)

    def commit_files(self, branch: str, files: dict[str, Optional[str]], message: str) -> str:
        from github import InputGitTreeElement
        ref = self.repo.get_git_ref(f"heads/{branch}")
        parent = self.repo.get_git_commit(ref.object.sha)
        elems = [InputGitTreeElement(p, "100644", "blob", content=c) if c is not None
                 else InputGitTreeElement(p, "100644", "blob", sha=None) for p, c in files.items()]
        tree = self.repo.create_git_tree(elems, parent.tree)
        commit = self.repo.create_git_commit(message, tree, [parent])
        ref.edit(commit.sha)
        return commit.sha

    def create_pull_request(self, title: str, body: str, head: str) -> tuple[int, str]:
        self.wrapper.active_branch = head
        res = self.wrapper.create_pull_request(f"{title}\n\n{body}")
        m = re.search(r"PR number (\d+)", str(res))
        if not m:
            raise GitHubError(str(res))
        n = int(m.group(1))
        return n, self.repo.get_pull(n).html_url

    def add_labels(self, number: int, labels: list[str]) -> None:
        self.repo.get_issue(number).add_to_labels(*labels)

    def request_review(self, number: int, user: str) -> None:
        self.repo.get_pull(number).create_review_request(reviewers=[user])

    def is_mergeable(self, number: int) -> Optional[bool]:
        for _ in range(6):
            pr = self.repo.get_pull(number)
            if pr.mergeable is not None:
                return pr.mergeable
            time.sleep(2)
        return None

    def is_merged(self, number: int) -> bool:
        return bool(self.repo.get_pull(number).merged)


class MockGitHub:
    """Offline stand-in so the whole pipeline (incl. TUI) can be demoed without credentials."""
    default_branch = "main"

    def __init__(self, cfg: Config):
        self.issues = [
            {"number": 1, "title": "average() crashes on empty list", "labels": ["bug", "ai-assignable"], "reporter": "alice",
             "body": "Calling `average([])` raises ZeroDivisionError. It should return 0.0.", "url": "mock://issues/1"},
            {"number": 2, "title": "Document the retry options", "labels": ["documentation"], "reporter": "bob",
             "body": "The README does not explain the retry options.", "url": "mock://issues/2"},
        ]
        self._next_pr = 100
        self.merge_after = 0

    def toolkit_tools(self, names=()):
        return []

    def list_candidate_issues(self):
        return list(self.issues)

    def create_branch(self, name):
        return name

    def commit_files(self, branch, files, message):
        return "mocksha"

    def create_pull_request(self, title, body, head):
        self._next_pr += 1
        return self._next_pr, f"mock://pull/{self._next_pr}"

    def add_labels(self, number, labels):
        pass

    def request_review(self, number, user):
        pass

    def is_mergeable(self, number):
        return True

    def is_merged(self, number):
        return False


def make_gateway(cfg: Config):
    return MockGitHub(cfg) if cfg.use_mock_github else LangChainGitHub(cfg)
