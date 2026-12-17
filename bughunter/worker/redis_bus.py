"""Redis distributed idempotency locks (`SET NX EX`) and Pub/Sub + list real-time event bus."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Tuple


def create_redis_connection(redis_url: str) -> Any:
    import redis

    return redis.from_url(redis_url, decode_responses=False)


def compute_task_dedup_key(repo: str, base_commit: str, problem_statement: str) -> str:
    digest = hashlib.sha256(problem_statement.strip().encode("utf-8")).hexdigest()[:16]
    clean_repo = repo.strip().lower()
    short_sha = base_commit.strip()[:12].lower()
    return f"bughunter:dedup:{clean_repo}:{short_sha}:{digest}"


def acquire_dedup_lock(
    redis_conn: Any,
    dedup_key: str,
    task_id: str,
    ttl_sec: int = 3600,
) -> Tuple[bool, str]:
    """Atomically claim `dedup_key` via `SET NX EX`.

    Returns `(acquired, active_task_id)`. When `acquired` is False, `active_task_id`
    is the already-queued/running task ID so duplicate webhook deliveries stay idempotent.
    """
    created = redis_conn.set(dedup_key, task_id.encode("utf-8"), nx=True, ex=max(60, int(ttl_sec)))
    if created:
        return True, task_id
    existing = redis_conn.get(dedup_key)
    if isinstance(existing, (bytes, bytearray)):
        return False, existing.decode("utf-8", errors="replace")
    if existing is not None:
        return False, str(existing)
    return False, task_id


def release_dedup_lock(redis_conn: Any, dedup_key: str) -> None:
    if dedup_key:
        try:
            redis_conn.delete(dedup_key)
        except Exception:
            pass


def event_channel_name(task_id: str) -> str:
    return f"bughunter:events:{task_id}"


def event_history_key(task_id: str) -> str:
    return f"bughunter:event_history:{task_id}"


def publish_task_event(
    redis_conn: Any,
    task_id: str,
    event: Dict[str, Any],
    ttl_sec: int = 3600,
) -> None:
    """Append event to bounded history list (for late SSE joiners) and broadcast over Pub/Sub."""
    encoded = json.dumps(event, ensure_ascii=False).encode("utf-8")
    hist_key = event_history_key(task_id)
    pipe = redis_conn.pipeline()
    pipe.rpush(hist_key, encoded)
    pipe.ltrim(hist_key, -200, -1)
    pipe.expire(hist_key, ttl_sec)
    pipe.publish(event_channel_name(task_id), encoded)
    pipe.execute()


def read_event_history(redis_conn: Any, task_id: str) -> List[Dict[str, Any]]:
    raw_items = redis_conn.lrange(event_history_key(task_id), 0, -1) or []
    out: List[Dict[str, Any]] = []
    for item in raw_items:
        text = item.decode("utf-8", errors="replace") if isinstance(item, (bytes, bytearray)) else str(item)
        try:
            out.append(json.loads(text))
        except ValueError:
            continue
    return out
