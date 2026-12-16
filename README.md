# CodePilot — multi-agent coding platform (DeepAgents + Textual)

CodePilot polls a GitHub repo for open, unassigned issues (or takes tasks typed into the TUI), classifies them,
explores the codebase, implements a fix in a sandbox, runs tests, and opens a PR — asking a human before anything risky.

## Architecture

```
 TUI (Textual): [Issues] [Active Task] [Agent Logs] [Human Approval]
                          │  events / approvals (LangGraph interrupt ⇄ Command(resume))
                          ▼
 Orchestrator (Python)  poll → filter/score → classify → pick Skill → fetch lessons → run deep agent
   │  state machine TRIAGED→EXPLORING→IMPLEMENTING→TESTING→PR_OPENED→DONE|FAILED (tool-driven, validated)
   ▼
 Orchestrator deep agent  create_deep_agent(): write_todos + task()
   ├─ repo-explorer : build_repo_map, find_relevant_files (keyword | ChromaDB), read_file
   │    (optional, CODEPILOT_USE_EXPLORER_AGENT=1; by default the Orchestrator does this itself, without the LLM)
   ├─ coder         : prepare_sandbox_copy, edit_file, execute (guarded), make_diff, request_human_approval
   │    └─ test-agent (spawned by coder): write_file, run_tests (+ result parser)
   └─ pr-agent      : create_branch, commit_changes, open_pull_request
 Memory: episodic (LangGraph store) · semantic (ChromaDB lessons) · working (in-RAM, cleared on DONE/FAILED)
```

| Module | Purpose |
|---|---|
| `orchestrator.py` | polling loop, complexity filter, classification, graph assembly, streaming, HITL loop, memory hooks |
| `repo_map.py` | token-budgeted Repo Map, git-diff incremental cache, keyword + ChromaDB retrieval, complexity score |
| `sandbox.py` | `GuardedBackend` (permissions, secret-file block, guarded `execute`), sandbox copy, diff |
| `guardrails.py` | blocked commands/paths/secret files, single-use human grants |
| `skills.py` | 5 structured `Skill` objects (name, instructions, workflow_steps, example_prompts, forbidden_actions) |
| `memory.py` | episodic / semantic / pending-lesson stores |
| `tools.py` | per-agent tools; HITL gates; state transitions |
| `github_client.py` | LangChain GitHub Toolkit wrapper + PyGithub for the gaps; `MockGitHub` for offline demos |
| `tui.py`, `main.py` | Textual UI (+ `--headless` console UI), CLI |

## Setup

**Note: Please use \ in place of / on Windows machine.**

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
Real run: `python -m src.codepilot.main --repo .` (`--headless` for no TUI). Keys: `i` new task, `s` skip highlighted
issue, `l` maximise logs, `q` quit, `a`/`r`/`v` approve / reject / inspect a pending approval.

## How each requirement is met
* **Subagents**: orchestrator → repo-explorer, coder, pr-agent as compiled DeepAgents subagents; the coder spawns test-agent.
* **Context engineering**: Repo Map ≤ budget (progressively coarser rendering, tested down to 40 tokens), cached and updated
  incrementally from `git diff`/`git status`; saved at `/repo_map.md`; subagents `read_file` on demand; orchestrator prompt
  forbids pasting contents and the stream logger warns if a delegation looks like it contains code; deepagents' built-in
  summarisation middleware compacts old turns.
* **Retrieval**: the Orchestrator picks `keyword` vs `embedding` per task (`choose_strategy`); embeddings degrade to keyword if
  chromadb/its model is unavailable.
* **Sandbox**: coder works on a *subset copy* in `/sandbox/`; declarative permissions (`/sandbox/` rw, `/working/` rw, `/` ro);
  `execute` runs with cwd=sandbox and a scrubbed environment.
* **Guardrails**: `rm -rf`, `curl`, `wget`, `pip install`, paths outside sandbox, command substitution, `git push`; edits to
  `.env`, `*.secret`, `*.pem`, `*.key`, `*credentials*` are refused. The agent must explain and call `request_human_approval`
  (LangGraph interrupt); approval is single-use for the exact command/path.
* **HITL gates**: PR to main/master, commit >5 files, `git push`, third test run after 2 failures.
* **Skills**: selected from the classification and injected into the coder's system prompt at spawn (`--export-skills DIR` also
  writes SKILL.md files for DeepAgents' native skills directory).
* **Memory**: episodic = last 3 session summaries read at startup (recently failed issues are not retried); semantic = lessons
  stored **after a PR is merged** (checked on each poll) and top-3 similar ones are injected into the coder; working memory is
  written to `/working/memory.json` for subagents and cleared on DONE/FAILED.
* **PR quality**: branch `codepilot/issue-{n}-{slug}`, structured commit, `[CodePilot] <title>` PR with body/labels/review request;
  merge conflict ⇒ `FAILED`, never auto-resolved.

## Honest notes / deviations (read before your demo)
* **Not run end-to-end in the authoring environment** (no network, so no LLM/GitHub/deepagents install). The pure-Python parts
  (guardrails, repo map + cache, skills, state machine, parsers, semantic-memory fallback) are covered by `tests/` and pass;
  the DeepAgents/Textual/GitHub wiring is written against the documented APIs but untested. Expect to fix small API drift —
  **all deepagents-version-sensitive code is in `sandbox.py`** (backend subclass) and `Orchestrator._build_agent`. Pin versions once it works.
* The assignment's pseudo-API (`Permission(...)`, `agent.task(..., skill=...)`, `summarization=True`) doesn't exist verbatim:
  permissions and skill injection are implemented in our code; summarisation is deepagents' default middleware.
* "Local sandbox" = separate directory + guardrails + scrubbed env, **not** real isolation (use Daytona/Modal for that — bonus).
* LangChain's GitHub toolkit needs **GitHub App** credentials and lacks labels/assignee filters/multi-file commits, so those use PyGithub.
* NeMo Guardrails is not integrated (custom Python guardrails only). Bonus items (self-healing meta-agent, LangSmith screenshot,
  cloud sandbox, ACP) are not built; complexity triage scoring *is* (`score_complexity`), and the test parser flags setup errors.
* Chroma's default embedding model downloads on first use (needs network once).
* Submission extras you still must do: push to `codepilot-agent`, record the GIF/demo, add a sample PR link, LinkedIn post.
