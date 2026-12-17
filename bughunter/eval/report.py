"""Aggregate evaluation metrics, funnel telemetry, Baseline-vs-BugHunter comparison, and Markdown reporting."""
from __future__ import annotations

import collections
import json
from pathlib import Path
from typing import Any, Dict, List, Set

from ..agent.llm_client import default_temperature_for
from .harness import EvalOutcome
from .task_selector import BenchmarkTask


def _extract_patched_files(patch_text: str) -> Set[str]:
    files: Set[str] = set()
    for ln in (patch_text or "").splitlines():
        if ln.startswith("diff --git ") and " b/" in ln:
            files.add(ln.split(" b/")[-1].strip())
    return files


def classify_failure_root_cause(
    task: BenchmarkTask,
    outcome: EvalOutcome,
    traj: Dict[str, Any],
) -> str:
    if outcome.resolved:
        return "resolved"
    if traj.get("has_syntax_error"):
        return "syntax_error"
    if outcome.failure_reason == "empty_patch":
        if traj.get("status") == "max_steps_exceeded":
            return "max_steps_exceeded"
        return "empty_patch"
    if outcome.failure_reason.startswith(("patch_apply_error", "test_patch_conflict")):
        return "patch_conflict"
    if outcome.failure_reason == "timeout":
        return "timeout"
    if outcome.failure_reason == "test_regression":
        return "test_regression"

    gold_files = _extract_patched_files(task.gold_patch)
    model_files = _extract_patched_files(traj.get("model_patch", ""))
    if gold_files and not (gold_files & model_files):
        return "locate_miss"
    if traj.get("status") == "max_steps_exceeded":
        return "max_steps_exceeded"
    return "incomplete_fix"


def _did_achieve_reproduction(traj: Dict[str, Any]) -> bool:
    state = traj.get("state") or {}
    if state.get("reproduced"):
        return True
    for ev in traj.get("events", []):
        if ev.get("tool") == "run_test" and ev.get("tool_status") in ("failed", "error"):
            if ev.get("error_fingerprint"):
                return True
    for att in state.get("attempts", []):
        if att.get("test_status") in ("failed", "error") and att.get("error_fingerprint"):
            return True
    return False


def build_eval_summary(
    tasks: List[BenchmarkTask],
    outcomes: Dict[str, EvalOutcome],
    trajectories: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    total = len(tasks)
    resolved_count = 0
    file_hit_count = 0
    patch_generated_count = 0
    repro_achieved_count = 0
    syntax_error_count = 0

    total_steps = 0
    total_duration = 0.0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    total_llm_calls = 0
    total_peak_turn_prompt = 0

    cb_triggered = 0
    cb_total_rollbacks = 0
    cb_recovered = 0
    guard_triggered = 0
    ast_saves = 0
    uniqueness_saves = 0
    search_miss_hints = 0

    by_repo: Dict[str, Dict[str, int]] = collections.defaultdict(
        lambda: {"total": 0, "resolved": 0, "file_hits": 0}
    )
    failure_counts: Dict[str, int] = collections.Counter()
    per_task_rows: List[Dict[str, Any]] = []

    for task in tasks:
        iid = task.instance_id
        outcome = outcomes[iid]
        traj = trajectories.get(iid, {})
        state = traj.get("state", {})
        usage = traj.get("usage", {})
        gates = traj.get("gate_saves") or {}

        steps = int(traj.get("steps_used", 0))
        dur = float(traj.get("duration_sec", 0.0))
        rollbacks = int(state.get("rollback_count", 0))
        rejections = int(state.get("termination_rejections", 0))
        llm_calls = int(usage.get("llm_calls", 0)) or max(1, steps)
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        tt = int(usage.get("total_tokens", 0))
        peak_pt = int(traj.get("peak_turn_prompt_tokens", 0)) or round(pt / max(1, llm_calls))

        total_steps += steps
        total_duration += dur
        prompt_tokens += pt
        completion_tokens += ct
        total_tokens += tt
        total_llm_calls += llm_calls
        total_peak_turn_prompt += peak_pt

        ast_saves += int(gates.get("ast_syntax", 0))
        uniqueness_saves += int(gates.get("non_unique_match", 0))
        search_miss_hints += int(gates.get("search_not_found", 0))

        # Check events fallback if `gate_saves` wasn't pre-aggregated on older trajectories
        if not gates:
            for ev in traj.get("events", []):
                if ev.get("tool") == "edit_file" and ev.get("tool_status") == "error":
                    search_miss_hints += 1

        model_patch = str(traj.get("model_patch") or "")
        gold_files = _extract_patched_files(task.gold_patch)
        model_files = _extract_patched_files(model_patch)
        file_hit = bool(gold_files and (gold_files & model_files))
        has_patch = bool(model_patch.strip())
        repro_ok = _did_achieve_reproduction(traj)
        has_syn_err = bool(traj.get("has_syntax_error")) or outcome.failure_reason.startswith("patch_apply_error")

        by_repo[task.repo]["total"] += 1
        if file_hit:
            file_hit_count += 1
            by_repo[task.repo]["file_hits"] += 1
        if has_patch:
            patch_generated_count += 1
        if repro_ok:
            repro_achieved_count += 1
        if has_syn_err:
            syntax_error_count += 1
        if outcome.resolved:
            resolved_count += 1
            by_repo[task.repo]["resolved"] += 1

        if rollbacks > 0:
            cb_triggered += 1
            cb_total_rollbacks += rollbacks
            if outcome.resolved:
                cb_recovered += 1
        if rejections > 0:
            guard_triggered += 1

        category = classify_failure_root_cause(task, outcome, traj)
        if not outcome.resolved:
            failure_counts[category] += 1

        per_task_rows.append(
            {
                "instance_id": iid,
                "repo": task.repo,
                "resolved": outcome.resolved,
                "file_hit": file_hit,
                "reproduced": repro_ok,
                "has_syntax_error": has_syn_err,
                "agent_status": traj.get("status", "unknown"),
                "steps_used": steps,
                "rollbacks": rollbacks,
                "guard_rejections": rejections,
                "duration_sec": round(dur, 2),
                "eval_duration_sec": outcome.duration_sec,
                "total_tokens": tt,
                "avg_turn_prompt_tokens": round(pt / max(1, llm_calls)),
                "peak_turn_prompt_tokens": peak_pt,
                "changed_files": traj.get("changed_files", []),
                "category": category,
                "failure_reason": outcome.failure_reason,
            }
        )

    denom = max(1, total)
    avg_turn_pt = round(prompt_tokens / max(1, total_llm_calls))
    avg_peak_pt = round(total_peak_turn_prompt / denom)
    detected_models = [
        str(tr.get("model", ""))
        for tr in trajectories.values()
        if tr.get("model")
    ]
    primary_model = collections.Counter(detected_models).most_common(1)[0][0] if detected_models else "unknown"

    summary: Dict[str, Any] = {
        "model": primary_model,
        "total_tasks": total,
        "resolved_tasks": resolved_count,
        "resolved_rate": round(resolved_count / denom, 4),
        "avg_steps": round(total_steps / denom, 2),
        "avg_solve_duration_sec": round(total_duration / denom, 2),
        "avg_prompt_tokens": round(prompt_tokens / denom),
        "avg_completion_tokens": round(completion_tokens / denom),
        "avg_total_tokens": round(total_tokens / denom),
        "avg_turn_prompt_tokens": avg_turn_pt,
        "avg_peak_turn_prompt_tokens": avg_peak_pt,
        "funnel": {
            "file_localization_hits": file_hit_count,
            "file_localization_rate": round(file_hit_count / denom, 4),
            "reproduction_achieved_tasks": repro_achieved_count,
            "reproduction_rate": round(repro_achieved_count / denom, 4),
            "patch_generated_tasks": patch_generated_count,
            "patch_generated_rate": round(patch_generated_count / denom, 4),
            "syntax_error_tasks": syntax_error_count,
            "syntax_error_rate": round(syntax_error_count / denom, 4),
            "resolved_tasks": resolved_count,
            "resolved_rate": round(resolved_count / denom, 4),
        },
        "guardrails": {
            "ast_syntax_saves": ast_saves,
            "uniqueness_gate_saves": uniqueness_saves,
            "search_not_found_hints": search_miss_hints,
            "verification_guard_triggered_tasks": guard_triggered,
        },
        "circuit_breaker": {
            "triggered_tasks": cb_triggered,
            "total_rollbacks": cb_total_rollbacks,
            "trigger_rate": round(cb_triggered / denom, 4),
            "recovered_tasks": cb_recovered,
        },
        "verification_guard_triggered_tasks": guard_triggered,
        "by_repo": dict(by_repo),
        "failure_attribution": dict(failure_counts),
        "tasks": per_task_rows,
    }
    return summary


def format_markdown_report(summary: Dict[str, Any]) -> str:
    pct = summary["resolved_rate"] * 100.0
    funnel = summary.get("funnel") or {}
    guards = summary.get("guardrails") or {}
    cb = summary["circuit_breaker"]

    f_hit = funnel.get("file_localization_hits", 0)
    f_rate = funnel.get("file_localization_rate", 0.0) * 100.0
    rep_cnt = funnel.get("reproduction_achieved_tasks", 0)
    rep_rate = funnel.get("reproduction_rate", 0.0) * 100.0
    pg_cnt = funnel.get("patch_generated_tasks", 0)
    pg_rate = funnel.get("patch_generated_rate", 0.0) * 100.0
    syn_cnt = funnel.get("syntax_error_tasks", 0)
    syn_rate = funnel.get("syntax_error_rate", 0.0) * 100.0

    lines = [
        "# BugHunter — SWE-bench Lite Evaluation & Funnel Report",
        "",
        "## 1. End-to-End & Funnel Metrics",
        "",
        "| Stage / Metric | Result |",
        "|---|---|",
        f"| **1. File Localization Hit Rate (`Hit@File`)** | **{f_hit} / {summary['total_tasks']} ({f_rate:.1f}%)** |",
        f"| **2. Bug Reproduction Rate (RED Test Confirmed)** | **{rep_cnt} / {summary['total_tasks']} ({rep_rate:.1f}%)** |",
        f"| **3. Non-Empty Patch Generated Rate** | {pg_cnt} / {summary['total_tasks']} ({pg_rate:.1f}%) |",
        f"| **4. Final Patch Syntax / Apply Error Rate** | {syn_cnt} / {summary['total_tasks']} ({syn_rate:.1f}%) |",
        f"| **5. Black-Box Resolved Rate (`Pass@1`)** | **{summary['resolved_tasks']} / {summary['total_tasks']} ({pct:.1f}%)** |",
        f"| Average Steps Used | {summary['avg_steps']} |",
        f"| Average Solve Duration | {summary['avg_solve_duration_sec']}s |",
        f"| Single-Turn Avg / Peak Prompt Tokens | {summary.get('avg_turn_prompt_tokens', 0):,} / {summary.get('avg_peak_turn_prompt_tokens', 0):,} |",
        f"| Total Cumulative Tokens / Task | {summary['avg_total_tokens']:,} |",
        "",
        "## 2. Deterministic Guardrail & Circuit-Breaker Telemetry",
        "",
        "| Guardrail | Count / Impact |",
        "|---|---|",
        f"| `ast.parse` Syntax Gate Saves (Blocked Broken Writes) | {guards.get('ast_syntax_saves', 0)} |",
        f"| Uniqueness Block Gate Saves (Blocked Ambiguous Edits) | {guards.get('uniqueness_gate_saves', 0)} |",
        f"| `difflib` Closest-Snippet Self-Correction Hints | {guards.get('search_not_found_hints', 0)} |",
        f"| Circuit-Breaker Triggered Tasks (`3x` Same Error Fingerprint) | {cb['triggered_tasks']} ({cb['trigger_rate'] * 100:.1f}%), {cb['recovered_tasks']} recovered |",
        f"| Verification Guard Rejections (Blocked Unverified Finish) | {summary['verification_guard_triggered_tasks']} |",
        "",
        "## 3. Breakdown by Repository",
        "",
        "| Repository | File Hit / Total | Resolved / Total | Pass@1 |",
        "|---|---|---|---|",
    ]
    for repo, stats in sorted(summary["by_repo"].items()):
        tot = max(1, stats["total"])
        fh = stats.get("file_hits", 0)
        r_pct = (stats["resolved"] / tot) * 100.0
        fh_pct = (fh / tot) * 100.0
        lines.append(
            f"| `{repo}` | {fh} / {stats['total']} ({fh_pct:.1f}%) | "
            f"**{stats['resolved']} / {stats['total']}** | **{r_pct:.1f}%** |"
        )

    if summary["failure_attribution"]:
        lines.extend(
            [
                "",
                "## 4. Failure Root-Cause Attribution",
                "",
                "| Category | Count |",
                "|---|---|",
            ]
        )
        for cat, cnt in sorted(summary["failure_attribution"].items(), key=lambda x: (-x[1], x[0])):
            lines.append(f"| `{cat}` | {cnt} |")

    lines.extend(
        [
            "",
            "## 5. Per-Task Results",
            "",
            "| Instance ID | Repo | File Hit | Repro | Resolved | Steps | Rollbacks | Duration | Category |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for row in summary["tasks"]:
        mark = "PASS" if row["resolved"] else "FAIL"
        fh_mark = "Y" if row.get("file_hit") else "N"
        rp_mark = "Y" if row.get("reproduced") else "N"
        lines.append(
            f"| `{row['instance_id']}` | `{row['repo']}` | {fh_mark} | {rp_mark} | **{mark}** | "
            f"{row['steps_used']} | {row['rollbacks']} | {row['duration_sec']}s | `{row['category']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def build_comparison_markdown(
    baseline: Dict[str, Any],
    bughunter: Dict[str, Any],
) -> str:
    total = bughunter["total_tasks"]
    b_f = baseline.get("funnel") or {}
    h_f = bughunter.get("funnel") or {}
    h_g = bughunter.get("guardrails") or {}
    h_cb = bughunter.get("circuit_breaker") or {}

    b_pass = baseline["resolved_rate"] * 100.0
    h_pass = bughunter["resolved_rate"] * 100.0
    delta_pass = h_pass - b_pass

    b_hit = b_f.get("file_localization_rate", 0.0) * 100.0
    h_hit = h_f.get("file_localization_rate", 0.0) * 100.0

    b_syn = b_f.get("syntax_error_rate", 0.0) * 100.0
    h_syn = h_f.get("syntax_error_rate", 0.0) * 100.0

    b_turn_pt = max(1, baseline.get("avg_turn_prompt_tokens", 1))
    h_turn_pt = bughunter.get("avg_turn_prompt_tokens", 0)

    b_peak_pt = max(1, baseline.get("avg_peak_turn_prompt_tokens", 1))
    h_peak_pt = bughunter.get("avg_peak_turn_prompt_tokens", 0)

    b_steps = float(baseline.get("avg_steps", 0) or 0)
    h_steps = float(bughunter.get("avg_steps", 0) or 0)
    b_total_tok = int(baseline.get("avg_total_tokens", 0) or 0)
    h_total_tok = int(bughunter.get("avg_total_tokens", 0) or 0)

    model_label = str(bughunter.get("model") or baseline.get("model") or "kimi-k3.1-pro")
    if "/" in model_label:
        model_label = model_label.split("/", 1)[-1]
    temperature = default_temperature_for(model_label)

    def _token_delta_label(base: int, hunter: int, what: str) -> str:
        """Sign-aware wording: never call an increase a 'reduction' (and vice versa)."""
        delta = ((hunter - base) / max(1, base)) * 100.0
        if delta < 0:
            return f"**{delta:+.1f}% {what} reduction**"
        if delta > 0:
            return f"**{delta:+.1f}% {what} increase**"
        return f"**+0.0% {what} (unchanged)**"

    lines = [
        f"# BugHunter vs. Naive Baseline — {total}-Task SWE-bench Lite Controlled Comparison",
        "",
        f"> **Controlled Setup**: Identical LLM (`{model_label}`, `temperature={temperature}`), identical `base_commit` workspaces, and identical black-box SWE-bench `EvalHarness` (`FAIL_TO_PASS` + `PASS_TO_PASS`)."
        + ("  Runs are therefore not bit-reproducible; compare aggregate rates, not single tasks." if temperature else ""),
        "> - **Naive Baseline**: `search_code` + unpaginated `read_full_file` + raw un-gated `apply_edit` (no 150-line pagination, no `ast.parse` syntax gate, no `run_test` TDD loop, no circuit breaker).",
        "> - **BugHunter**: 150-line paginated `read_file` + `micro_compact` + `Search/Replace` uniqueness & `ast.parse` gate + `RED -> GREEN` `run_test` loop + `3x` error-fingerprint circuit-breaker rollback (`max_steps=25`).",
        "",
        "## 1. Core Four-Dimensional Comparison",
        "",
        "| Dimension | Naive Baseline | BugHunter | Delta / Engineering Gain |",
        "|---|---|---|---|",
        f"| **1. End-to-End Pass@1 (`Resolved Rate`)** | {baseline['resolved_tasks']} / {total} ({b_pass:.1f}%) | **{bughunter['resolved_tasks']} / {total} ({h_pass:.1f}%)** | **+{delta_pass:.1f} pp** (+{bughunter['resolved_tasks'] - baseline['resolved_tasks']} tasks) |",
        f"| **2. File Localization Hit Rate (`Hit@File`)** | {b_f.get('file_localization_hits', 0)} / {total} ({b_hit:.1f}%) | **{h_f.get('file_localization_hits', 0)} / {total} ({h_hit:.1f}%)** | **{h_hit - b_hit:+.1f} pp** |",
        f"| **3a. Single-Turn Avg Prompt Tokens** | {b_turn_pt:,} tokens/turn | **{h_turn_pt:,} tokens/turn** | {_token_delta_label(b_turn_pt, h_turn_pt, 'per-turn')} |",
        f"| **3b. Peak Single-Turn Context Tokens** | {b_peak_pt:,} tokens | **{h_peak_pt:,} tokens** | {_token_delta_label(b_peak_pt, h_peak_pt, 'peak')} |",
        f"| **3c. Avg Steps per Task (trajectory length)** | {b_steps:.2f} | **{h_steps:.2f}** | **{h_steps - b_steps:+.2f} steps** |",
        f"| **3d. Total Cumulative Tokens per Task** | {b_total_tok:,} | **{h_total_tok:,}** | {_token_delta_label(b_total_tok, h_total_tok, 'total')} |",
        f"| **4. Final Patch Syntax / Apply Error Rate** | {b_f.get('syntax_error_tasks', 0)} / {total} ({b_syn:.1f}%) | **{h_f.get('syntax_error_tasks', 0)} / {total} ({h_syn:.1f}%)** | **{h_syn - b_syn:+.1f} pp** ({h_g.get('ast_syntax_saves', 0)} AST gate saves) |",
        "",
        "> **How to read rows 3a–3d**: per-turn prompt tokens (3a/3b) scale with how long the agent keeps working, because every additional step carries the accumulated tool history. "
        f"A baseline that stops after ~{b_steps:.0f} steps therefore *looks* cheaper per turn; the fair cost picture is total tokens per task (3d) "
        f"and tokens per resolved task (baseline: {b_total_tok * total // max(1, baseline['resolved_tasks']):,}; BugHunter: {h_total_tok * total // max(1, bughunter['resolved_tasks']):,}). "
        "BugHunter's gain in Pass@1 is bought with more steps and more tokens, not with fewer.",
        "",
        "## 2. Funnel & Guardrail Contribution Breakdown",
        "",
        "| Funnel / Guardrail Metric | Naive Baseline | BugHunter |",
        "|---|---|---|",
        f"| Bug Reproduction Confirmed (`RED` Failure Observed) | 0 / {total} (0.0%) | **{h_f.get('reproduction_achieved_tasks', 0)} / {total} ({h_f.get('reproduction_rate', 0.0) * 100:.1f}%)** |",
        f"| Non-Empty Patch Produced | {b_f.get('patch_generated_tasks', 0)} / {total} | **{h_f.get('patch_generated_tasks', 0)} / {total}** |",
        f"| `ast.parse` Syntax Gate Intercepts (Prevented Disk Corruption) | N/A | **{h_g.get('ast_syntax_saves', 0)}** |",
        f"| Uniqueness Block Gate Intercepts (Prevented Blind Multi-Match) | N/A | **{h_g.get('uniqueness_gate_saves', 0)}** |",
        f"| Circuit-Breaker Rollbacks (`3x` Same Error Fingerprint) | N/A | **{h_cb.get('triggered_tasks', 0)} tasks ({h_cb.get('total_rollbacks', 0)} rollbacks, {h_cb.get('recovered_tasks', 0)} recovered)** |",
        f"| Verification Guard Premature-Finish Rejections | N/A | **{bughunter.get('verification_guard_triggered_tasks', 0)} tasks** |",
        "",
        "## 3. Repository-Level Comparison",
        "",
        "| Repository | Tasks | Baseline Pass@1 | BugHunter File Hit | BugHunter Pass@1 |",
        "|---|---|---|---|---|",
    ]
    all_repos = sorted(set(baseline.get("by_repo", {}).keys()) | set(bughunter.get("by_repo", {}).keys()))
    for repo in all_repos:
        bs = baseline.get("by_repo", {}).get(repo, {"total": 0, "resolved": 0})
        hs = bughunter.get("by_repo", {}).get(repo, {"total": 0, "resolved": 0, "file_hits": 0})
        tot = hs["total"] or bs["total"]
        bp = (bs["resolved"] / max(1, tot)) * 100.0
        hp = (hs["resolved"] / max(1, tot)) * 100.0
        hfh = (hs.get("file_hits", 0) / max(1, tot)) * 100.0
        lines.append(
            f"| `{repo}` | {tot} | {bs['resolved']} / {tot} ({bp:.1f}%) | "
            f"{hs.get('file_hits', 0)} / {tot} ({hfh:.1f}%) | **{hs['resolved']} / {tot} ({hp:.1f}%)** |"
        )
    lines.append("")
    return "\n".join(lines)


def write_eval_reports(
    summary: Dict[str, Any],
    out_dir: Path,
    prefix: str = "eval",
) -> Dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{prefix}_summary.json"
    md_path = out_dir / f"{prefix}_report.md"
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(format_markdown_report(summary), encoding="utf-8")
    return {"json": json_path, "markdown": md_path}
