"""Sandboxed filesystem/shell backend for DeepAgents + sandbox copy/diff helpers.

All DeepAgents-version-sensitive code lives in this file (backend subclassing). If your installed
deepagents differs, this is the only place to adapt.
"""
from __future__ import annotations

import ast
import difflib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from deepagents.backends import CompositeBackend, LocalShellBackend
from deepagents.backends.protocol import EditResult, ExecuteResponse, WriteResult

from .guardrails import Guardrails, is_secret_path

MAX_OUTPUT = 30_000
WINDOWS_SYSTEM_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".git", "node_modules", ".mypy_cache"}


@dataclass(frozen=True)
class Permission:
    path: str
    access: str  # "read_write" | "read_only"


ROLE_PERMISSIONS: dict[str, list[Permission]] = {
    "orchestrator": [Permission("/", "read_only")],
    "explorer": [Permission("/", "read_only"), Permission("/working/", "read_write")],
    "coder": [Permission("/sandbox/", "read_write"), Permission("/working/", "read_write"), Permission("/", "read_only")],
    "tester": [Permission("/sandbox/", "read_write"), Permission("/working/", "read_write"), Permission("/", "read_only")],
    "pr": [Permission("/", "read_only")],
}


def access_for(rules: list[Permission], vpath: str) -> str:
    vpath = "/" + vpath.lstrip("/")
    best = max((r for r in rules if vpath.startswith(r.path) or vpath + "/" == r.path),
               key=lambda r: len(r.path), default=None)
    return best.access if best else "read_only"


class GuardedBackend(LocalShellBackend):
    """Enforces declarative permissions + secret-file blocks on writes/edits and guardrails on execute()."""

    def __init__(self, root_dir: Path, rules: list[Permission], guard: Guardrails,
                 emit: Callable[[str, str], None], sandbox_dir: Path, timeout: int = 180):
        super().__init__(root_dir=str(root_dir), virtual_mode=True)
        self.rules, self.guard, self.emit = rules, guard, emit
        self.sandbox_dir, self.exec_timeout = Path(sandbox_dir), timeout

    # -- file permissions
    def _deny(self, path: str, op: str) -> str | None:
        if access_for(self.rules, path) != "read_write":
            self.emit("Guardrail", f"🛡 BLOCKED {op} on {path}: outside writable area (read-only)")
            return f"Permission denied: {path} is read-only. You may only write under /sandbox/ and /working/."
        res = self.guard.check_file_edit(path)
        if not res:
            self.emit("Guardrail", f"🛡 BLOCKED {op} on {path}: {res.reason}")
            return (f"BLOCKED by guardrail: {res.reason}. Explain what you wanted to change and why, "
                    f"then call request_human_approval(operation=..., reason=..., path='{path}').")
        return None

    def write(self, file_path: str, content: str) -> WriteResult:
        err = self._deny(file_path, "write")
        return WriteResult(error=err) if err else super().write(file_path, content)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        err = self._deny(file_path, "edit")
        return EditResult(error=err) if err else super().edit(file_path, old_string, new_string, replace_all)

    # -- shell
    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        res = self.guard.check_command(command)
        if not res:
            self.emit("Guardrail", f"🛡 BLOCKED execute `{command[:120]}` — {res.reason}")
            return ExecuteResponse(
                output=f"BLOCKED by guardrail ({res.rule}): {res.reason}.\nIf this is truly required, explain the operation and "
                       f"call request_human_approval(operation=..., reason=..., command=<exact command>) and retry.",
                exit_code=126, truncated=False)
        self.sandbox_dir.mkdir(parents=True, exist_ok=True)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.sandbox_dir),
               "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8", "PYTHONPATH": str(self.sandbox_dir)}
        # Windows needs these system variables: without SYSTEMROOT, Winsock fails to load (WinError 10106), which
        # breaks `import asyncio` and therefore pytest plugins such as anyio. They carry no user secrets.
        env.update({k: os.environ[k] for k in WINDOWS_SYSTEM_ENV if k in os.environ})
        try:
            p = subprocess.run(self.guard.rewrite_virtual(command), shell=True, cwd=self.sandbox_dir, env=env,
                               capture_output=True, text=True, timeout=timeout or self.exec_timeout)
            out, code = (p.stdout or "") + (p.stderr or ""), p.returncode
        except subprocess.TimeoutExpired as e:
            out, code = f"TIMEOUT after {e.timeout}s", 124
        trunc = len(out) > MAX_OUTPUT
        return ExecuteResponse(output=out[:MAX_OUTPUT], exit_code=code, truncated=trunc)


def make_backend(workspace: Path, repo_path: Path, role: str, guard: Guardrails,
                 emit: Callable[[str, str], None]):
    """/repo/ -> real repository (read-only); everything else -> the task workspace."""
    sandbox = workspace / "sandbox"
    default = GuardedBackend(workspace, ROLE_PERMISSIONS[role], guard, emit, sandbox)
    repo = GuardedBackend(repo_path, [Permission("/", "read_only")], guard, emit, sandbox)
    return CompositeBackend(default=default, routes={"/repo/": repo})


# ------------------------------------------------------------------ sandbox copy + diff
CONFIG_FILES = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini", "conftest.py",
                "requirements.txt", "package.json", "package-lock.json", "Cargo.toml", "Cargo.lock", "README.md")
MAX_SANDBOX_BYTES = 2_000_000


def _with_package_markers(rel: str) -> list[str]:
    out, parent = [rel], Path(rel).parent
    while str(parent) not in (".", ""):
        out.append((parent / "__init__.py").as_posix())
        parent = parent.parent
    return out


def _module_files(repo: Path, module: str) -> list[str]:
    """Repo files that a dotted module name can resolve to (flat layout or src/ layout)."""
    base = module.replace(".", "/")
    return [c for root in ("", "src/") for c in (f"{root}{base}.py", f"{root}{base}/__init__.py") if (repo / c).is_file()]


def _local_imports(repo: Path, rel: str) -> set[str]:
    """In-repo .py files imported by `rel` (absolute and relative imports; third-party modules are ignored)."""
    try:
        tree = ast.parse((repo / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return set()
    pkg = PurePosixPath(rel).parent.parts
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level - 1 > len(pkg):
                    continue
                parts = pkg[:len(pkg) - (node.level - 1)] + (tuple(node.module.split(".")) if node.module else ())
                base = ".".join(parts)
            else:
                base = node.module or ""
            # `from pkg import name` may import a submodule pkg/name.py, so try both
            mods = [base] + [f"{base}.{a.name}" if base else a.name for a in node.names if a.name != "*"]
        else:
            continue
        for m in mods:
            if m:
                found.update(_module_files(repo, m))
    return found


def prepare_sandbox(repo: Path, sandbox: Path, files: list[str]) -> list[str]:
    """Copy ONLY the relevant subset (+ configs, package markers, matching tests, and the in-repo modules they
    import, transitively, so the tests can actually be collected) — never the full repo."""
    want: list[str] = []
    for f in files:
        f = f.lstrip("/")
        if f.startswith("repo/"):
            f = f[5:]
        want += _with_package_markers(f)
    want += [c for c in CONFIG_FILES]
    stems = {Path(f).stem for f in files}
    for p in repo.rglob("*"):
        if p.is_file() and not (set(p.relative_to(repo).parts) & (SKIP_PARTS | {".codepilot", ".venv", "venv"})):
            if p.stem in {f"test_{s}" for s in stems} | {f"{s}_test" for s in stems} | {f"{s}.test" for s in stems}:
                want.append(p.relative_to(repo).as_posix())
    # Import closure: a copied file (often a test) that imports a module left out of the subset would fail with
    # ImportError before any test runs.
    seen = set(want)
    queue = [w for w in seen if w.endswith(".py")]
    while queue:
        for dep in _local_imports(repo, queue.pop()):
            for rel in _with_package_markers(dep):
                if rel not in seen:
                    seen.add(rel)
                    want.append(rel)
                    queue.append(rel)
    copied, total = [], 0
    sandbox.mkdir(parents=True, exist_ok=True)
    for rel in dict.fromkeys(want):
        src = repo / rel
        if not src.is_file() or is_secret_path(rel) or ".." in Path(rel).parts:
            continue
        total += src.stat().st_size
        if total > MAX_SANDBOX_BYTES:
            break
        dst = sandbox / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel)
    return copied


def _read(p: Path) -> str | None:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def compute_changes(repo: Path, sandbox: Path, baseline: list[str]) -> dict[str, str | None]:
    """{relative_path: new_content | None(deleted)} for files that differ from the repo."""
    changes: dict[str, str | None] = {}
    for p in sandbox.rglob("*"):
        if not p.is_file() or set(p.relative_to(sandbox).parts) & SKIP_PARTS or p.suffix == ".pyc":
            continue
        rel = p.relative_to(sandbox).as_posix()
        new, old = _read(p), _read(repo / rel)
        if new is not None and new != old:
            changes[rel] = new
    for rel in baseline:                      # copied in, now gone -> deleted
        if not (sandbox / rel).exists() and (repo / rel).exists():
            changes[rel] = None
    return changes


def unified_diff(repo: Path, changes: dict[str, str | None]) -> str:
    out = []
    for rel, new in sorted(changes.items()):
        old = _read(repo / rel) or ""
        out += difflib.unified_diff(old.splitlines(True), (new or "").splitlines(True),
                                    f"a/{rel}", f"b/{rel}" if new is not None else "/dev/null")
    return "".join(out)
