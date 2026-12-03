"""Central configuration. Every knob in the assignment is configurable here or via env vars."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    repo_path: Path = Path(".")                 # local clone of the target repository
    github_repository: str = ""                 # "owner/name"
    default_branch: str = "main"
    model: str = "openai:gpt-oss-120b"           # any langchain init_chat_model string
    poll_interval_minutes: float = 5.0          # N minutes between GitHub polls
    assignable_label: str = "ai-assignable"
    complexity_threshold: int = 6               # unlabelled issues scoring above this are skipped
    repo_map_budget: int = 4000                 # tokens
    top_k: int = 10                             # relevant files returned by the explorer
    max_retries: int = 3                        # coder <-> test-agent retry cap
    approval_file_threshold: int = 5            # commits touching MORE files than this need approval
    test_command: str = "python -m pytest -x -q"
    data_dir: Path = Path(".codepilot")         # caches, chroma db, session logs, task workspaces
    use_mock_github: bool = False
    use_mock_llm: bool = False                  # scripted fake model: tests the plumbing with zero tokens
    summarization: bool = True                  # deepagents auto-summarisation (on by default)
    use_explorer_agent: bool = False            # True: LLM repo-explorer subagent; False: orchestrator runs the
                                                # (deterministic) Repo Map + retrieval itself, saving LLM calls

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(
            repo_path=Path(e("CODEPILOT_REPO_PATH", ".")).expanduser().resolve(),
            github_repository=e("GITHUB_REPOSITORY", ""),
            default_branch=e("GITHUB_BASE_BRANCH", "main"),
            model=e("CODEPILOT_MODEL", cls.model),
            poll_interval_minutes=float(e("CODEPILOT_POLL_MINUTES", "5")),
            assignable_label=e("CODEPILOT_LABEL", "ai-assignable"),
            complexity_threshold=int(e("CODEPILOT_COMPLEXITY_THRESHOLD", "6")),
            repo_map_budget=int(e("CODEPILOT_REPO_MAP_TOKENS", "4000")),
            top_k=int(e("CODEPILOT_TOP_K", "10")),
            test_command=e("CODEPILOT_TEST_COMMAND", "python -m pytest -x -q"),
            data_dir=Path(e("CODEPILOT_DATA_DIR", ".codepilot")).expanduser().resolve(),
            use_mock_github=e("CODEPILOT_MOCK_GITHUB", "0") == "1",
            use_mock_llm=e("CODEPILOT_MOCK_LLM", "0") == "1",
            use_explorer_agent=e("CODEPILOT_USE_EXPLORER_AGENT", "0") == "1",
        )

    @property
    def repo_slug(self) -> str:
        return (self.github_repository or self.repo_path.name).replace("/", "__")
