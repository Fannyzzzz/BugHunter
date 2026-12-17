"""Asynchronous RQ worker queues, Redis dedup locks, and real-time event streaming."""
from __future__ import annotations

from .jobs import execute_repair_job
from .queues import BATCH_EVAL_QUEUE_NAME, INTERACTIVE_QUEUE_NAME, TaskQueueManager
from .redis_bus import (
    acquire_dedup_lock,
    compute_task_dedup_key,
    create_redis_connection,
    event_channel_name,
    event_history_key,
    publish_task_event,
    read_event_history,
    release_dedup_lock,
)

__all__ = [
    "INTERACTIVE_QUEUE_NAME",
    "BATCH_EVAL_QUEUE_NAME",
    "TaskQueueManager",
    "execute_repair_job",
    "create_redis_connection",
    "compute_task_dedup_key",
    "acquire_dedup_lock",
    "release_dedup_lock",
    "event_channel_name",
    "event_history_key",
    "publish_task_event",
    "read_event_history",
]
