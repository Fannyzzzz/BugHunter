"""SWE-bench Lite task selection, isolated black-box harness, and evaluation reporting."""
from __future__ import annotations

from .harness import EvalHarness, EvalOutcome, resolve_pytest_nodes
from .report import (
    build_comparison_markdown,
    build_eval_summary,
    classify_failure_root_cause,
    format_markdown_report,
    write_eval_reports,
)
from .task_selector import (
    BenchmarkTask,
    load_benchmark_tasks,
    save_benchmark_tasks,
    select_candidate_tasks,
)

__all__ = [
    "BenchmarkTask",
    "load_benchmark_tasks",
    "save_benchmark_tasks",
    "select_candidate_tasks",
    "EvalHarness",
    "EvalOutcome",
    "resolve_pytest_nodes",
    "build_comparison_markdown",
    "build_eval_summary",
    "classify_failure_root_cause",
    "format_markdown_report",
    "write_eval_reports",
]
