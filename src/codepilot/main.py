"""CodePilot entry point:  python -m codepilot.main --repo /path/to/clone [--mock-github] [--mock-llm] [--headless]"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from .config import Config
from .skills import SkillRegistry


def main() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    ap = argparse.ArgumentParser(prog="codepilot")
    ap.add_argument("--repo", help="path to a local clone of the target repository")
    ap.add_argument("--mock-github", action="store_true", help="offline demo issues instead of the real GitHub API")
    ap.add_argument("--mock-llm", action="store_true",
                    help="scripted fake model instead of a real LLM (tests the pipeline, no tokens used)")
    ap.add_argument("--headless", action="store_true", help="no TUI; log to stdout, approve on stdin")
    ap.add_argument("--poll-minutes", type=float)
    ap.add_argument("--model")
    ap.add_argument("--export-skills", metavar="DIR", help="write SKILL.md files for the 5 skills and exit")
    a = ap.parse_args()

    if a.export_skills:
        print("\n".join(SkillRegistry().export(a.export_skills)))
        return
    cfg = Config.from_env()
    if a.repo:
        cfg.repo_path = Path(a.repo).expanduser().resolve()
    cfg.use_mock_github = cfg.use_mock_github or a.mock_github
    cfg.use_mock_llm = cfg.use_mock_llm or a.mock_llm
    if a.poll_minutes:
        cfg.poll_interval_minutes = a.poll_minutes
    if a.model:
        cfg.model = a.model
    cfg.data_dir.mkdir(parents=True, exist_ok=True)

    from .orchestrator import Orchestrator
    if a.headless:
        from .tui import ConsoleUI
        async def go():
            orch = Orchestrator(cfg, ConsoleUI())
            try:
                await orch.run()
            finally:
                await orch.shutdown()
        try:
            asyncio.run(go())
        except KeyboardInterrupt:
            pass
    else:
        from .tui import CodePilotApp
        CodePilotApp(lambda ui: Orchestrator(cfg, ui)).run()


if __name__ == "__main__":
    main()
