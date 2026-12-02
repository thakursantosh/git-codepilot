import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from src.codepilot import repo_map as rm
from src.codepilot.guardrails import Guardrails, is_secret_path
from src.codepilot.memory import PendingLessons, SemanticMemory
from src.codepilot.models import IllegalTransition, Task, TaskState, TaskType, WorkingMemory
from src.codepilot.skills import SkillRegistry
from src.codepilot.testparse import parse_test_output


# ---------------- guardrails
@pytest.fixture
def guard(tmp_path):
    return Guardrails(tmp_path / "sandbox")


@pytest.mark.parametrize("cmd,rule", [
    ("rm -rf build", "rm_rf"), ("rm -fr x", "rm_rf"), ("rm -r -f x", "rm_rf"), ("ls && rm -rf /", "rm_rf"),
    ("curl http://x.io", "curl"), ("wget x", "wget"), ("echo hi | xargs curl", "curl"),
    ("pip install requests", "pip_install"), ("python -m pip install x", "pip_install"), ("pip3 install x", "pip_install"),
    ("cat /etc/passwd", "outside_sandbox"), ("cat ../secret", "outside_sandbox"), ("cd ~ && ls", "outside_sandbox"),
    ("echo x > /tmp/f", "outside_sandbox"), ("git push origin x", "git_push"), ("echo $(whoami)", "substitution"),
])
def test_blocked(guard, cmd, rule):
    r = guard.check_command(cmd)
    assert not r.allowed and r.rule == rule, (cmd, r)


@pytest.mark.parametrize("cmd", ["python -m pytest -x -q", "python -c 'print(1/2)'", "ls src", "cat /sandbox/a.py",
                                 "rm file.txt", "python app.py > /dev/null", "git status", "pip list"])
def test_allowed(guard, cmd):
    assert guard.check_command(cmd).allowed, cmd


def test_human_grant_is_single_use(guard):
    cmd = "git push origin x"
    guard.grant("cmd", cmd)
    assert guard.check_command(cmd).allowed
    assert not guard.check_command(cmd).allowed


def test_virtual_rewrite(guard):
    assert str(guard.sandbox) in guard.rewrite_virtual("python /sandbox/a.py")


@pytest.mark.parametrize("p", [".env", "a/b/.env.local", "x.pem", "id.key", "my_credentials.json", "s.secret"])
def test_secret_paths(p):
    assert is_secret_path(p)
    assert not Guardrails("/tmp/x").check_file_edit(p).allowed
    

def test_normal_paths_ok():
    assert not is_secret_path("src/app.py")


# ---------------- state machine / working memory
def test_state_machine():
    t = Task(title="x")
    t.transition(TaskState.EXPLORING)
    with pytest.raises(IllegalTransition):
        t.transition(TaskState.TESTING)
    for s in (TaskState.IMPLEMENTING, TaskState.TESTING, TaskState.IMPLEMENTING, TaskState.TESTING,
              TaskState.PR_OPENED, TaskState.DONE):
        t.transition(s)
    assert t.finished_at
    with pytest.raises(IllegalTransition):
        t.transition(TaskState.FAILED)


def test_working_memory_clear():
    w = WorkingMemory(relevant_files=["a"], test_failures=2)
    w.clear()
    assert w.relevant_files == [] and w.test_failures == 0


# ---------------- skills
def test_skills():
    reg = SkillRegistry()
    for t in TaskType:
        s = reg.for_task_type(t)
        assert s.workflow_steps and s.forbidden_actions and s.example_prompts and s.instructions
    assert reg.for_task_type(TaskType.BUG_FIX).workflow_steps[0].startswith("reproduce")
    assert "SKILL" in reg.load("documentation_skill").to_prompt()
    with pytest.raises(KeyError):
        reg.load("nope")


def test_skill_export(tmp_path):
    out = SkillRegistry().export(tmp_path)
    assert len(out) == 5 and Path(out[0]).read_text().startswith("---")


# ---------------- test output parser
def test_parse_pytest_fail():
    out = "FAILED tests/test_a.py::test_x - assert 1 == 2\nE   assert 1 == 2\n=== 1 failed, 3 passed in 0.1s ==="
    r = parse_test_output(out, 1)
    assert not r.passed and r.n_failed == 1 and r.n_passed == 3 and r.failures and not r.setup_error


def test_parse_setup_error():
    r = parse_test_output("ModuleNotFoundError: No module named 'x'\n=== 1 error in 0.1s ===", 2)
    assert r.setup_error and not r.passed


def test_parse_pass():
    assert parse_test_output("=== 5 passed in 0.2s ===", 0).passed


# ---------------- repo map
def make_repo(tmp: Path):
    (tmp / "src").mkdir()
    (tmp / "src" / "stats.py").write_text('"""Statistics helpers."""\ndef average(xs):\n    return sum(xs)/len(xs)\nclass Counter: pass\n')
    (tmp / "src" / "cli.js").write_text("// command line entry\nexport function main() {}\n")
    (tmp / "README.md").write_text("# Demo project\n")
    for i in range(60):
        (tmp / "src" / f"mod_{i}.py").write_text(f'"""Module {i} does thing {i}."""\ndef func_{i}(): pass\n')
    (tmp / "node_modules").mkdir()
    (tmp / "node_modules" / "junk.js").write_text("x")


def git(repo, *a):
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", *a], cwd=repo, check=True, capture_output=True)


def test_repo_map_budget_and_extraction(tmp_path):
    make_repo(tmp_path)
    entries = rm.build_entries(tmp_path)
    assert "node_modules/junk.js" not in entries
    assert entries["src/stats.py"].symbols == ["average", "Counter"]
    assert entries["src/stats.py"].description == "Statistics helpers."
    assert "main" in entries["src/cli.js"].symbols
    for budget in (4000, 600, 150, 40):
        text, _ = rm.render(list(entries.values()), budget)
        assert rm.estimate_tokens(text) <= budget, budget


def test_repo_map_cache_and_incremental(tmp_path):
    repo, cache = tmp_path / "r", tmp_path / "c"
    repo.mkdir()
    make_repo(repo)
    git(repo, "init"); git(repo, "add", "."); git(repo, "commit", "-m", "i")
    assert rm.load_or_build(repo, 4000, cache).source == "full"
    assert rm.load_or_build(repo, 4000, cache).source == "cache"
    (repo / "src" / "stats.py").write_text('"""New doc."""\ndef median(xs): pass\n')
    (repo / "src" / "new_file.py").write_text("def brand_new(): pass\n")
    m = rm.load_or_build(repo, 4000, cache)
    assert m.source == "incremental"
    assert m.entries["src/stats.py"].symbols == ["median"] and "src/new_file.py" in m.entries
    (repo / "src" / "stats.py").unlink()
    assert "src/stats.py" not in rm.load_or_build(repo, 4000, cache).entries


def test_keyword_retrieval_and_strategy(tmp_path):
    make_repo(tmp_path)
    e = rm.build_entries(tmp_path)
    top = rm.keyword_search(e, "average() crashes on empty list in stats", 3)
    assert top[0][0] == "src/stats.py"
    assert rm.choose_strategy(e, "`average` raises ZeroDivisionError") == "keyword"
    assert rm.choose_strategy(e, "make the whole thing feel snappier somehow") == "embedding"
    assert 1 <= rm.score_complexity("small", "tiny", e) <= 3
    assert rm.score_complexity("Refactor and migrate architecture", "rewrite everything " * 80, e) >= 7


# ---------------- memory (fallback path when chromadb is absent)
def test_semantic_memory_and_pending(tmp_path):
    sm = SemanticMemory(tmp_path)
    sm.add_lesson("repo", "bug_fix", "average crashes on empty list", ["stats.py"], "guard len==0")
    sm.add_lesson("repo", "documentation", "readme missing install steps", ["README.md"], "added section")
    got = sm.similar("repo", "bug_fix", "empty list crash in average", 3)
    assert got[0]["files"] == ["stats.py"]
    assert sm.similar("other", "bug_fix", "average", 3) == []
    pl = PendingLessons(tmp_path)
    pl.add({"pr_number": 1}); pl.add({"pr_number": 2})
    assert [x["pr_number"] for x in pl.pop_where(lambda n: n == 2)] == [2]
    assert [x["pr_number"] for x in pl.pop_where(lambda n: True)] == [1]


def test_prepare_sandbox_copies_imported_modules(tmp_path):
    from src.codepilot.sandbox import prepare_sandbox
    repo, sb = tmp_path / "repo", tmp_path / "sandbox"
    files = {
        "src/pkg/__init__.py": "",
        "src/pkg/core.py": "import json\nfrom .util import helper\n",        # relative import
        "src/pkg/util.py": "from . import deep\n",                            # `from . import submodule`
        "src/pkg/deep.py": "X = 1\n",
        "src/pkg/unused.py": "Y = 2\n",
        "tests/test_core.py": "from src.pkg import core\nfrom src.pkg.extra import Z\n",   # absolute imports
        "src/pkg/extra.py": "Z = 3\n",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    copied = set(prepare_sandbox(repo, sb, ["src/pkg/core.py"]))
    assert {"src/pkg/core.py", "src/pkg/util.py", "src/pkg/deep.py", "src/pkg/extra.py",
            "tests/test_core.py", "src/pkg/__init__.py"} <= copied
    assert "src/pkg/unused.py" not in copied                 # still a subset, not the full repo
