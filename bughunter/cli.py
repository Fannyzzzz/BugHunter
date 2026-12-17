"""CLI entry point for BugHunter single-task repair, parallel SWE-bench evaluation, and service hosting."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .agent import BugHunterRunner, NaiveBaselineRunner, OpenAIChatClient, SolveTask
from .config import Config
from .eval import (
    BenchmarkTask,
    EvalHarness,
    EvalOutcome,
    build_comparison_markdown,
    build_eval_summary,
    load_benchmark_tasks,
    write_eval_reports,
)
from .sandbox import normalize_repo_key


_PRINT_LOCK = threading.Lock()


def _print_live_event(ev: Dict[str, Any]) -> None:
    etype = ev.get("type")
    if etype == "init":
        print(
            f"[Init] Task={ev['instance_id']} | Backend={ev['backend']} | Commit={ev['base_commit'][:10]}",
            flush=True,
        )
    elif etype == "tool_call":
        step = ev["step"]
        phase = ev["phase"]
        tool = ev["tool"]
        t_status = ev.get("tool_status", "")
        fp = ev.get("error_fingerprint", "")
        streak = ev.get("consecutive_same_error", 0)
        extra = f" | fp={fp} (streak={streak})" if fp else ""
        print(
            f"[Step {step:02d} | {phase:<9}] {tool}({json.dumps(ev.get('args', {}), ensure_ascii=False)[:90]}) "
            f"-> {t_status}{extra}",
            flush=True,
        )
    elif etype == "circuit_breaker":
        print(
            f"  !! [CIRCUIT BREAKER #{ev['rollback_index']}] 3x identical error fp={ev['error_fingerprint']} "
            f"-> git reset --hard (discarded: {ev['discarded_files']})",
            flush=True,
        )
    elif etype == "verification_guard_rejected":
        print(
            f"  !! [VERIFICATION GUARD] Premature finish rejected at step {ev['step']} "
            f"(dirty={ev['dirty_since_last_test']}, last_test={ev['last_test_status']!r})",
            flush=True,
        )
    elif etype == "error":
        print(f"  !! [ERROR] {ev.get('error')}", file=sys.stderr, flush=True)


def _cmd_solve(args: argparse.Namespace) -> int:
    problem = str(args.problem)
    if problem.startswith("@"):
        problem = Path(problem[1:]).read_text(encoding="utf-8")

    cfg = Config(
        sandbox_backend=args.backend,
        max_steps=args.max_steps,
    )
    client = OpenAIChatClient(model=args.model)
    runner = BugHunterRunner(
        config=cfg,
        llm_client=client,
        on_event=None if args.quiet else _print_live_event,
    )
    repo_venv = Path(args.repo_venv) if args.repo_venv else None
    if repo_venv is None:
        auto_venv = cfg.repo_venv_dir / normalize_repo_key(args.repo)
        if (auto_venv / "bin" / "python3").exists():
            repo_venv = auto_venv

    task = SolveTask(
        instance_id=args.id,
        repo=args.repo,
        base_commit=args.commit,
        problem_statement=problem,
        repo_venv=repo_venv,
    )
    result = runner.solve(task)

    print("\n=== BugHunter Result ===")
    print(f"Status        : {result.status}")
    print(f"Steps Used    : {result.steps_used}/{cfg.max_steps}")
    print(f"Rollbacks     : {result.rollback_count}")
    print(f"Changed Files : {result.changed_files}")
    print(f"Duration      : {result.duration_sec:.2f}s")
    print(f"Token Usage   : {result.usage}")
    print(f"Patch File    : {result.patch_path}")
    print(f"Trajectory    : {result.trajectory_path}")
    if result.final_summary:
        print(f"\nSummary:\n{result.final_summary}")
    return 0 if result.status == "solved" else 1


def _evaluate_mode_batch(
    mode: str,
    tasks: List[BenchmarkTask],
    cfg: Config,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    is_baseline = mode == "baseline"
    traj_dir = (cfg.runs_dir / "baseline_trajectories") if is_baseline else cfg.trajectories_dir
    pred_dir = (cfg.runs_dir / "baseline_predictions") if is_baseline else cfg.predictions_dir
    traj_dir.mkdir(parents=True, exist_ok=True)
    pred_dir.mkdir(parents=True, exist_ok=True)

    harness = EvalHarness(config=cfg)
    workers = max(1, int(args.workers or 1))
    label = "Naive Baseline" if is_baseline else f"BugHunter (max_steps={cfg.max_steps})"
    print(f"\n=== Running {label} on {len(tasks)} tasks (workers={workers}) ===", flush=True)

    def _run_single(idx: int, btask: BenchmarkTask) -> Tuple[str, EvalOutcome, Dict[str, Any]]:
        safe_id = btask.instance_id.replace("/", "__")
        t_path = traj_dir / f"{safe_id}.json"
        p_path = pred_dir / f"{safe_id}.patch"

        traj_data: Optional[Dict[str, Any]] = None
        model_patch = ""

        if (args.eval_only or args.resume or args.retry_failed) and t_path.is_file() and p_path.is_file():
            existing = json.loads(t_path.read_text(encoding="utf-8"))
            if args.eval_only:
                traj_data = existing
                model_patch = p_path.read_text(encoding="utf-8")
            elif args.retry_failed:
                # Re-use any already-resolved patches; re-run only unresolved/failed tasks
                cached_patch = p_path.read_text(encoding="utf-8")
                if cached_patch.strip():
                    cached_out = harness.evaluate_patch(btask, cached_patch)
                    if cached_out.resolved:
                        traj_data = existing
                        model_patch = cached_patch
            elif existing.get("status") != "error":
                traj_data = existing
                model_patch = p_path.read_text(encoding="utf-8")

        if traj_data is None:
            client = OpenAIChatClient(model=args.model)
            repo_venv = cfg.repo_venv_dir / normalize_repo_key(btask.repo)
            venv_opt = repo_venv if (repo_venv / "bin" / "python3").exists() else None
            stask = SolveTask(
                instance_id=btask.instance_id,
                repo=btask.repo,
                base_commit=btask.base_commit,
                problem_statement=btask.problem_statement,
                repo_venv=venv_opt,
            )
            if is_baseline:
                b_runner = NaiveBaselineRunner(config=cfg, llm_client=client, max_steps=6)
                res = b_runner.solve(stask, trajectories_dir=traj_dir, predictions_dir=pred_dir)
            else:
                local_cfg = Config(
                    sandbox_backend=cfg.sandbox_backend,
                    max_steps=cfg.max_steps,
                )
                local_cfg.trajectories_dir = traj_dir
                local_cfg.predictions_dir = pred_dir
                ev_cb = None if (args.quiet or workers > 1) else _print_live_event
                h_runner = BugHunterRunner(config=local_cfg, llm_client=client, on_event=ev_cb)
                res = h_runner.solve(stask)

            model_patch = res.model_patch
            traj_data = json.loads(res.trajectory_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]

        eval_out = harness.evaluate_patch(btask, model_patch)
        verdict = "RESOLVED" if eval_out.resolved else f"UNRESOLVED ({eval_out.failure_reason})"
        with _PRINT_LOCK:
            print(
                f"  [{mode.upper():9s} {idx:02d}/{len(tasks):02d}] {btask.instance_id:30s} -> {verdict:32s} "
                f"| steps={traj_data.get('steps_used', 0):2d} "
                f"| rb={traj_data.get('state', {}).get('rollback_count', 0)} "
                f"| solve={traj_data.get('duration_sec', 0)}s",
                flush=True,
            )
        return btask.instance_id, eval_out, traj_data

    outcomes: Dict[str, EvalOutcome] = {}
    trajectories: Dict[str, Dict[str, Any]] = {}

    if workers == 1:
        for i, t in enumerate(tasks, 1):
            iid, out, tr = _run_single(i, t)
            outcomes[iid] = out
            trajectories[iid] = tr
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_single, i, t) for i, t in enumerate(tasks, 1)]
            for fut in as_completed(futs):
                iid, out, tr = fut.result()
                outcomes[iid] = out
                trajectories[iid] = tr

    summary = build_eval_summary(tasks, outcomes, trajectories)
    prefix = "baseline" if is_baseline else "eval"
    paths = write_eval_reports(summary, cfg.eval_reports_dir, prefix=prefix)
    pct = summary["resolved_rate"] * 100.0
    f_pct = summary["funnel"]["file_localization_rate"] * 100.0
    print("------------------------------------------")
    print(f"[{label}] Resolved : {summary['resolved_tasks']} / {summary['total_tasks']} ({pct:.1f}%)")
    print(f"[{label}] File Hit : {summary['funnel']['file_localization_hits']} / {summary['total_tasks']} ({f_pct:.1f}%)")
    print(f"[{label}] Avg Steps: {summary['avg_steps']} | Turn Prompt Tokens: {summary['avg_turn_prompt_tokens']}")
    print(f"[{label}] Summary  : {paths['json']}")
    print(f"[{label}] Report   : {paths['markdown']}")
    print("------------------------------------------", flush=True)
    return summary


def _cmd_eval(args: argparse.Namespace) -> int:
    cfg = Config(
        sandbox_backend=args.backend,
        max_steps=args.max_steps,
    )
    dataset_path = Path(args.dataset) if args.dataset else cfg.dataset_path
    if not dataset_path.is_file():
        print(f"Error: Dataset file not found: {dataset_path}", file=sys.stderr)
        return 1

    tasks = load_benchmark_tasks(dataset_path, limit=args.limit)
    if args.instance_id:
        wanted = set(args.instance_id)
        tasks = [t for t in tasks if t.instance_id in wanted]
    if not tasks:
        print("No matching benchmark tasks to evaluate.", file=sys.stderr)
        return 1

    if args.eval_only:
        modes = ("baseline", "bughunter") if args.mode == "both" else (args.mode,)
        missing: List[str] = []
        for mode in modes:
            traj_dir = (
                cfg.runs_dir / "baseline_trajectories"
                if mode == "baseline"
                else cfg.trajectories_dir
            )
            pred_dir = (
                cfg.runs_dir / "baseline_predictions"
                if mode == "baseline"
                else cfg.predictions_dir
            )
            for btask in tasks:
                safe_id = btask.instance_id.replace("/", "__")
                for artifact in (traj_dir / f"{safe_id}.json", pred_dir / f"{safe_id}.patch"):
                    if not artifact.is_file():
                        missing.append(str(artifact))
        if missing:
            print(
                "Error: --eval-only requires cached trajectories and patches; "
                "no LLM calls were made.",
                file=sys.stderr,
            )
            print("Run without --eval-only first, or restore the matching artifacts:", file=sys.stderr)
            for artifact in missing[:10]:
                print(f"  - {artifact}", file=sys.stderr)
            if len(missing) > 10:
                print(f"  ... and {len(missing) - 10} more", file=sys.stderr)
            return 1

    baseline_summary: Optional[Dict[str, Any]] = None
    bughunter_summary: Optional[Dict[str, Any]] = None

    if args.mode in ("baseline", "both"):
        baseline_summary = _evaluate_mode_batch("baseline", tasks, cfg, args)
    if args.mode in ("bughunter", "both"):
        bughunter_summary = _evaluate_mode_batch("bughunter", tasks, cfg, args)

    # Auto-generate comparison_report.md whenever both summaries exist on disk
    base_json = cfg.eval_reports_dir / "baseline_summary.json"
    eval_json = cfg.eval_reports_dir / "eval_summary.json"
    if baseline_summary is None and base_json.is_file():
        baseline_summary = json.loads(base_json.read_text(encoding="utf-8"))
    if bughunter_summary is None and eval_json.is_file():
        bughunter_summary = json.loads(eval_json.read_text(encoding="utf-8"))

    if (
        baseline_summary is not None
        and bughunter_summary is not None
        and baseline_summary.get("total_tasks") == bughunter_summary.get("total_tasks")
    ):
        comp_md = build_comparison_markdown(baseline_summary, bughunter_summary)
        comp_path = cfg.eval_reports_dir / "comparison_report.md"
        comp_path.write_text(comp_md, encoding="utf-8")
        print(f"\n[Comparison Report] Saved side-by-side report -> {comp_path}", flush=True)

    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import os
    import uvicorn

    url = f"http://{args.host}:{args.port}"
    if args.local_dev:
        os.environ["BUGHUNTER_LOCAL_DEV"] = "1"
        print("================================================================", flush=True)
        print("  BugHunter Platform Console (--local-dev Zero-Docker Mode)", flush=True)
        print("  - Embedded SQLite (4 ORM tables) + FakeRedis (NX lock + Pub/Sub)", flush=True)
        print("  - 1-Slot Background RQ Worker Thread (demonstrates backpressure)", flush=True)
        print(f"  - Live Console : {url}", flush=True)
        print(f"  - Swagger Docs : {url}/docs", flush=True)
        print("================================================================", flush=True)
        if not args.reload:
            from .api import create_app

            uvicorn.run(
                create_app(local_dev=True),
                host=args.host,
                port=args.port,
            )
            return 0

    uvicorn.run(
        "bughunter.api.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    from rq import SimpleWorker, Worker
    from .db import DatabaseManager
    from .worker import (
        BATCH_EVAL_QUEUE_NAME,
        INTERACTIVE_QUEUE_NAME,
        create_redis_connection,
    )

    cfg = Config()
    db = DatabaseManager(cfg.database_url)
    db.init_schema()
    r_conn = create_redis_connection(cfg.redis_url)
    queues = [INTERACTIVE_QUEUE_NAME, BATCH_EVAL_QUEUE_NAME]
    worker_cls = SimpleWorker if args.simple else Worker
    w = worker_cls(queues, connection=r_conn)
    w.work(burst=args.burst)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    traj_file = Path(args.trajectory)
    if not traj_file.is_file():
        print(f"Error: Trajectory file not found: {traj_file}", file=sys.stderr)
        return 1
    data = json.loads(traj_file.read_text(encoding="utf-8"))
    print(f"Instance ID   : {data.get('instance_id')}")
    print(f"Repo @ Commit : {data.get('repo')} @ {str(data.get('base_commit', ''))[:10]}")
    print(f"Status        : {data.get('status')} ({data.get('steps_used')} steps, {data.get('duration_sec')}s)")
    print(f"Rollbacks     : {data.get('state', {}).get('rollback_count', 0)}")
    print(f"Gate Saves    : {data.get('gate_saves', {})}")
    print(f"Usage         : {data.get('usage')}")
    print("\nEvents:")
    for ev in data.get("events", []):
        _print_live_event(ev)
    patch = data.get("model_patch", "")
    if patch:
        print("\nGenerated Patch:")
        print(patch.rstrip())
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bughunter",
        description="BugHunter: Test-driven autonomous coding repair agent",
    )
    parser.add_argument("--version", action="store_true", help="Show version and exit")
    subparsers = parser.add_subparsers(dest="command")

    p_solve = subparsers.add_parser("solve", help="Solve a single bug repair task")
    p_solve.add_argument("--id", default="manual_task", help="Task instance ID")
    p_solve.add_argument("--repo", required=True, help="GitHub repo slug ('psf/requests') or local git repo path")
    p_solve.add_argument("--commit", required=True, help="Base commit SHA to check out")
    p_solve.add_argument("--problem", required=True, help="Issue description string or @path/to/issue.txt")
    p_solve.add_argument("--model", default=None, help="Override LLM model name")
    p_solve.add_argument("--backend", choices=["auto", "docker", "local"], default="auto")
    p_solve.add_argument("--max-steps", type=int, default=25)
    p_solve.add_argument("--repo-venv", default=None, help="Optional isolated virtualenv path for local backend")
    p_solve.add_argument("--quiet", action="store_true", help="Suppress live step output")

    p_eval = subparsers.add_parser("eval", help="Run SWE-bench Lite black-box evaluation")
    p_eval.add_argument("--mode", choices=["bughunter", "baseline", "both"], default="bughunter")
    p_eval.add_argument("--workers", type=int, default=1, help="Parallel task workers (e.g. 4)")
    p_eval.add_argument("--dataset", default=None, help="Path to benchmark JSONL (default data/swebench_lite_50.jsonl)")
    p_eval.add_argument("--limit", type=int, default=None, help="Evaluate first N tasks")
    p_eval.add_argument("--instance-id", nargs="*", default=None, help="Evaluate specific instance ID(s)")
    p_eval.add_argument("--model", default=None, help="Override LLM model name")
    p_eval.add_argument("--backend", choices=["auto", "docker", "local"], default="auto")
    p_eval.add_argument("--max-steps", type=int, default=25)
    p_eval.add_argument("--eval-only", action="store_true", help="Re-evaluate existing patches without calling LLM")
    p_eval.add_argument("--resume", action="store_true", help="Reuse already-solved non-error trajectories if present")
    p_eval.add_argument(
        "--retry-failed",
        action="store_true",
        help="Keep already-resolved tasks and re-run only unresolved/failed tasks with updated settings",
    )
    p_eval.add_argument("--quiet", action="store_true", help="Suppress per-step live logs")

    p_inspect = subparsers.add_parser("inspect", help="Inspect a saved trajectory JSON")
    p_inspect.add_argument("trajectory", help="Path to trajectory .json file")

    p_serve = subparsers.add_parser("serve", help="Start FastAPI asynchronous gateway server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port (default 8000)")
    p_serve.add_argument("--reload", action="store_true", help="Enable auto-reload in dev")
    p_serve.add_argument(
        "--local-dev",
        action="store_true",
        help="Run zero-Docker embedded platform (SQLite + FakeRedis + background RQ worker + live console)",
    )

    p_worker = subparsers.add_parser("worker", help="Start RQ background sandbox worker")
    p_worker.add_argument("--burst", action="store_true", help="Exit once queues are empty")
    p_worker.add_argument("--simple", action="store_true", help="Run in single-process SimpleWorker mode")

    args = parser.parse_args(argv)
    if args.version:
        print(f"bughunter {__version__}")
        return 0
    if args.command == "solve":
        return _cmd_solve(args)
    if args.command == "eval":
        return _cmd_eval(args)
    if args.command == "inspect":
        return _cmd_inspect(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "worker":
        return _cmd_worker(args)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
