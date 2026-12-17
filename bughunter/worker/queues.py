"""RQ priority queues providing container-concurrency backpressure and job timeout recovery."""
from __future__ import annotations

from typing import Any, Dict, Optional

from rq import Queue, Retry
from rq.job import Job


INTERACTIVE_QUEUE_NAME = "bughunter:interactive"
BATCH_EVAL_QUEUE_NAME = "bughunter:batch_eval"


class TaskQueueManager:
    """Manages high-priority interactive repair and low-priority batch evaluation RQ queues."""

    def __init__(
        self,
        redis_conn: Any,
        default_timeout_sec: int = 300,
    ) -> None:
        self.redis_conn = redis_conn
        self.default_timeout_sec = default_timeout_sec
        self.interactive_queue = Queue(
            INTERACTIVE_QUEUE_NAME,
            connection=redis_conn,
            default_timeout=default_timeout_sec,
        )
        self.batch_queue = Queue(
            BATCH_EVAL_QUEUE_NAME,
            connection=redis_conn,
            default_timeout=default_timeout_sec,
        )

    def enqueue_repair_task(
        self,
        task_id: str,
        database_url: str,
        redis_url: str,
        sandbox_backend: str = "auto",
        priority: str = "interactive",
        retry_max: int = 2,
        job_func: Optional[Any] = None,
        extra_kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        from .jobs import execute_repair_job

        target_fn = job_func or execute_repair_job
        queue = self.batch_queue if priority == "batch" else self.interactive_queue
        retry_policy = Retry(max=retry_max, interval=[10, 30]) if retry_max > 0 else None
        job_kwargs: Dict[str, Any] = {
            "task_id": task_id,
            "database_url": database_url,
            "redis_url": redis_url,
            "sandbox_backend": sandbox_backend,
        }
        if extra_kwargs:
            job_kwargs.update(extra_kwargs)
        job = queue.enqueue(
            target_fn,
            kwargs=job_kwargs,
            job_timeout=self.default_timeout_sec,
            retry=retry_policy,
        )
        return str(job.id)

    def cancel_job(self, rq_job_id: Optional[str]) -> bool:
        if not rq_job_id:
            return False
        try:
            job = Job.fetch(rq_job_id, connection=self.redis_conn)
            job.cancel()
            return True
        except Exception:
            return False

    def queue_depths(self) -> Dict[str, int]:
        return {
            INTERACTIVE_QUEUE_NAME: len(self.interactive_queue),
            BATCH_EVAL_QUEUE_NAME: len(self.batch_queue),
        }
