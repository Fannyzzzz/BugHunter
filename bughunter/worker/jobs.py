"""RQ worker job handler bridging BugHunterRunner with PostgreSQL persistence and Redis Pub/Sub."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..agent import BugHunterRunner, SolveTask
from ..config import Config
from ..db import DatabaseManager, TaskRepository
from ..sandbox import normalize_repo_key
from .redis_bus import create_redis_connection, publish_task_event


def execute_repair_job(
    task_id: str,
    database_url: Optional[str] = None,
    redis_url: Optional[str] = None,
    sandbox_backend: str = "auto",
    *,
    config_override: Optional[Config] = None,
    db_manager: Optional[DatabaseManager] = None,
    redis_conn: Optional[Any] = None,
    llm_client: Optional[Any] = None,
    repo_venv_override: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute an isolated repair job inside an RQ worker process."""
    if config_override is not None:
        cfg = Config(
            cache_dir=config_override.cache_dir,
            repo_cache_dir=config_override.repo_cache_dir,
            repo_venv_dir=config_override.repo_venv_dir,
            runs_dir=config_override.runs_dir,
            workspaces_dir=config_override.workspaces_dir,
            trajectories_dir=config_override.trajectories_dir,
            predictions_dir=config_override.predictions_dir,
            eval_reports_dir=config_override.eval_reports_dir,
            sandbox_backend=sandbox_backend,
            database_url=config_override.database_url,
            redis_url=config_override.redis_url,
        )
    else:
        cfg = Config(sandbox_backend=sandbox_backend)
    if database_url:
        cfg.database_url = database_url
    if redis_url:
        cfg.redis_url = redis_url

    db = db_manager or DatabaseManager(cfg.database_url)
    r_conn = redis_conn or create_redis_connection(cfg.redis_url)
    repo = TaskRepository(db)

    task_row = repo.get_task(task_id, include_details=False)
    if task_row is None:
        return {"status": "not_found", "task_id": task_id}

    if not repo.mark_running(task_id):
        publish_task_event(r_conn, task_id, {"type": "done", "task_id": task_id, "status": "CANCELED"})
        return {"status": "CANCELED", "task_id": task_id}

    publish_task_event(r_conn, task_id, {"type": "status", "task_id": task_id, "status": "RUNNING"})

    def _on_event(ev: Dict[str, Any]) -> None:
        repo.record_runner_event(task_id, ev)
        publish_task_event(r_conn, task_id, ev)

    cfg.max_steps = int(task_row.get("max_steps") or cfg.max_steps)
    runner = BugHunterRunner(
        config=cfg,
        llm_client=llm_client,
        on_event=_on_event,
    )

    repo_venv = repo_venv_override
    if repo_venv is None:
        candidate_venv = cfg.repo_venv_dir / normalize_repo_key(task_row["repo"])
        if (candidate_venv / "bin" / "python3").exists():
            repo_venv = candidate_venv

    solve_res = runner.solve(
        SolveTask(
            instance_id=task_row["instance_id"],
            repo=task_row["repo"],
            base_commit=task_row["base_commit"],
            problem_statement=task_row["problem_statement"],
            repo_venv=repo_venv,
        )
    )

    updated = repo.complete_task(task_id, solve_res)
    final_status = updated["status"] if updated else solve_res.status.upper()
    publish_task_event(
        r_conn,
        task_id,
        {
            "type": "done",
            "task_id": task_id,
            "status": final_status,
            "steps_used": solve_res.steps_used,
            "rollback_count": solve_res.rollback_count,
            "changed_files": solve_res.changed_files,
        },
    )
    return updated or {"task_id": task_id, "status": final_status}
