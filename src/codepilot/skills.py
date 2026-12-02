"""Skills: structured, reusable workflows selected per task type and injected at subagent spawn time."""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import TaskType


@dataclass
class Skill:
    name: str
    description: str
    instructions: str
    workflow_steps: list[str]
    example_prompts: list[str]
    forbidden_actions: list[str]
    checklists: dict[str, list[str]] = field(default_factory=dict)

    def to_prompt(self) -> str:
        out = [f"## SKILL: {self.name}", self.description, "", "### Instructions", self.instructions,
               "", "### Workflow (follow in order)"]
        out += [f"{i}. {s}" for i, s in enumerate(self.workflow_steps, 1)]
        for title, items in self.checklists.items():
            out += ["", f"### {title}"] + [f"- {x}" for x in items]
        out += ["", "### Forbidden actions"] + [f"- {x}" for x in self.forbidden_actions]
        out += ["", "### Example prompts this skill handles"] + [f'- "{x}"' for x in self.example_prompts]
        return "\n".join(out)

    def to_skill_md(self) -> str:
        """Export in the SKILL.md format used by DeepAgents' native skills directory."""
        return f"---\nname: {self.name.replace('_', '-')}\ndescription: {self.description}\n---\n\n{self.to_prompt()}\n"


BUG_FIX = Skill(
    name="bug_fix_skill",
    description="Fix a reported bug by reproducing it with a failing test first.",
    instructions="Reproduce the bug first by writing a failing test, then fix it so that test passes. "
                 "Never change production code before you have a failing reproduction (unless the bug "
                 "genuinely cannot be reproduced in a test — then say why).",
    workflow_steps=["reproduce: write a failing test that captures the report",
                    "localize: parse the stack trace / trace data flow to the faulty line",
                    "fix: make the smallest surgical edit that fixes the root cause",
                    "verify: new test passes and the existing suite still passes"],
    example_prompts=["Fix the null pointer when the cart is empty", "TypeError in parse_date for ISO strings"],
    forbidden_actions=["Deleting or weakening existing tests to make them pass",
                       "Wrapping the failure in a blanket try/except",
                       "Refactoring unrelated code"],
    checklists={
        "Debugging checklist": ["Can I reproduce it deterministically?", "What changed recently (git log -p on the file)?",
                                "What are the inputs at the failing line?", "Is the bug in the caller or the callee?",
                                "Are there other call sites with the same flaw?"],
        "Common bug patterns (Python)": ["None / missing-key access", "mutable default arguments", "off-by-one in slices/ranges",
                                         "integer vs float division", "late-binding closures in loops", "timezone-naive datetimes"],
        "Common bug patterns (JS/TS)": ["undefined property access", "== vs ===", "unawaited promises",
                                        "array mutation during iteration", "NaN comparisons"],
        "Stack trace parsing": ["Read bottom-up: the last frame is where it raised, the first project frame is usually the cause",
                                "Ignore site-packages frames unless the error is a misuse of that API",
                                "Note the exception type AND message — they usually name the bad value"],
    },
)

FEATURE = Skill(
    name="feature_addition_skill",
    description="Add a feature consistently with existing code patterns.",
    instructions="Understand existing patterns before adding new code: read at least one similar existing feature "
                 "end to end (code, tests, docs) and mirror its structure, naming and error handling.",
    workflow_steps=["explore_pattern: read similar existing features", "design: decide the interface and where code lives",
                    "implement: surgical edits following the pattern", "test: add tests for new behaviour + edge cases",
                    "document: update docstrings/README for the new behaviour"],
    example_prompts=["Add a --verbose flag to the CLI", "Support CSV export in the report module"],
    forbidden_actions=["Breaking public signatures without a compatibility shim", "Adding dependencies without need",
                       "Skipping documentation"],
    checklists={
        "Interface design checklist": ["Name matches neighbouring APIs", "Sensible defaults", "Errors are explicit and consistent",
                                       "Inputs validated at the boundary", "No hidden global state"],
        "Backward compatibility": ["Existing callers keep working", "New params are optional/keyword-only",
                                   "Deprecate rather than remove"],
    },
)

DEPENDENCY = Skill(
    name="dependency_update_skill",
    description="Upgrade a dependency safely.",
    instructions="Check the changelog between the current and target versions, update the manifest AND lockfile, "
                 "resolve conflicts, then run the full test suite. The sandbox has no network: edit manifests/lockfiles "
                 "and code by hand; never run installers.",
    workflow_steps=["check_changelog: list breaking changes between versions", "update: edit manifest + lockfile consistently",
                    "resolve_conflicts: adapt call sites to removed/renamed APIs", "test_all: run the full test suite"],
    example_prompts=["Bump requests from 2.28 to 2.32", "Upgrade lodash to 4.17.21"],
    forbidden_actions=["Running pip/npm/cargo installers", "Editing lockfiles without editing the manifest",
                       "Jumping multiple major versions without noting each breaking change"],
    checklists={
        "Breaking-change patterns — pip": ["removed/renamed kwargs", "dropped Python versions", "changed default behaviours", "yanked releases"],
        "Breaking-change patterns — npm": ["peerDependency bumps", "ESM-only packages", "removed Node versions", "changed default exports"],
        "Breaking-change patterns — cargo": ["feature-flag changes", "MSRV bumps", "trait bound changes", "semver-incompatible yanks"],
    },
)

DOCUMENTATION = Skill(
    name="documentation_skill",
    description="Write or fix documentation that matches the project's style.",
    instructions="Match the existing documentation style (tone, heading levels, docstring format). Include code examples "
                 "that actually run, and update the README if the public API changes.",
    workflow_steps=["read_existing: study current docs and style", "draft: write the change with examples",
                    "review_accuracy: check every claim and example against the code", "update_index: update README/TOC/links"],
    example_prompts=["Document the retry options in client.py", "README is missing install instructions"],
    forbidden_actions=["Documenting behaviour you did not verify in code", "Changing code logic in a docs task",
                       "Rewriting unrelated sections"],
)

CONFIG = Skill(
    name="config_change_skill",
    description="Make a minimal, reversible configuration change.",
    instructions="Locate the single source of truth for the setting, change only that, and verify the app/tests still load it.",
    workflow_steps=["locate: find where the setting is defined and consumed", "change: minimal edit",
                    "verify: tests/app startup still pass", "note: mention rollback in the PR"],
    example_prompts=["Raise the request timeout to 30s", "Fix CI python version mismatch"],
    forbidden_actions=["Touching .env / secret / key files", "Hard-coding values that belong in config"],
)

SKILL_FOR_TYPE = {
    TaskType.BUG_FIX: "bug_fix_skill",
    TaskType.FEATURE_ADDITION: "feature_addition_skill",
    TaskType.DEPENDENCY_UPDATE: "dependency_update_skill",
    TaskType.DOCUMENTATION: "documentation_skill",
    TaskType.CONFIG_CHANGE: "config_change_skill",
}


class SkillRegistry:
    def __init__(self) -> None:
        self._skills = {s.name: s for s in (BUG_FIX, FEATURE, DEPENDENCY, DOCUMENTATION, CONFIG)}

    def load(self, name: str) -> Skill:
        try:
            return self._skills[name]
        except KeyError:
            raise KeyError(f"unknown skill {name!r}; have {sorted(self._skills)}") from None

    def for_task_type(self, t: TaskType) -> Skill:
        return self.load(SKILL_FOR_TYPE[t])

    def export(self, directory) -> list[str]:
        from pathlib import Path
        out = []
        for s in self._skills.values():
            d = Path(directory) / s.name.replace("_", "-")
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(s.to_skill_md())
            out.append(str(d / "SKILL.md"))
        return out
