# CodePilot — Architecture

Diagrams are written in [Mermaid](https://mermaid.js.org/) and render natively on GitHub.

## 1. System overview

```mermaid
flowchart TB
    subgraph EXT["External services"]
        GH[(GitHub API<br/>issues · branches · PRs)]
        LLM[[LLM<br/>init_chat_model<br/>CODEPILOT_MODEL]]
    end

    subgraph ENTRY["Entry & UI"]
        MAIN["main.py<br/>CLI · argparse · .env"]
        TUI["tui.py — CodePilotApp (Textual)<br/>Issues · Active Task · Agent Logs · Human Approval"]
        CON["tui.py — ConsoleUI<br/>(--headless)"]
    end

    subgraph CORE["Orchestration"]
        ORCH["orchestrator.py — Orchestrator<br/>poll → filter/score → classify → pick Skill<br/>→ fetch lessons → build & stream deep agent"]
        CFG["config.py<br/>Config"]
        SK["skills.py<br/>SkillRegistry (5 Skills)"]
        PR["prompts.py"]
        MOD["models.py<br/>Task · TaskState · WorkingMemory"]
        RES["resilience.py<br/>ToolCallValidationRetryMiddleware"]
        TLOG["tasklog.py<br/>per-task log files"]
    end

    subgraph AGENTS["DeepAgents graph (LangGraph)"]
        DA["Deep agent hierarchy<br/>(see diagram 2)"]
    end

    subgraph TOOLS["Tools & safety"]
        TL["tools.py<br/>per-agent tools · HITL gates · state transitions"]
        HITL["hitl.py<br/>ask_human → LangGraph interrupt"]
        SB["sandbox.py<br/>GuardedBackend · sandbox copy · diff"]
        GR["guardrails.py<br/>blocked cmds/paths · secret files · single-use grants"]
        TP["testparse.py<br/>test output parser"]
        RM["repo_map.py<br/>token-budgeted Repo Map · git-diff cache<br/>keyword / ChromaDB retrieval · complexity"]
    end

    subgraph GHC["GitHub gateway"]
        GWC["github_client.py<br/>make_gateway()"]
        LCG["LangChainGitHub<br/>(LangChain Toolkit + PyGithub)"]
        MGH["MockGitHub<br/>(--mock-github)"]
    end

    subgraph MEM["Memory (memory.py)"]
        EPI["EpisodicMemory<br/>LangGraph store · last 3 sessions"]
        SEM[("SemanticMemory<br/>ChromaDB lessons")]
        PEN["PendingLessons<br/>awaiting PR merge"]
        WM["Working memory<br/>/working/memory.json"]
    end

    MOCK["mock_llm.py<br/>MockToolCallingModel (--mock-llm)"]

    MAIN --> CFG
    MAIN --> SK
    MAIN --> ORCH
    MAIN -->|default| TUI
    MAIN -->|--headless| CON
    ORCH <-->|events / approvals| TUI
    ORCH <-->|events / approvals| CON

    ORCH --> CFG & SK & PR & MOD & TLOG
    ORCH -->|create_deep_agent| DA
    ORCH --> RM
    ORCH --> GWC
    ORCH --> EPI & SEM & PEN
    DA --> RES
    DA -->|model calls| LLM
    DA -.->|offline| MOCK
    DA --> TL

    TL --> SB --> GR
    TL --> HITL
    TL --> TP
    TL --> RM
    TL --> GWC
    TL --> WM

    GWC --> LCG --> GH
    GWC -.-> MGH
```

## 2. Agent hierarchy (DeepAgents subagents)

```mermaid
flowchart TB
    O["<b>orchestrator</b> (deep agent)<br/>write_todos · task()<br/>checkpointer: MemorySaver · store: episodic"]

    E["<b>repo-explorer</b><br/>build_repo_map · find_relevant_files · read_file<br/><i>optional: CODEPILOT_USE_EXPLORER_AGENT=1<br/>(default: Orchestrator explores in Python, no LLM)</i>"]
    C["<b>coder</b><br/>prepare_sandbox_copy · edit_file · execute (guarded)<br/>make_diff · request_human_approval<br/>+ Skill instructions + top-3 lessons injected"]
    T["<b>test-agent</b><br/>write_file · run_tests (+ testparse)"]
    P["<b>pr-agent</b><br/>create_branch · commit_changes · open_pull_request"]

    O -.->|task()| E
    O -->|task()| C
    C -->|task()| T
    O -->|task()| P

    subgraph FS["Shared virtual filesystem (GuardedBackend)"]
        F1["/repo_map.md"]
        F2["/working/ (rw)<br/>memory.json · relevant_files.json"]
        F3["/sandbox/ (rw)<br/>subset copy of repo"]
        F4["/ (read-only)"]
    end

    E --- F1 & F2
    C --- F2 & F3
    T --- F3
    P --- F3
```

## 3. Task state machine

Transitions are tool-driven and validated (`models.py`, illegal transitions raise `IllegalTransition`).

```mermaid
stateDiagram-v2
    [*] --> TRIAGED: issue polled / task typed in TUI
    TRIAGED --> EXPLORING
    EXPLORING --> IMPLEMENTING
    IMPLEMENTING --> TESTING
    TESTING --> IMPLEMENTING: tests fail (3rd run needs approval)
    TESTING --> PR_OPENED: tests pass
    PR_OPENED --> DONE
    TRIAGED --> FAILED
    EXPLORING --> FAILED
    IMPLEMENTING --> FAILED
    TESTING --> FAILED
    PR_OPENED --> FAILED: merge conflict (never auto-resolved)
    DONE --> [*]
    FAILED --> [*]
    note right of DONE: working memory cleared,<br/>session recorded in episodic memory
```

## 4. End-to-end flow (one issue)

```mermaid
sequenceDiagram
    autonumber
    actor H as Human (TUI)
    participant O as Orchestrator
    participant G as GitHub gateway
    participant M as Memory
    participant A as Orchestrator agent
    participant C as coder / test-agent
    participant P as pr-agent

    O->>M: load last 3 sessions (skip recently failed)
    loop each poll
        O->>G: list open, unassigned issues
        O->>G: check pending PRs merged? → store lessons (SemanticMemory)
        O->>O: complexity filter · classify · choose Skill · choose retrieval strategy
        O->>O: build Repo Map + relevant files (repo_map.py)
        O->>M: top-3 similar lessons
        O->>A: create_deep_agent(...) & stream
        A->>C: task(implement)
        C->>C: sandbox copy · edit · run_tests
        alt guarded action (blocked cmd, secret file, 3rd test run)
            C-->>H: request_human_approval (interrupt)
            H-->>C: approve / reject (Command(resume))
        end
        A->>P: task(open PR)
        alt PR to main, >5 files, git push
            P-->>H: approval gate
            H-->>P: approve / reject
        end
        P->>G: branch codepilot/issue-n-slug · commit · PR · labels · reviewer
        O->>M: record episode · add PendingLesson · clear working memory
    end
```

## Module map

| Layer | Modules |
|---|---|
| Entry / UI | `main.py`, `tui.py` |
| Orchestration | `orchestrator.py`, `config.py`, `skills.py`, `prompts.py`, `models.py`, `resilience.py`, `tasklog.py` |
| Agent tools | `tools.py`, `hitl.py`, `testparse.py` |
| Context / retrieval | `repo_map.py` |
| Safety | `sandbox.py`, `guardrails.py` |
| Integrations | `github_client.py`, `mock_llm.py` |
| Memory | `memory.py` |
