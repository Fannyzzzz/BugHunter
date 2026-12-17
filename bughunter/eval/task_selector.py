"""SWE-bench Lite lightweight pure-Python task selector and dataset loader."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


PREFERRED_PURE_PYTHON_REPOS = (
    "psf/requests",
    "pallets/flask",
    "pytest-dev/pytest",
    "pylint-dev/pylint",
    "sphinx-doc/sphinx",
    "sympy/sympy",
)


@dataclass
class BenchmarkTask:
    instance_id: str
    repo: str
    base_commit: str
    version: str
    problem_statement: str
    hints_text: str
    test_patch: str
    gold_patch: str
    fail_to_pass: List[str] = field(default_factory=list)
    pass_to_pass: List[str] = field(default_factory=list)
    test_files: List[str] = field(default_factory=list)
    gold_delta_lines: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_raw_row(cls, row: Dict[str, Any]) -> "BenchmarkTask":
        f2p_raw = row.get("FAIL_TO_PASS", row.get("fail_to_pass", []))
        p2p_raw = row.get("PASS_TO_PASS", row.get("pass_to_pass", []))
        f2p = json.loads(f2p_raw) if isinstance(f2p_raw, str) else list(f2p_raw or [])
        p2p = json.loads(p2p_raw) if isinstance(p2p_raw, str) else list(p2p_raw or [])
        gold_patch = str(row.get("patch") or row.get("gold_patch") or "")
        test_patch = str(row.get("test_patch") or "")

        test_files = row.get("test_files")
        if not isinstance(test_files, list):
            test_files = [
                ln.split(" b/")[-1].strip()
                for ln in test_patch.splitlines()
                if ln.startswith("diff --git ") and " b/" in ln
            ]

        delta = row.get("gold_delta_lines")
        if not isinstance(delta, int):
            delta = sum(
                1
                for ln in gold_patch.splitlines()
                if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))
            )

        return cls(
            instance_id=str(row["instance_id"]),
            repo=str(row["repo"]),
            base_commit=str(row["base_commit"]),
            version=str(row.get("version") or ""),
            problem_statement=str(row["problem_statement"]),
            hints_text=str(row.get("hints_text") or ""),
            test_patch=test_patch,
            gold_patch=gold_patch,
            fail_to_pass=[str(x) for x in f2p],
            pass_to_pass=[str(x) for x in p2p],
            test_files=test_files,
            gold_delta_lines=delta,
        )


def select_candidate_tasks(
    all_rows_jsonl: Path,
    max_patch_files: int = 2,
    max_delta_lines: int = 40,
) -> List[BenchmarkTask]:
    """Filter SWE-bench Lite for pure-Python, fast-unit-test, 1..2 file tasks."""
    rows = [
        json.loads(ln)
        for ln in all_rows_jsonl.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    candidates: List[BenchmarkTask] = []
    for row in rows:
        repo = str(row.get("repo") or "")
        if repo not in PREFERRED_PURE_PYTHON_REPOS:
            continue
        ver = str(row.get("version") or "")
        # Skip Python 2 / pre-modern commits that cannot run cleanly on Python 3.9+
        if repo == "psf/requests" and ver == "0.14":
            continue
        if repo == "sympy/sympy":
            try:
                ver_tuple = tuple(int(x) for x in ver.split(".")[:2])
                if ver_tuple < (1, 5):
                    continue
            except ValueError:
                continue
        if repo == "pytest-dev/pytest":
            try:
                ver_tuple = tuple(int(x) for x in ver.split(".")[:2])
                if ver_tuple < (4, 6):
                    continue
            except ValueError:
                continue

        task = BenchmarkTask.from_raw_row(row)
        src_files = [
            ln.split(" b/")[-1].strip()
            for ln in task.gold_patch.splitlines()
            if ln.startswith("diff --git ")
        ]
        if not (1 <= len(src_files) <= max_patch_files):
            continue
        if not (1 <= task.gold_delta_lines <= max_delta_lines):
            continue
        if not task.fail_to_pass:
            continue
        candidates.append(task)
    return candidates


def load_benchmark_tasks(jsonl_path: Path, limit: Optional[int] = None) -> List[BenchmarkTask]:
    tasks = [
        BenchmarkTask.from_raw_row(json.loads(ln))
        for ln in jsonl_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    return tasks[:limit] if limit is not None else tasks


def save_benchmark_tasks(tasks: List[BenchmarkTask], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        for t in tasks:
            fh.write(json.dumps(t.to_dict(), ensure_ascii=False) + "\n")
