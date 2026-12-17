"""PostgreSQL / SQLAlchemy 2.0 persistence layer for tasks, step trajectories, rollbacks, and evals."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


# Uses native PostgreSQL JSONB in production while remaining compatible with SQLite in unit tests
JSONVariant = JSON().with_variant(JSONB(), "postgresql")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class RepairTaskModel(Base):
    """Primary repair task lifecycle & result record."""

    __tablename__ = "repair_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(128), index=True)
    repo: Mapped[str] = mapped_column(String(255), index=True)
    base_commit: Mapped[str] = mapped_column(String(64))
    problem_statement: Mapped[str] = mapped_column(Text)
    hints_text: Mapped[str] = mapped_column(Text, default="")
    max_steps: Mapped[int] = mapped_column(Integer, default=25)

    status: Mapped[str] = mapped_column(String(32), index=True, default="QUEUED")
    rq_job_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    dedup_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)

    model_patch: Mapped[str] = mapped_column(Text, default="")
    changed_files: Mapped[List[str]] = mapped_column(JSONVariant, default=list)
    steps_used: Mapped[int] = mapped_column(Integer, default=0)
    rollback_count: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_sec: Mapped[float] = mapped_column(Float, default=0.0)
    final_summary: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    step_logs: Mapped[List["TaskStepLogModel"]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskStepLogModel.id",
    )
    circuit_breaker_events: Mapped[List["CircuitBreakerEventModel"]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="CircuitBreakerEventModel.id",
    )


class TaskStepLogModel(Base):
    """Granular step-level tool execution & fingerprint trajectory stored in JSONB."""

    __tablename__ = "task_step_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("repair_tasks.id", ondelete="CASCADE"),
        index=True,
    )
    step_no: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(32), index=True)
    tool_name: Mapped[str] = mapped_column(String(64), index=True)
    tool_args: Mapped[Dict[str, Any]] = mapped_column(JSONVariant, default=dict)
    tool_status: Mapped[str] = mapped_column(String(32), default="")
    error_fingerprint: Mapped[str] = mapped_column(String(32), default="")
    consecutive_same_error: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    task: Mapped[RepairTaskModel] = relationship(back_populates="step_logs")


class CircuitBreakerEventModel(Base):
    """Audit trail whenever 3 consecutive identical error fingerprints trigger a git reset."""

    __tablename__ = "circuit_breaker_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("repair_tasks.id", ondelete="CASCADE"),
        index=True,
    )
    step_no: Mapped[int] = mapped_column(Integer)
    rollback_index: Mapped[int] = mapped_column(Integer)
    error_fingerprint: Mapped[str] = mapped_column(String(32))
    discarded_files: Mapped[List[str]] = mapped_column(JSONVariant, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    task: Mapped[RepairTaskModel] = relationship(back_populates="circuit_breaker_events")


class EvalRunModel(Base):
    """SWE-bench benchmark batch metadata for A/B prompt & model version tracking."""

    __tablename__ = "eval_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_tag: Mapped[str] = mapped_column(String(64), index=True)
    model_name: Mapped[str] = mapped_column(String(128))
    total_tasks: Mapped[int] = mapped_column(Integer)
    resolved_tasks: Mapped[int] = mapped_column(Integer)
    resolved_rate: Mapped[float] = mapped_column(Float)
    avg_steps: Mapped[float] = mapped_column(Float)
    avg_total_tokens: Mapped[int] = mapped_column(Integer)
    failure_attribution: Mapped[Dict[str, int]] = mapped_column(JSONVariant, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    cases: Mapped[List["EvalCaseModel"]] = relationship(
        back_populates="eval_run",
        cascade="all, delete-orphan",
    )


class EvalCaseModel(Base):
    """Per-instance outcome within an `EvalRunModel` batch."""

    __tablename__ = "eval_cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    eval_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("eval_runs.id", ondelete="CASCADE"),
        index=True,
    )
    instance_id: Mapped[str] = mapped_column(String(128), index=True)
    repo: Mapped[str] = mapped_column(String(255))
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    category: Mapped[str] = mapped_column(String(64), default="")
    failure_reason: Mapped[str] = mapped_column(String(255), default="")
    steps_used: Mapped[int] = mapped_column(Integer, default=0)
    duration_sec: Mapped[float] = mapped_column(Float, default=0.0)

    eval_run: Mapped[EvalRunModel] = relationship(back_populates="cases")
