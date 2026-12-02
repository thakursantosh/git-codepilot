"""Parse pytest / jest output into a structured report (the Test Agent's 'result parser')."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field


@dataclass
class TestReport:
    passed: bool
    exit_code: int
    n_passed: int = 0
    n_failed: int = 0
    n_errors: int = 0
    failures: list[str] = field(default_factory=list)
    setup_error: bool = False      # collection/import/no-tests problem, not a real test failure
    tail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        head = "PASSED" if self.passed else "FAILED"
        s = f"{head}: {self.n_passed} passed, {self.n_failed} failed, {self.n_errors} errors (exit {self.exit_code})"
        if self.setup_error:
            s += "\nNOTE: looks like a test *setup* problem (collection/import error or no tests ran)."
        if self.failures:
            s += "\nFailures:\n" + "\n".join(f"- {f}" for f in self.failures[:15])
        if not self.passed and self.tail:
            s += "\n--- output tail ---\n" + self.tail
        return s


def _num(pattern: str, text: str) -> int:
    m = re.search(pattern, text)
    return int(m.group(1)) if m else 0


def parse_test_output(output: str, exit_code: int) -> TestReport:
    n_passed = _num(r"(\d+) passed", output)
    n_failed = _num(r"(\d+) failed", output)
    n_errors = _num(r"(\d+) errors?", output)
    jest = re.search(r"Tests:\s+(?:(\d+) failed, )?(?:(\d+) passed)?", output)
    if jest and not (n_passed or n_failed):
        n_failed = int(jest.group(1) or 0)
        n_passed = int(jest.group(2) or 0)
    failures = [m.strip() for m in re.findall(r"^(?:FAILED|ERROR) (.+)$", output, re.M)]
    failures += [m.strip() for m in re.findall(r"^\s*● (.+)$", output, re.M)]
    assertion = re.findall(r"^E\s+(.+)$", output, re.M)
    if assertion and failures:
        failures.append("first assertion detail: " + assertion[0][:200])
    setup_error = exit_code in (2, 4, 5) or "no tests ran" in output.lower() \
        or "ModuleNotFoundError" in output or "ImportError" in output
    tail = "\n".join(output.strip().splitlines()[-25:])[:2500]
    return TestReport(exit_code == 0, exit_code, n_passed, n_failed, n_errors,
                      failures, setup_error and exit_code != 0, tail)
