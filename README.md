# CodePilot — multi-agent coding platform (DeepAgents + Textual)

CodePilot polls a GitHub repo for open, unassigned issues (or takes tasks typed into the TUI), classifies them,
explores the codebase, implements a fix in a sandbox, runs tests, and opens a PR — asking a human before anything risky.

## Architecture

[Architecture diagram](docs/architecture.png)

## Setup instructions

**Note: On Windows machine, Please use backslash (\) in place of front slash (/)**

```bash
python -m venv .venv
source .venv/bin/activate (This command is a little different on Windows as follows: .\.venv\Scripts\activate)
pip install -r requirements.txt
cp .env.example .env            # fill in model key + GitHub App credentials
python -m pytest tests          # unit tests (no network/LLM needed)
```
Try it offline first (no GitHub, uses your LLM key only):
```bash
cd examples/demo_repo && git init && git add . && git commit -m init && cd ../..
python -m src.codepilot.main --repo examples/demo_repo --mock-github
```
Real run: 
```bash
python -m src.codepilot.main --repo . (`--headless` for no TUI). Keys: `i` new task, `s` skip highlighted
issue, `l` maximise logs, `q` quit, `a`/`r`/`v` approve / reject / inspect a pending approval.
```

## Screen Recording
[Demonstration Video](DemonstrationVideo.mp4)
