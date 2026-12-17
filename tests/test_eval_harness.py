"""Unit tests for Stage 4 black-box EvalHarness and failure root-cause reporting."""
from __future__ import annotations

import sys
from pathlib import Path

from git import Repo

from bughunter.config import Config
from bughunter.eval import (
    BenchmarkTask,
    EvalHarness,
    build_comparison_markdown,
    build_eval_summary,
    format_markdown_report,
)


VENV_ROOT = Path(sys.prefix)


def test_blackbox_eval_harness_detects_resolved_and_regression(tmp_path: Path) -> None:
    repo_dir = tmp_path / "eval_origin"
    repo_dir.mkdir()
    repo = Repo.init(str(repo_dir))
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "Eval Test")
        cw.set_value("user", "email", "eval@example.com")

    (repo_dir / "slug.py").write_text(
        "def slugify(text: str) -> str:\n"
        "    return text.lower().replace(' ', '-')\n",
        encoding="utf-8",
    )
    (repo_dir / "test_slug.py").write_text(
        "from slug import slugify\n\n"
        "def test_basic():\n"
        "    assert slugify('Hello World') == 'hello-world'\n",
        encoding="utf-8",
    )
    repo.index.add(["slug.py", "test_slug.py"])
    base_commit = repo.index.commit("Base commit").hexsha

    # Official hidden test_patch adds `test_strip_edges`
    (repo_dir / "test_slug.py").write_text(
        "from slug import slugify\n\n"
        "def test_basic():\n"
        "    assert slugify('Hello World') == 'hello-world'\n\n"
        "def test_strip_edges():\n"
        "    assert slugify('  Hello World  ') == 'hello-world'\n",
        encoding="utf-8",
    )
    test_patch = repo.git.diff(base_commit) + "\n"
    repo.git.checkout("--", ".")

    # Gold patch strips whitespace first
    (repo_dir / "slug.py").write_text(
        "def slugify(text: str) -> str:\n"
        "    return text.strip().lower().replace(' ', '-')\n",
        encoding="utf-8",
    )
    gold_patch = repo.git.diff(base_commit) + "\n"

    # Regression patch passes test_strip_edges by hardcoding, breaking PASS_TO_PASS if different input
    (repo_dir / "slug.py").write_text(
        "def slugify(text: str) -> str:\n"
        "    if text.startswith('  '):\n"
        "        return 'hello-world'\n"
        "    return 'broken'\n",
        encoding="utf-8",
    )
    regression_patch = repo.git.diff(base_commit) + "\n"
    repo.git.checkout("--", ".")

    btask = BenchmarkTask(
        instance_id="demo__slug-1",
        repo=str(repo_dir),
        base_commit=base_commit,
        version="1.0",
        problem_statement="slugify should strip leading/trailing spaces.",
        hints_text="",
        test_patch=test_patch,
        gold_patch=gold_patch,
        fail_to_pass=["test_slug.py::test_strip_edges"],
        pass_to_pass=["test_slug.py::test_basic"],
        test_files=["test_slug.py"],
        gold_delta_lines=2,
    )

    cfg = Config(
        cache_dir=tmp_path / ".cache",
        repo_cache_dir=tmp_path / ".cache" / "repos",
        repo_venv_dir=tmp_path / ".cache" / "venvs",
        runs_dir=tmp_path / "runs",
        workspaces_dir=tmp_path / "runs" / "workspaces",
        trajectories_dir=tmp_path / "runs" / "trajectories",
        predictions_dir=tmp_path / "runs" / "predictions",
        eval_reports_dir=tmp_path / "runs" / "eval_reports",
        sandbox_backend="local",
    )
    harness = EvalHarness(config=cfg, repo_venv_map={str(repo_dir): VENV_ROOT})

    # 1) Gold patch -> resolved=True
    out_gold = harness.evaluate_patch(btask, gold_patch)
    assert out_gold.resolved is True
    assert out_gold.fail_to_pass_ok is True
    assert out_gold.pass_to_pass_ok is True

    # 2) Regression patch -> f2p passes, p2p fails -> resolved=False (test_regression)
    out_reg = harness.evaluate_patch(btask, regression_patch)
    assert out_reg.resolved is False
    assert out_reg.fail_to_pass_ok is True
    assert out_reg.pass_to_pass_ok is False
    assert out_reg.failure_reason == "test_regression"

    # 3) Summary & Markdown report check
    summary = build_eval_summary(
        [btask],
        {btask.instance_id: out_reg},
        {
            btask.instance_id: {
                "status": "solved",
                "steps_used": 4,
                "duration_sec": 8.5,
                "usage": {"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600},
                "changed_files": ["slug.py"],
                "model_patch": regression_patch,
                "state": {"rollback_count": 1, "termination_rejections": 0},
            }
        },
    )
    assert summary["resolved_tasks"] == 0
    assert summary["funnel"]["file_localization_hits"] == 1
    assert summary["failure_attribution"] == {"test_regression": 1}
    assert summary["circuit_breaker"]["triggered_tasks"] == 1
    md = format_markdown_report(summary)
    assert "test_regression" in md

    comp = build_comparison_markdown(summary, summary)
    assert "Core Four-Dimensional Comparison" in comp


def test_eval_only_requires_cached_artifacts_without_calling_llm(tmp_path: Path, monkeypatch, capsys) -> None:
    import json
    from dataclasses import asdict

    from bughunter.cli import main

    task = BenchmarkTask(
        instance_id="demo__missing-cache",
        repo="owner/repo",
        base_commit="deadbeef",
        version="1.0",
        problem_statement="Demonstrate eval-only cache validation.",
        hints_text="",
        test_patch="",
        gold_patch="",
        fail_to_pass=[],
        pass_to_pass=[],
        test_files=[],
        gold_delta_lines=0,
    )
    dataset = tmp_path / "tasks.jsonl"
    dataset.write_text(json.dumps(asdict(task)) + "\n", encoding="utf-8")
    cfg = Config(
        cache_dir=tmp_path / ".cache",
        repo_cache_dir=tmp_path / ".cache" / "repos",
        repo_venv_dir=tmp_path / ".cache" / "venvs",
        runs_dir=tmp_path / "runs",
        workspaces_dir=tmp_path / "runs" / "workspaces",
        trajectories_dir=tmp_path / "runs" / "trajectories",
        predictions_dir=tmp_path / "runs" / "predictions",
        eval_reports_dir=tmp_path / "runs" / "eval_reports",
        dataset_path=dataset,
        sandbox_backend="local",
    )
    monkeypatch.setattr("bughunter.cli.Config", lambda **kwargs: cfg)

    def _unexpected_llm_client(*args, **kwargs):
        raise AssertionError("eval-only must not initialize an LLM when artifacts are missing")

    monkeypatch.setattr("bughunter.cli.OpenAIChatClient", _unexpected_llm_client)
    exit_code = main(["eval", "--dataset", str(dataset), "--eval-only", "--backend", "local"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "no LLM calls were made" in captured.err
    assert "demo__missing-cache.json" in captured.err
    assert "demo__missing-cache.patch" in captured.err
