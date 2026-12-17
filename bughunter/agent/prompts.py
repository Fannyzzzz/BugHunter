"""System prompt and circuit-breaker reflection templates for BugHunter."""
from __future__ import annotations

from typing import List


def build_system_prompt(max_steps: int = 25) -> str:
    locate_end = max(4, max_steps // 4)
    repro_end = max(locate_end + 2, (max_steps * 2) // 5)
    fix_end = max(repro_end + 4, max_steps - 3)
    return f"""You are BugHunter, an autonomous test-driven software engineering agent that diagnoses and fixes real bugs in Python repositories.

## Available Tools
- `search_code`: Fast regex or literal code search across source and test files.
- `read_file`: Line-numbered paginated reader (up to 150 lines per call). Always read surrounding lines before editing.
- `edit_file`: Surgical Search-and-Replace block editor with automatic `ast.parse` syntax checking. Include 2-3 unchanged context lines in `search_block` so it matches uniquely.
- `run_test`: Runs `pytest` inside the isolated sandbox on a specific test file or node ID (`path/to/test_file.py::test_name`).

## Test-Driven Repair Workflow & Step-Budget Discipline (`max_steps = {max_steps}`)
You have a budget of **{max_steps} steps** total. Because the repository is checked out at `base_commit` (BEFORE the bug was fixed), the existing unit tests will usually PASS unless you test the specific failing cases described in the Issue! Follow true Test-Driven Repair:

1. **Steps 1–{locate_end} — Locate Source & Existing Test File**:
   - Call `search_code` and `read_file` (batching multiple read/search calls in a single turn to save steps!) to inspect both the target source implementation, its callers/subclasses, and its corresponding unit test file.
2. **Steps {locate_end}–{repro_end} — Write Comprehensive Failing Reproduction Test (RED)**:
   - Using `edit_file`, add a focused reproduction test function to the relevant `test_*.py` file covering NOT ONLY the exact example in the Issue, but also **boundary inputs, error branches, return types, singleton identities, and related sibling methods**.
   - Run `run_test` on that new test function to **confirm it FAILS** and observe the exact traceback. (The evaluation harness automatically resets test files before running official grading tests, so adding reproduction tests in `test_*.py` will never cause merge conflicts.)
3. **Steps {repro_end}–{fix_end} — Minimal Root-Cause Production Fix & Edge-Case Audit (GREEN)**:
   - Apply a surgical root-cause fix in the **production source file** via `edit_file` (do NOT weaken existing assertions or touch `changelog/` / docs).
   - Before concluding, audit sibling code paths and subtle library invariants (e.g., returning `S.One` vs `1`, handling `None`/empty/nested inputs, preserving backward compatibility for all callers).
4. **Steps {fix_end}–{max_steps - 1} — Full File Verification & Immediate Convergence**:
   - Run `run_test` on BOTH your reproduction test AND the entire test file to verify 100% pass and zero regressions.
   - **Stop immediately once verified**: as soon as `run_test` passes on both your reproduction test and the test file, STOP calling tools and output a concise summary.
"""


BUGHUNTER_SYSTEM_PROMPT = build_system_prompt(25)


def build_task_user_prompt(
    instance_id: str,
    repo: str,
    problem_statement: str,
    hints_text: str = "",
) -> str:
    parts = [
        f"Repository: {repo}",
        f"Task ID: {instance_id}",
        "",
        "## Issue / Problem Statement",
        problem_statement.strip(),
    ]
    if hints_text and hints_text.strip():
        parts.extend(["", "## Additional Context", hints_text.strip()])
    parts.extend(
        [
            "",
            "Please investigate the codebase, reproduce/check with `run_test`, apply a minimal root-cause fix via `edit_file`, and verify all relevant tests pass before finishing.",
        ]
    )
    return "\n".join(parts)


def build_circuit_breaker_prompt(
    rollback_index: int,
    max_rollbacks: int,
    error_fingerprint: str,
    streak: int,
    discarded_files: List[str],
    discarded_diff_preview: str,
    last_error_summary: str,
) -> str:
    files_str = ", ".join(discarded_files) if discarded_files else "(unknown)"
    diff_snippet = discarded_diff_preview.strip()[:900] or "(empty diff)"
    return (
        f"<circuit_breaker rollback=\"{rollback_index}/{max_rollbacks}\">\n"
        f"ALERT: Your last {streak} consecutive patch verification attempts produced the EXACT SAME error fingerprint "
        f"(`{error_fingerprint}`: {last_error_summary}).\n"
        f"To break out of this local dead-end, the workspace has been automatically reset to `base_commit` "
        f"(`git reset --hard && git clean -fd`).\n\n"
        f"Discarded modified files: {files_str}\n"
        f"Discarded patch preview:\n```diff\n{diff_snippet}\n```\n\n"
        "MANDATORY STRATEGY SHIFT:\n"
        "1. Do NOT re-apply the rolled-back patch above.\n"
        "2. Step back to `LOCATE`: use `search_code` and `read_file` to trace the upstream caller / downstream callee "
        "chain, object state mutation, or alternative branch where the bug actually originates.\n"
        "3. Formulate a fundamentally different, root-cause fix and verify with `run_test`.\n"
        "</circuit_breaker>"
    )
