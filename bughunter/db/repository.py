"""Repository pattern encapsulating PostgreSQL CRUD, step-level logging, and SQL analytics."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select

from ..agent.runner import SolveResult
from .models import (
    CircuitBreakerEventModel,
    EvalCaseModel,
    EvalRunModel,
    RepairTaskModel,
    TaskStepLogModel,
    utc_now,
)
from .session import DatabaseManager


def _serialize_task(task: RepairTaskModel, include_details: bool = False) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "task_id": task.id,
        "instance_id": task.instance_id,
        "repo": task.repo,
        "base_commit": task.base_commit,
        "problem_statement": task.problem_statement,
        "max_steps": task.max_steps,
        "status": task.status,
        "rq_job_id": task.rq_job_id,
        "model_patch": task.model_patch,
        "changed_files": list(task.changed_files or []),
        "steps_used": task.steps_used,
        "rollback_count": task.rollback_count,
        "usage": {
            "prompt_tokens": task.prompt_tokens,
            "completion_tokens": task.completion_tokens,
            "total_tokens": task.total_tokens,
        },
        "duration_sec": task.duration_sec,
        "final_summary": task.final_summary,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }
    if include_details:
        payload["steps"] = [
            {
                "step_no": s.step_no,
                "phase": s.phase,
                "tool": s.tool_name,
                "args": s.tool_args,
                "tool_status": s.tool_status,
                "error_fingerprint": s.error_fingerprint,
                "consecutive_same_error": s.consecutive_same_error,
            }
            for s in task.step_logs
        ]
        payload["rollbacks"] = [
            {
                "step_no": cb.step_no,
                "rollback_index": cb.rollback_index,
                "error_fingerprint": cb.error_fingerprint,
                "discarded_files": cb.discarded_files,
            }
            for cb in task.circuit_breaker_events
        ]
    return payload


class TaskRepository:
    """Structured persistence over `repair_tasks`, `task_step_logs`, `circuit_breaker_events`, and `eval_runs`."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def create_task(
        self,
        repo: str,
        base_commit: str,
        problem_statement: str,
        instance_id: Optional[str] = None,
        hints_text: str = "",
        max_steps: int = 25,
        dedup_key: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        tid = task_id or uuid.uuid4().hex
        iid = instance_id or f"task_{tid[:10]}"
        with self.db.session_scope() as session:
            row = RepairTaskModel(
                id=tid,
                instance_id=iid,
                repo=repo,
                base_commit=base_commit,
                problem_statement=problem_statement,
                hints_text=hints_text,
                max_steps=max_steps,
                status="QUEUED",
                dedup_key=dedup_key,
            )
            session.add(row)
            session.flush()
            return _serialize_task(row, include_details=False)

    def attach_rq_job(self, task_id: str, rq_job_id: str) -> None:
        with self.db.session_scope() as session:
            row = session.get(RepairTaskModel, task_id)
            if row is not None:
                row.rq_job_id = rq_job_id

    def get_task(self, task_id: str, include_details: bool = True) -> Optional[Dict[str, Any]]:
        with self.db.session_scope() as session:
            row = session.get(RepairTaskModel, task_id)
            if row is None:
                return None
            return _serialize_task(row, include_details=include_details)

    def list_tasks(self, limit: int = 20, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.db.session_scope() as session:
            stmt = select(RepairTaskModel).order_by(RepairTaskModel.created_at.desc()).limit(limit)
            if status:
                stmt = stmt.where(RepairTaskModel.status == status.upper())
            rows = session.scalars(stmt).all()
            return [_serialize_task(r, include_details=False) for r in rows]

    def mark_running(self, task_id: str) -> bool:
        with self.db.session_scope() as session:
            row = session.get(RepairTaskModel, task_id)
            if row is None or row.status == "CANCELED":
                return False
            row.status = "RUNNING"
            return True

    def mark_canceled(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.db.session_scope() as session:
            row = session.get(RepairTaskModel, task_id)
            if row is None:
                return None
            if row.status in ("QUEUED", "RUNNING"):
                row.status = "CANCELED"
                row.finished_at = utc_now()
            return _serialize_task(row, include_details=False)

    def record_runner_event(self, task_id: str, event: Dict[str, Any]) -> None:
        etype = event.get("type")
        if etype not in ("tool_call", "circuit_breaker"):
            return
        with self.db.session_scope() as session:
            if etype == "tool_call":
                session.add(
                    TaskStepLogModel(
                        task_id=task_id,
                        step_no=int(event.get("step", 0)),
                        phase=str(event.get("phase", "")),
                        tool_name=str(event.get("tool", "")),
                        tool_args=dict(event.get("args") or {}),
                        tool_status=str(event.get("tool_status", "")),
                        error_fingerprint=str(event.get("error_fingerprint", "")),
                        consecutive_same_error=int(event.get("consecutive_same_error", 0)),
                    )
                )
            elif etype == "circuit_breaker":
                session.add(
                    CircuitBreakerEventModel(
                        task_id=task_id,
                        step_no=int(event.get("step", 0)),
                        rollback_index=int(event.get("rollback_index", 1)),
                        error_fingerprint=str(event.get("error_fingerprint", "")),
                        discarded_files=list(event.get("discarded_files") or []),
                    )
                )

    def complete_task(self, task_id: str, result: SolveResult) -> Optional[Dict[str, Any]]:
        status_map = {
            "solved": "SOLVED",
            "failed": "FAILED",
            "max_steps_exceeded": "MAX_STEPS_EXCEEDED",
            "error": "ERROR",
        }
        mapped_status = status_map.get(result.status, result.status.upper())
        with self.db.session_scope() as session:
            row = session.get(RepairTaskModel, task_id)
            if row is None:
                return None
            if row.status != "CANCELED":
                row.status = mapped_status
            row.model_patch = result.model_patch
            row.changed_files = list(result.changed_files)
            row.steps_used = result.steps_used
            row.rollback_count = result.rollback_count
            row.prompt_tokens = int(result.usage.get("prompt_tokens", 0))
            row.completion_tokens = int(result.usage.get("completion_tokens", 0))
            row.total_tokens = int(result.usage.get("total_tokens", 0))
            row.duration_sec = result.duration_sec
            row.final_summary = result.final_summary
            row.finished_at = utc_now()
            session.flush()
            return _serialize_task(row, include_details=True)

    def record_eval_summary(
        self,
        run_tag: str,
        model_name: str,
        summary: Dict[str, Any],
    ) -> int:
        with self.db.session_scope() as session:
            run_row = EvalRunModel(
                run_tag=run_tag,
                model_name=model_name,
                total_tasks=int(summary.get("total_tasks", 0)),
                resolved_tasks=int(summary.get("resolved_tasks", 0)),
                resolved_rate=float(summary.get("resolved_rate", 0.0)),
                avg_steps=float(summary.get("avg_steps", 0.0)),
                avg_total_tokens=int(summary.get("avg_total_tokens", 0)),
                failure_attribution=dict(summary.get("failure_attribution") or {}),
            )
            session.add(run_row)
            session.flush()
            for item in summary.get("tasks", []):
                session.add(
                    EvalCaseModel(
                        eval_run_id=run_row.id,
                        instance_id=str(item["instance_id"]),
                        repo=str(item["repo"]),
                        resolved=bool(item["resolved"]),
                        category=str(item.get("category", "")),
                        failure_reason=str(item.get("failure_reason", "")),
                        steps_used=int(item.get("steps_used", 0)),
                        duration_sec=float(item.get("duration_sec", 0.0)),
                    )
                )
            return int(run_row.id)

    def get_analytics_summary(self) -> Dict[str, Any]:
        with self.db.session_scope() as session:
            total = session.scalar(select(func.count(RepairTaskModel.id))) or 0
            by_status_rows = session.execute(
                select(RepairTaskModel.status, func.count(RepairTaskModel.id)).group_by(
                    RepairTaskModel.status
                )
            ).all()
            by_status = {str(st): int(cnt) for st, cnt in by_status_rows}

            avg_steps = session.scalar(select(func.avg(RepairTaskModel.steps_used))) or 0.0
            avg_tokens = session.scalar(select(func.avg(RepairTaskModel.total_tokens))) or 0.0

            tool_rows = session.execute(
                select(
                    TaskStepLogModel.tool_name,
                    TaskStepLogModel.tool_status,
                    func.count(TaskStepLogModel.id),
                ).group_by(TaskStepLogModel.tool_name, TaskStepLogModel.tool_status)
            ).all()
            tool_stats: Dict[str, Dict[str, int]] = {}
            for t_name, t_status, cnt in tool_rows:
                tool_stats.setdefault(str(t_name), {})[str(t_status)] = int(cnt)

            total_rollbacks = (
                session.scalar(select(func.count(CircuitBreakerEventModel.id))) or 0
            )
            solved = by_status.get("SOLVED", 0)
            return {
                "total_tasks": int(total),
                "solved_tasks": int(solved),
                "solve_rate": round(solved / max(1, int(total)), 4),
                "by_status": by_status,
                "avg_steps": round(float(avg_steps), 2),
                "avg_tokens": round(float(avg_tokens), 1),
                "total_circuit_breaker_events": int(total_rollbacks),
                "tool_status_distribution": tool_stats,
            }
