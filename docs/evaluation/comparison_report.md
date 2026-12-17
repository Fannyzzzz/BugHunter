# BugHunter vs. Naive Baseline — 50-Task SWE-bench Lite Controlled Comparison

> **Controlled Setup**: Identical LLM (`kimi-k3.1-pro`, `temperature=0.6`), identical `base_commit` workspaces, and identical black-box SWE-bench `EvalHarness` (`FAIL_TO_PASS` + `PASS_TO_PASS`). Runs are therefore not bit-reproducible; compare aggregate rates, not single tasks.
> **Scope**: This is a historical summary of a custom 50-task subset, not an official full SWE-bench Lite leaderboard result. Raw model trajectories and patches are not included, so this report cannot be replayed offline from the public repository alone.
> - **Naive Baseline**: `search_code` + unpaginated `read_full_file` + raw un-gated `apply_edit` (no 150-line pagination, no `ast.parse` syntax gate, no `run_test` TDD loop, no circuit breaker).
> - **BugHunter**: 150-line paginated `read_file` + `micro_compact` + `Search/Replace` uniqueness & `ast.parse` gate + `RED -> GREEN` `run_test` loop + `3x` error-fingerprint circuit-breaker rollback (`max_steps=25`).

## 1. Core Four-Dimensional Comparison

| Dimension | Naive Baseline | BugHunter | Delta / Engineering Gain |
|---|---|---|---|
| **1. End-to-End Pass@1 (`Resolved Rate`)** | 9 / 50 (18.0%) | **27 / 50 (54.0%)** | **+36.0 pp** (+18 tasks) |
| **2. File Localization Hit Rate (`Hit@File`)** | 17 / 50 (34.0%) | **44 / 50 (88.0%)** | **+54.0 pp** |
| **3a. Single-Turn Avg Prompt Tokens** | 10,469 tokens/turn | **17,321 tokens/turn** | **+65.5% per-turn increase** |
| **3b. Peak Single-Turn Context Tokens** | 20,659 tokens | **23,238 tokens** | **+12.5% peak increase** |
| **3c. Avg Steps per Task (trajectory length)** | 5.96 | **16.44** | **+10.48 steps** |
| **3d. Total Cumulative Tokens per Task** | 63,599 | **289,257** | **+354.8% total increase** |
| **4. Final Patch Syntax / Apply Error Rate** | 0 / 50 (0.0%) | **0 / 50 (0.0%)** | **+0.0 pp** (0 AST gate saves) |

> **How to read rows 3a–3d**: per-turn prompt tokens (3a/3b) scale with how long the agent keeps working, because every additional step carries the accumulated tool history. A baseline that stops after ~6 steps therefore *looks* cheaper per turn; the fair cost picture is total tokens per task (3d) and tokens per resolved task (baseline: 353,327; BugHunter: 535,661). BugHunter's gain in Pass@1 is bought with more steps and more tokens, not with fewer.

## 2. Funnel & Guardrail Contribution Breakdown

| Funnel / Guardrail Metric | Naive Baseline | BugHunter |
|---|---|---|
| Bug Reproduction Confirmed (`RED` Failure Observed) | 0 / 50 (0.0%) | **47 / 50 (94.0%)** |
| Non-Empty Patch Produced | 18 / 50 | **48 / 50** |
| `ast.parse` Syntax Gate Intercepts (Prevented Disk Corruption) | N/A | **0** |
| Uniqueness Block Gate Intercepts (Prevented Blind Multi-Match) | N/A | **2** |
| Circuit-Breaker Rollbacks (`3x` Same Error Fingerprint) | N/A | **2 tasks (2 rollbacks, 0 recovered)** |
| Verification Guard Premature-Finish Rejections | N/A | **3 tasks** |

## 3. Repository-Level Comparison

| Repository | Tasks | Baseline Pass@1 | BugHunter File Hit | BugHunter Pass@1 |
|---|---|---|---|---|
| `pallets/flask` | 2 | 1 / 2 (50.0%) | 1 / 2 (50.0%) | **0 / 2 (0.0%)** |
| `pylint-dev/pylint` | 3 | 0 / 3 (0.0%) | 3 / 3 (100.0%) | **1 / 3 (33.3%)** |
| `pytest-dev/pytest` | 6 | 2 / 6 (33.3%) | 6 / 6 (100.0%) | **4 / 6 (66.7%)** |
| `sphinx-doc/sphinx` | 10 | 1 / 10 (10.0%) | 10 / 10 (100.0%) | **7 / 10 (70.0%)** |
| `sympy/sympy` | 29 | 5 / 29 (17.2%) | 24 / 29 (82.8%) | **15 / 29 (51.7%)** |
