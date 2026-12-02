"""Repo Map: compressed, token-budgeted, git-aware map of a repository + file retrieval.

Pure Python (chromadb is imported lazily for the embedding strategy only).
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

IGNORE_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".mypy_cache",
               ".pytest_cache", ".idea", ".tox", ".next", "target", ".codepilot", ".ruff_cache"}
LANG = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
        ".go": "go", ".rs": "rust", ".java": "java", ".rb": "ruby", ".c": "c", ".h": "c", ".cpp": "cpp",
        ".md": "markdown", ".toml": "toml", ".yml": "yaml", ".yaml": "yaml", ".json": "json", ".cfg": "ini",
        ".ini": "ini", ".sh": "shell", ".txt": "text"}
SYMBOL_RE = {
    "javascript": r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\*?|class|const|let)\s+([A-Za-z_$][\w$]*)",
    "typescript": r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\*?|class|interface|type|enum|const)\s+([A-Za-z_$][\w$]*)",
    "go": r"^(?:func(?:\s+\([^)]*\))?|type)\s+([A-Za-z_]\w*)",
    "rust": r"^\s*pub\s+(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)",
    "java": r"^\s*(?:public\s+)?(?:abstract\s+)?(?:class|interface|enum)\s+([A-Za-z_]\w*)",
    "ruby": r"^\s*(?:def|class|module)\s+([A-Za-z_]\w*)",
}
MAX_FILE_BYTES = 300_000
STOPWORDS = {"the", "and", "for", "with", "when", "not", "this", "that", "from", "are", "was", "but", "have",
             "should", "would", "could", "into", "does", "doesn", "issue", "please", "fix", "add", "bug", "error"}


# ---------------------------------------------------------------- tokens
_enc = None


def estimate_tokens(text: str) -> int:
    global _enc
    if _enc is None:
        try:
            import tiktoken
            _enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _enc = False
    if _enc:
        try:
            return len(_enc.encode(text))
        except Exception:
            pass
    return (len(text) + 3) // 4


# ---------------------------------------------------------------- extraction
@dataclass
class FileEntry:
    path: str
    language: str
    symbols: list[str] = field(default_factory=list)
    description: str = ""
    size: int = 0


def _first_line(s: str | None) -> str:
    return (s or "").strip().splitlines()[0][:120] if s and s.strip() else ""


def _extract_python(src: str) -> tuple[list[str], str]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return [], ""
    syms, desc = [], _first_line(ast.get_docstring(tree))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
            syms.append(node.name)
            if not desc:
                desc = _first_line(ast.get_docstring(node))
    return syms, desc


def _first_comment(src: str) -> str:
    for line in src.splitlines()[:12]:
        t = line.strip()
        m = re.match(r"^(?:#+|//+|/\*+|\*+|<!--)\s*(.+?)(?:\*/|-->)?$", t)
        if m and not t.startswith("#!"):
            return m.group(1)[:120]
    return ""


def extract_entry(rel: str, src: str) -> FileEntry:
    ext = os.path.splitext(rel)[1].lower()
    lang = LANG.get(ext, ext.lstrip(".") or "text")
    syms: list[str] = []
    desc = ""
    if lang == "python":
        syms, desc = _extract_python(src)
    elif lang == "markdown":
        m = re.search(r"^#\s+(.+)$", src, re.M)
        desc = m.group(1)[:120] if m else _first_comment(src)
    else:
        rx = SYMBOL_RE.get(lang)
        if rx:
            syms = list(dict.fromkeys(re.findall(rx, src, re.M)))
        desc = _first_comment(src)
    return FileEntry(rel, lang, syms[:30], desc, len(src))


def _read_text(p: Path) -> str | None:
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            return None
        data = p.read_bytes()
        if b"\0" in data[:2048]:
            return None
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None


def walk_repo(root: Path):
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in IGNORE_DIRS and not d.endswith(".egg-info"))
        for fn in sorted(fns):
            p = Path(dp) / fn
            if os.path.splitext(fn)[1].lower() in LANG or fn in ("Dockerfile", "Makefile"):
                yield p, p.relative_to(root).as_posix()


def build_entries(root: Path) -> dict[str, FileEntry]:
    out = {}
    for p, rel in walk_repo(root):
        src = _read_text(p)
        if src is not None:
            out[rel] = extract_entry(rel, src)
    return out


# ---------------------------------------------------------------- rendering under a token budget
def _group(entries: list[FileEntry]) -> dict[str, list[FileEntry]]:
    g: dict[str, list[FileEntry]] = {}
    for e in entries:
        g.setdefault(os.path.dirname(e.path), []).append(e)
    return dict(sorted(g.items()))


def _render_tree(entries: list[FileEntry], level: int) -> str:
    lines = []
    for d, files in _group(entries).items():
        if level == 1:
            lines.append(f"{d or '.'}/: " + ", ".join(os.path.basename(f.path) for f in files))
            continue
        lines.append(f"{d}/" if d else "./")
        for f in files:
            n_sym, n_desc = (8, 80) if level == 3 else (3, 50)
            line = f"  {os.path.basename(f.path)} [{f.language}]"
            if f.description:
                line += f" — {f.description[:n_desc]}"
            if f.symbols:
                line += " :: " + ", ".join(f.symbols[:n_sym])
            lines.append(line)
    return "\n".join(lines)


def _render_collapsed(entries: list[FileEntry], depth: int) -> str:
    buckets: dict[str, list[FileEntry]] = {}
    for e in entries:
        parts = e.path.split("/")[:-1][:depth]
        buckets.setdefault("/".join(parts), []).append(e)
    lines = []
    for d, files in sorted(buckets.items()):
        langs: dict[str, int] = {}
        for f in files:
            langs[f.language] = langs.get(f.language, 0) + 1
        lines.append(f"{d or '.'}/ — {len(files)} files (" + ", ".join(f"{k}×{v}" for k, v in sorted(langs.items())) + ")")
    return "\n".join(lines)


def render(entries: list[FileEntry], budget: int) -> tuple[str, str]:
    """Return (text, detail) where text always fits in `budget` tokens."""
    es = sorted(entries, key=lambda e: e.path)
    for level in (3, 2, 1):
        t = _render_tree(es, level)
        if estimate_tokens(t) <= budget:
            return t, f"detail-{level}"
    for depth in range(6, 0, -1):
        t = _render_collapsed(es, depth)
        if estimate_tokens(t) <= budget:
            return t, f"collapsed-{depth}"
    t = _render_collapsed(es, 1)
    while t and estimate_tokens(t + "\n…[truncated]") > budget:
        t = t[: int(len(t) * 0.9)]
    return t + "\n…[truncated]", "truncated"


@dataclass
class RepoMap:
    entries: dict[str, FileEntry]
    text: str
    tokens: int
    detail: str
    source: str  # "full" | "incremental" | "cache"


# ---------------------------------------------------------------- git-aware cache
def _git(repo: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=30)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _porcelain_paths(porcelain: str) -> set[str]:
    out = set()
    for line in porcelain.splitlines():
        if len(line) > 3:
            path = line[3:].split(" -> ")[-1].strip().strip('"')
            out.add(path)
    return out


def load_or_build(repo: Path, budget: int, cache_dir: Path) -> RepoMap:
    repo = Path(repo)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"repomap-{hashlib.sha1(str(repo).encode()).hexdigest()[:10]}.json"
    head = (_git(repo, "rev-parse", "HEAD") or "").strip()
    porcelain = _git(repo, "status", "--porcelain") or ""
    p_hash = hashlib.sha1(porcelain.encode()).hexdigest()
    dirty = sorted(_porcelain_paths(porcelain))

    cache = None
    if cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text())
        except json.JSONDecodeError:
            cache = None

    source = "full"
    if cache and head and cache.get("head") and cache.get("head") != "":
        entries = {p: FileEntry(**e) for p, e in cache["entries"].items()}
        if cache["head"] == head and cache["porcelain_hash"] == p_hash:
            source = "cache"
        else:
            changed = set(cache.get("dirty", [])) | set(dirty)
            diff = _git(repo, "diff", "--name-only", cache["head"])
            if diff is not None:
                changed |= {l.strip() for l in diff.splitlines() if l.strip()}
                for rel in changed:
                    entries.pop(rel, None)
                    p = repo / rel
                    if p.is_file() and not set(Path(rel).parts) & IGNORE_DIRS \
                            and os.path.splitext(rel)[1].lower() in LANG:
                        src = _read_text(p)
                        if src is not None:
                            entries[rel] = extract_entry(rel, src)
                source = "incremental"
            else:
                entries, source = build_entries(repo), "full"
    else:
        entries = build_entries(repo)

    text, detail = render(list(entries.values()), budget)
    cache_file.write_text(json.dumps({"head": head, "porcelain_hash": p_hash, "dirty": dirty,
                                      "entries": {p: asdict(e) for p, e in entries.items()}}))
    return RepoMap(entries, text, estimate_tokens(text), detail, source)


# ---------------------------------------------------------------- retrieval
def _words(text: str) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [w for w in re.split(r"[^A-Za-z0-9]+", text.lower()) if len(w) >= 3 and w not in STOPWORDS]


def keyword_search(entries: dict[str, FileEntry], query: str, k: int = 10) -> list[tuple[str, float]]:
    q = set(_words(query))
    scored = []
    for e in entries.values():
        path_w, sym_w = set(_words(e.path)), set(_words(" ".join(e.symbols)))
        desc_w = set(_words(e.description))
        s = 3 * len(q & path_w) + 2 * len(q & sym_w) + 1 * len(q & desc_w)
        if s:
            if "test" in path_w and "test" not in q:
                s *= 0.7
            scored.append((e.path, float(s)))
    return sorted(scored, key=lambda x: (-x[1], x[0]))[:k]


def choose_strategy(entries: dict[str, FileEntry], query: str) -> str:
    """Orchestrator policy: cheap keyword search when the query names concrete identifiers/files
    or keyword search already has strong hits; otherwise pay for embedding search."""
    has_ident = bool(re.search(r"`[^`]+`|\b\w+_\w+\b|\b[a-z]+[A-Z]\w*\b|\.\w{1,4}\b|Error|Exception", query))
    top = keyword_search(entries, query, 3)
    if (has_ident and top) or (top and top[0][1] >= 6):
        return "keyword"
    return "embedding"


def _chunks(text: str, size: int = 40, overlap: int = 5):
    lines = text.splitlines()
    step = max(1, size - overlap)
    for i in range(0, max(len(lines), 1), step):
        chunk = "\n".join(lines[i:i + size]).strip()
        if chunk:
            yield i + 1, chunk


class EmbeddingIndex:
    """ChromaDB-backed semantic index over file-content chunks (incrementally updated)."""

    def __init__(self, repo: Path, data_dir: Path):
        import chromadb  # lazy: only needed for the embedding strategy
        self.repo = Path(repo)
        client = chromadb.PersistentClient(path=str(Path(data_dir) / "chroma"))
        self.col = client.get_or_create_collection("repo_" + hashlib.sha1(str(self.repo).encode()).hexdigest()[:10])

    def sync(self, entries: dict[str, FileEntry]) -> int:
        existing = set(self.col.get(include=[])["ids"])
        wanted: dict[str, tuple[str, str, int]] = {}
        for rel in entries:
            src = _read_text(self.repo / rel)
            if not src:
                continue
            fh = hashlib.sha1(src.encode()).hexdigest()[:8]
            for line_no, chunk in _chunks(src):
                wanted[f"{rel}:{line_no}:{fh}"] = (chunk, rel, line_no)
        stale = list(existing - set(wanted))
        if stale:
            self.col.delete(ids=stale)
        new = [i for i in wanted if i not in existing]
        for i in range(0, len(new), 100):
            batch = new[i:i + 100]
            self.col.add(ids=batch, documents=[wanted[b][0] for b in batch],
                         metadatas=[{"path": wanted[b][1], "line": wanted[b][2]} for b in batch])
        return len(new)

    def search(self, query: str, k: int = 10) -> list[tuple[str, float]]:
        if self.col.count() == 0:
            return []
        res = self.col.query(query_texts=[query], n_results=min(self.col.count(), k * 4))
        best: dict[str, float] = {}
        for meta, dist in zip(res["metadatas"][0], res["distances"][0]):
            best[meta["path"]] = max(best.get(meta["path"], 0.0), 1.0 / (1.0 + dist))
        return sorted(best.items(), key=lambda x: -x[1])[:k]


def find_relevant(entries: dict[str, FileEntry], repo: Path, data_dir: Path, query: str,
                  strategy: str, k: int) -> tuple[list[tuple[str, float]], str]:
    """Returns (results, strategy_actually_used)."""
    if strategy == "embedding":
        try:
            idx = EmbeddingIndex(repo, data_dir)
            idx.sync(entries)
            res = idx.search(query, k)
            if res:
                return res, "embedding"
        except Exception:
            pass  # chromadb missing / no network for the embedding model -> degrade gracefully
    return keyword_search(entries, query, k), "keyword"


def score_complexity(title: str, body: str, entries: dict[str, FileEntry]) -> int:
    """Bonus: 1-10 triage score from issue text + how widely it touches the Repo Map."""
    text = f"{title}\n{body}"
    s = 1 + min(3, len(text) // 500)
    s += min(4, 2 * sum(w in text.lower() for w in
                        ("refactor", "migrate", "architecture", "redesign", "rewrite", "security", "performance")))
    s += min(2, max(0, len([1 for _, sc in keyword_search(entries, text, 30) if sc >= 2]) - 4) // 3)
    return max(1, min(10, s))
