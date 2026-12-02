"""Custom guardrails: command filtering, secret-file protection, one-shot human grants.

Pure Python (no deepagents import) so it is unit-testable in isolation.
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import PurePosixPath

SECRET_GLOBS = (".env", ".env.*", "*.env", "*.secret", "*.pem", "*.key", "*credentials*")
_OPS = {";", "&&", "||", "|", "&", "|&"}
_ALLOWED_ABS = {"/dev/null"}
VIRTUAL_SANDBOX = "/sandbox"


@dataclass
class GuardResult:
    allowed: bool
    rule: str = ""
    reason: str = ""

    def __bool__(self) -> bool:
        return self.allowed


def is_secret_path(path: str) -> bool:
    name = PurePosixPath(path.replace("\\", "/")).name.lower()
    return any(fnmatch(name, g) for g in SECRET_GLOBS)


def _segments(command: str) -> list[list[str]]:
    lex = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    segs, cur = [], []
    for tok in lex:
        if tok in _OPS:
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


class Guardrails:
    def __init__(self, sandbox_dir: str | os.PathLike):
        self.sandbox = os.path.normpath(str(sandbox_dir))
        self._grants: set[str] = set()

    # ---- human grants (one-shot) -------------------------------------------------
    def grant(self, kind: str, value: str) -> None:
        self._grants.add(f"{kind}:{value}")

    def _consume(self, kind: str, value: str) -> bool:
        k = f"{kind}:{value}"
        if k in self._grants:
            self._grants.discard(k)
            return True
        return False

    # ---- commands ----------------------------------------------------------------
    def rewrite_virtual(self, command: str) -> str:
        # Callable replacement: a Windows path ("C:\Users\...") would otherwise be parsed as regex escapes
        return re.sub(r"(?<![\w./-])/sandbox(?=/|\s|$|[\"';])", lambda _m: self.sandbox, command)

    def check_command(self, command: str) -> GuardResult:
        if self._consume("cmd", command):
            return GuardResult(True, "human_grant", "approved by human")
        if "`" in command or "$(" in command:
            return GuardResult(False, "substitution", "command substitution is not allowed")
        try:
            segs = _segments(command)
        except ValueError as e:
            return GuardResult(False, "unparseable", f"cannot parse command safely: {e}")

        for seg in segs:
            base = [os.path.basename(t) for t in seg]
            if "rm" in base:
                flags = "".join(t for t in seg if t.startswith("-"))
                low = flags.lower()
                if ("r" in low and "f" in low) or ("--recursive" in seg and "--force" in seg):
                    return GuardResult(False, "rm_rf", "`rm -rf` is blocked")
            for banned in ("curl", "wget"):
                if banned in base:
                    return GuardResult(False, banned, f"`{banned}` (network access) is blocked")
            for i, b in enumerate(base[:-1]):
                if re.fullmatch(r"pip[\d.]*", b) and base[i + 1] == "install":
                    return GuardResult(False, "pip_install", "`pip install` (network install) is blocked")
            if "git" in base and "push" in base:
                return GuardResult(False, "git_push", "`git push` is a network operation and needs human approval")
            for tok in seg:
                bad = self._outside_sandbox(tok)
                if bad:
                    return GuardResult(False, "outside_sandbox", f"path `{bad}` is outside {VIRTUAL_SANDBOX}/")
        return GuardResult(True)

    def _outside_sandbox(self, tok: str) -> str | None:
        if tok.startswith("-") and "=" not in tok:
            return None
        if "=" in tok and not tok.startswith("="):
            tok = tok.split("=", 1)[1]
        if not tok:
            return None
        if tok.startswith("~"):
            return tok
        has_dotdot = ".." in PurePosixPath(tok).parts
        if not (tok.startswith("/") or has_dotdot):
            return None
        if tok in _ALLOWED_ABS:
            return None
        if tok == VIRTUAL_SANDBOX or tok.startswith(VIRTUAL_SANDBOX + "/"):
            tok = self.sandbox + tok[len(VIRTUAL_SANDBOX):]
        full = os.path.normpath(tok if tok.startswith("/") else os.path.join(self.sandbox, tok))
        if full == self.sandbox or full.startswith(self.sandbox + os.sep):
            return None
        return tok

    # ---- files -------------------------------------------------------------------
    def check_file_edit(self, path: str) -> GuardResult:
        if is_secret_path(path):
            if self._consume("path", path):
                return GuardResult(True, "human_grant", "approved by human")
            return GuardResult(False, "secret_file", f"editing `{path}` is blocked (sensitive file)")
        return GuardResult(True)
