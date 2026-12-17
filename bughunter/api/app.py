"""FastAPI asynchronous task gateway with Redis/RQ dispatch, GitHub Webhook, and SSE live streaming."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional, Tuple

from fastapi import FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, StreamingResponse

from ..config import Config
from ..db import DatabaseManager, TaskRepository
from ..worker import (
    TaskQueueManager,
    acquire_dedup_lock,
    compute_task_dedup_key,
    create_redis_connection,
    event_channel_name,
    read_event_history,
)
from .console import CONSOLE_HTML
from .schemas import CreateTaskRequest, HealthResponse, TaskSubmitResponse


TERMINAL_STATUSES = {"SOLVED", "FAILED", "MAX_STEPS_EXCEEDED", "CANCELED", "ERROR"}


def _verify_github_signature(secret: str, raw_body: bytes, signature_header: Optional[str]) -> bool:
    # Fail closed: an unconfigured webhook must never accept unsigned requests.
    if not secret:
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def create_app(
    config: Optional[Config] = None,
    db_manager: Optional[DatabaseManager] = None,
    redis_conn: Optional[Any] = None,
    local_dev: bool = False,
    local_step_delay_sec: float = 0.75,
) -> FastAPI:
    """Create a configured FastAPI application instance."""
    cfg = config or Config()
    local_runtime: Optional[Any] = None
    if local_dev:
        from .local_dev import LocalDevRuntime

        local_runtime = LocalDevRuntime(config=cfg, step_delay_sec=local_step_delay_sec)
        db_manager = local_runtime.db
        redis_conn = local_runtime.redis_conn

    state_holder: Dict[str, Any] = {
        "config": cfg,
        "db": db_manager,
        "redis": redis_conn,
        "local_runtime": local_runtime,
    }

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        if state_holder["db"] is None:
            state_holder["db"] = DatabaseManager(cfg.database_url)
        if state_holder["redis"] is None:
            state_holder["redis"] = create_redis_connection(cfg.redis_url)
        # Auto-initialize schema when database is reachable
        try:
            state_holder["db"].init_schema()
        except Exception:
            pass
        if state_holder["local_runtime"] is not None:
            state_holder["local_runtime"].start_background_worker()
        try:
            yield
        finally:
            if state_holder["local_runtime"] is not None:
                state_holder["local_runtime"].stop_background_worker()

    app = FastAPI(
        title="BugHunter Platform API",
        version="0.2.0",
        description="Asynchronous autonomous bug repair service backed by FastAPI + Redis/RQ + PostgreSQL + Docker Sandbox",
        lifespan=lifespan,
    )
    app.state.holder = state_holder

    def _deps() -> Tuple[Config, DatabaseManager, TaskRepository, Any, TaskQueueManager]:
        c: Config = app.state.holder["config"]
        db: DatabaseManager = app.state.holder["db"]
        r_conn: Any = app.state.holder["redis"]
        if db is None:
            db = DatabaseManager(c.database_url)
            app.state.holder["db"] = db
        if r_conn is None:
            r_conn = create_redis_connection(c.redis_url)
            app.state.holder["redis"] = r_conn
        repo = TaskRepository(db)
        q_mgr = TaskQueueManager(r_conn, default_timeout_sec=c.rq_job_timeout_sec)
        return c, db, repo, r_conn, q_mgr

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def live_console() -> HTMLResponse:
        return HTMLResponse(content=CONSOLE_HTML)

    @app.get("/api/v1/presets")
    def list_presets() -> Dict[str, Any]:
        c, _, _, _, _ = _deps()
        from .local_dev import ensure_demo_price_repo

        demo_repo, demo_sha = ensure_demo_price_repo(c.cache_dir)
        presets = [
            {
                "label": "🔥 [教学演练·4秒跑完·0 Token] 连续3轮同报错指纹触发熔断回滚 -> 换路径修复 (真实沙箱 pytest + git reset)",
                "instance_id": "demo__circuit_breaker",
                "repo": demo_repo,
                "base_commit": demo_sha,
                "problem_statement": "parse_price('$1,250.50') crashes with ValueError: could not convert string to float: '1,250.50'.",
                "simulate_mode": "circuit_breaker",
            },
            {
                "label": "⚡ [教学演练·2秒跑完·0 Token] 标准定位 -> 复现 -> 修改 -> 回归通过闭环",
                "instance_id": "demo__quick_fix",
                "repo": demo_repo,
                "base_commit": demo_sha,
                "problem_statement": "parse_price('$1,250.50') fails when thousand separators are present.",
                "simulate_mode": "quick_fix",
            },
            {
                "label": "🤖 [真实大模型 API 调用·约12秒] 在本地双模块仓库上真调 Kimi 修复价格千分位 Bug",
                "instance_id": "live_llm__price_bug",
                "repo": demo_repo,
                "base_commit": demo_sha,
                "problem_statement": "Calling `parse_price('$1,250.50')` raises `ValueError: could not convert string to float: '1,250.50'`. Fix the root cause without breaking `$42.00`.",
                "simulate_mode": None,
            },
            {
                "label": "🏆 [SWE-bench 真题·真实大模型·约40秒] sympy__sympy-20442 量纲转换最小二乘残差 Bug",
                "instance_id": "sympy__sympy-20442",
                "repo": "sympy/sympy",
                "base_commit": "1abbc0ac3e552cb184317194e5d5c5b9dd8fb640",
                "problem_statement": "convert_to(joule*second, joule) returns joule**(7/9) instead of leaving orthogonal unit combinations unchanged as joule*second.",
                "simulate_mode": None,
            },
        ]
        return {"presets": presets}

    @app.get("/healthz", response_model=HealthResponse)
    def healthz() -> HealthResponse:
        _, db, _, r_conn, q_mgr = _deps()
        pg_ok = db.ping()
        try:
            redis_ok = bool(r_conn.ping())
            depths = q_mgr.queue_depths()
        except Exception:
            redis_ok = False
            depths = {}
        overall = "ok" if (pg_ok and redis_ok) else "degraded"
        return HealthResponse(
            status=overall,
            postgres_ok=pg_ok,
            redis_ok=redis_ok,
            queue_depths=depths,
        )

    @app.post(
        "/api/v1/tasks",
        response_model=TaskSubmitResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def submit_task(req: CreateTaskRequest) -> TaskSubmitResponse:
        c, _, repo, r_conn, q_mgr = _deps()
        new_task_id = uuid.uuid4().hex
        dedup_key = compute_task_dedup_key(req.repo, req.base_commit, req.problem_statement)
        acquired, active_task_id = acquire_dedup_lock(
            r_conn,
            dedup_key=dedup_key,
            task_id=new_task_id,
            ttl_sec=c.dedup_ttl_sec,
        )
        if not acquired and active_task_id != new_task_id:
            existing = repo.get_task(active_task_id, include_details=False)
            if existing and existing["status"] in ("QUEUED", "RUNNING"):
                return TaskSubmitResponse(
                    task_id=existing["task_id"],
                    instance_id=existing["instance_id"],
                    status=existing["status"],
                    rq_job_id=existing.get("rq_job_id"),
                    deduplicated=True,
                )

        created = repo.create_task(
            task_id=new_task_id,
            instance_id=req.instance_id,
            repo=req.repo,
            base_commit=req.base_commit,
            problem_statement=req.problem_statement,
            hints_text=req.hints_text,
            max_steps=req.max_steps,
            dedup_key=dedup_key,
        )
        job_fn = None
        extra_kw: Optional[Dict[str, Any]] = None
        if app.state.holder.get("local_runtime") is not None:
            from .local_dev import execute_local_dev_job

            job_fn = execute_local_dev_job
            extra_kw = {
                "simulate_mode": req.simulate_mode,
                "step_delay_sec": app.state.holder["local_runtime"].step_delay_sec,
            }

        job_id = q_mgr.enqueue_repair_task(
            task_id=new_task_id,
            database_url=c.database_url,
            redis_url=c.redis_url,
            sandbox_backend=req.sandbox_backend,
            priority=req.priority,
            job_func=job_fn,
            extra_kwargs=extra_kw,
        )
        repo.attach_rq_job(new_task_id, job_id)
        return TaskSubmitResponse(
            task_id=new_task_id,
            instance_id=created["instance_id"],
            status="QUEUED",
            rq_job_id=job_id,
            deduplicated=False,
        )

    @app.get("/api/v1/tasks")
    def list_tasks(
        limit: int = Query(default=20, ge=1, le=100),
        task_status: Optional[str] = Query(default=None, alias="status"),
    ) -> Dict[str, Any]:
        _, _, repo, _, _ = _deps()
        items = repo.list_tasks(limit=limit, status=task_status)
        return {"count": len(items), "tasks": items}

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: str, include_details: bool = Query(default=True)) -> Dict[str, Any]:
        _, _, repo, _, _ = _deps()
        row = repo.get_task(task_id, include_details=include_details)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")
        return row

    @app.post("/api/v1/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> Dict[str, Any]:
        _, _, repo, _, q_mgr = _deps()
        existing = repo.get_task(task_id, include_details=False)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")
        q_mgr.cancel_job(existing.get("rq_job_id"))
        updated = repo.mark_canceled(task_id)
        return {"task_id": task_id, "status": updated["status"] if updated else "CANCELED"}

    @app.get("/api/v1/tasks/{task_id}/stream")
    async def stream_task_events(task_id: str) -> StreamingResponse:
        _, _, repo, r_conn, _ = _deps()
        task_row = repo.get_task(task_id, include_details=False)
        if task_row is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found")

        async def _event_generator() -> AsyncIterator[str]:
            # Subscribe BEFORE reading history so zero events slip between replay and live stream
            pubsub = r_conn.pubsub()
            pubsub.subscribe(event_channel_name(task_id))
            try:
                history = read_event_history(r_conn, task_id)
                seen_done = False
                for ev in history:
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev.get("type") == "done":
                        seen_done = True

                latest = repo.get_task(task_id, include_details=False)
                if seen_done or (latest and latest["status"] in TERMINAL_STATUSES):
                    if not seen_done and latest:
                        done_ev = {"type": "done", "task_id": task_id, "status": latest["status"]}
                        yield f"data: {json.dumps(done_ev, ensure_ascii=False)}\n\n"
                    return

                # Live Pub/Sub loop with non-blocking poll
                idle_ticks = 0
                while idle_ticks < 600:
                    msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
                    if msg and msg.get("data"):
                        raw = msg["data"]
                        text = (
                            raw.decode("utf-8", errors="replace")
                            if isinstance(raw, (bytes, bytearray))
                            else str(raw)
                        )
                        yield f"data: {text}\n\n"
                        try:
                            parsed = json.loads(text)
                            if parsed.get("type") == "done":
                                return
                        except ValueError:
                            pass
                        idle_ticks = 0
                    else:
                        idle_ticks += 1
                        await asyncio.sleep(0.1)
            finally:
                try:
                    pubsub.unsubscribe(event_channel_name(task_id))
                    pubsub.close()
                except Exception:
                    pass

        return StreamingResponse(_event_generator(), media_type="text/event-stream")

    @app.post("/api/v1/webhooks/github", status_code=status.HTTP_202_ACCEPTED)
    async def github_webhook(
        request: Request,
        x_github_event: str = Header(default="issue_comment"),
        x_hub_signature_256: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        c, _, _, _, _ = _deps()
        raw_body = await request.body()
        if not _verify_github_signature(c.github_webhook_secret, raw_body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid GitHub webhook HMAC signature")

        payload = json.loads(raw_body.decode("utf-8"))
        comment_body = str((payload.get("comment") or {}).get("body") or "")
        issue = payload.get("issue") or {}
        repo_full = str((payload.get("repository") or {}).get("full_name") or "")

        if x_github_event == "issue_comment" and "/bughunter fix" not in comment_body:
            return {"ignored": True, "reason": "Comment did not contain '/bughunter fix' trigger"}

        # Extract commit SHA from comment `commit=<sha>` or payload `base_commit`
        m_sha = re.search(r"commit=([0-9a-fA-F]{7,40})", comment_body)
        base_commit = m_sha.group(1) if m_sha else str(payload.get("base_commit") or "")
        if not repo_full or len(base_commit) < 6:
            raise HTTPException(
                status_code=400,
                detail="Webhook requires repository.full_name and base_commit (or 'commit=<sha>' in comment).",
            )

        title = str(issue.get("title") or "").strip()
        body = str(issue.get("body") or "").strip()
        issue_num = issue.get("number", "0")
        problem = f"{title}\n\n{body}".strip()
        instance_id = f"{repo_full.replace('/', '__')}-{issue_num}"

        submitted = submit_task(
            CreateTaskRequest(
                repo=repo_full,
                base_commit=base_commit,
                problem_statement=problem or "Fix issue reported via GitHub webhook.",
                instance_id=instance_id,
                priority="interactive",
            )
        )
        return submitted.model_dump()

    @app.get("/api/v1/analytics/summary")
    def analytics_summary() -> Dict[str, Any]:
        _, _, repo, _, _ = _deps()
        return repo.get_analytics_summary()

    return app


app = create_app(local_dev=os.environ.get("BUGHUNTER_LOCAL_DEV") == "1")
