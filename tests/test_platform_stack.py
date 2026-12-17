"""Full-stack integration tests for FastAPI + Redis/RQ + PostgreSQL/SQLAlchemy + SSE + Webhook."""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import fakeredis
from fastapi.testclient import TestClient
from git import Repo
from rq import SimpleWorker

from bughunter.agent import LLMResponse
from bughunter.api import create_app
from bughunter.config import Config
from bughunter.db import DatabaseManager, TaskRepository
from bughunter.worker import INTERACTIVE_QUEUE_NAME, TaskQueueManager, execute_repair_job


VENV_ROOT = Path(sys.prefix)


class _DeterministicFixClient:
    name = "mock-platform-model"

    def __init__(self) -> None:
        self.turn = 0
        self.total_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "llm_calls": 0,
        }

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        timeout: float = 45.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        self.turn += 1
        steps: Dict[int, Tuple[str, List[Tuple[str, Dict[str, Any]]]]] = {
            1: (
                "Read source and reproduce failing test.",
                [
                    ("read_file", {"path": "adder.py", "start_line": 1, "end_line": 20}),
                    ("run_test", {"target": "test_adder.py"}),
                ],
            ),
            2: (
                "Patch subtraction bug in adder.py and re-verify.",
                [
                    (
                        "edit_file",
                        {
                            "path": "adder.py",
                            "search_block": "def add(a, b):\n    return a - b",
                            "replace_block": "def add(a, b):\n    return a + b",
                        },
                    ),
                    ("run_test", {"target": "test_adder.py"}),
                ],
            ),
            3: ("Fixed `add` in adder.py and verified `test_adder.py` passes.", []),
        }
        content, calls = steps.get(self.turn, ("Done.", []))
        tcs = [
            {
                "id": f"call_{self.turn}_{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            for i, (name, args) in enumerate(calls, 1)
        ]
        msg: Dict[str, Any] = {"role": "assistant", "content": content}
        if tcs:
            msg["tool_calls"] = tcs

        self.total_usage["prompt_tokens"] += 200
        self.total_usage["completion_tokens"] += 50
        self.total_usage["total_tokens"] += 250
        self.total_usage["llm_calls"] += 1
        return LLMResponse(
            content=content,
            tool_calls=tcs,
            assistant_message=msg,
            usage={"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
        )


def _make_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True)
    r = Repo.init(str(repo_dir))
    with r.config_writer() as cw:
        cw.set_value("user", "name", "Platform Bot")
        cw.set_value("user", "email", "bot@example.com")
    (repo_dir / "adder.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo_dir / "test_adder.py").write_text(
        "from adder import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    r.index.add(["adder.py", "test_adder.py"])
    return r.index.commit("Buggy add commit").hexsha


def test_fastapi_rq_postgres_sse_and_idempotency_end_to_end(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo_adder"
    base_commit = _make_git_repo(repo_dir)

    db_file = tmp_path / "bughunter_test.sqlite3"
    db_url = f"sqlite:///{db_file}"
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
        database_url=db_url,
        github_webhook_secret="topsecret123",
    )

    db = DatabaseManager(db_url)
    db.init_schema()
    fake_redis = fakeredis.FakeRedis()
    app = create_app(config=cfg, db_manager=db, redis_conn=fake_redis)

    with TestClient(app) as client:
        # 1) Health check reports DB + Redis OK and 0 queued jobs
        health = client.get("/healthz").json()
        assert health["status"] == "ok"
        assert health["postgres_ok"] is True
        assert health["redis_ok"] is True
        assert health["queue_depths"][INTERACTIVE_QUEUE_NAME] == 0

        # 2) Submit repair task -> 202 Accepted + queued in RQ
        req_body = {
            "repo": str(repo_dir),
            "base_commit": base_commit,
            "problem_statement": "add(2, 3) returns -1 instead of 5.",
            "instance_id": "demo__adder-1",
            "sandbox_backend": "local",
        }
        r1 = client.post("/api/v1/tasks", json=req_body)
        assert r1.status_code == 202
        sub1 = r1.json()
        task_id = sub1["task_id"]
        assert sub1["status"] == "QUEUED"
        assert sub1["deduplicated"] is False
        assert sub1["rq_job_id"]

        # 3) Duplicate submission hits Redis `SET NX EX` lock -> returns same task_id without re-enqueuing!
        r2 = client.post("/api/v1/tasks", json=req_body)
        assert r2.status_code == 202
        sub2 = r2.json()
        assert sub2["task_id"] == task_id
        assert sub2["deduplicated"] is True

        q_mgr = TaskQueueManager(fake_redis)
        assert q_mgr.queue_depths()[INTERACTIVE_QUEUE_NAME] == 1

        # 4) Execute the queued job through RQ SimpleWorker (patching worker helper to inject test deps)
        def _patched_job(**kwargs: Any) -> Dict[str, Any]:
            return execute_repair_job(
                task_id=kwargs["task_id"],
                sandbox_backend="local",
                db_manager=db,
                redis_conn=fake_redis,
                llm_client=_DeterministicFixClient(),
                repo_venv_override=VENV_ROOT,
            )

        with patch("bughunter.worker.jobs.execute_repair_job", side_effect=_patched_job):
            worker = SimpleWorker([q_mgr.interactive_queue], connection=fake_redis)
            worker.work(burst=True)

        # 5) Query PostgreSQL-backed task detail endpoint -> SOLVED with diff & JSONB step logs
        detail = client.get(f"/api/v1/tasks/{task_id}").json()
        assert detail["status"] == "SOLVED"
        assert detail["steps_used"] == 3
        assert "+    return a + b" in detail["model_patch"]
        assert len(detail["steps"]) == 4  # read_file, run_test, edit_file, run_test
        assert detail["usage"]["total_tokens"] == 750

        # 6) Stream SSE events from Redis history/PubSub -> replays full event stream cleanly
        with client.stream("GET", f"/api/v1/tasks/{task_id}/stream") as sse_resp:
            assert sse_resp.status_code == 200
            raw_sse = "".join(sse_resp.iter_text())
        data_lines = [ln[6:] for ln in raw_sse.splitlines() if ln.startswith("data: ")]
        events = [json.loads(x) for x in data_lines]
        event_types = [e["type"] for e in events]
        assert "status" in event_types
        assert "tool_call" in event_types
        assert events[-1]["type"] == "done"
        assert events[-1]["status"] == "SOLVED"

        # 7) GitHub Webhook HMAC signature check + `/bughunter fix` enqueue + cancel flow
        webhook_payload = json.dumps(
            {
                "repository": {"full_name": "psf/requests"},
                "issue": {"number": 99, "title": "URL bug", "body": "prepare_url crash"},
                "comment": {"body": f"Please /bughunter fix commit={base_commit}"},
            }
        ).encode("utf-8")

        # Bad signature -> 401
        bad_wh = client.post(
            "/api/v1/webhooks/github",
            content=webhook_payload,
            headers={
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        )
        assert bad_wh.status_code == 401

        # Valid HMAC-SHA256 signature -> 202 Accepted
        good_sig = "sha256=" + hmac.new(b"topsecret123", webhook_payload, hashlib.sha256).hexdigest()
        ok_wh = client.post(
            "/api/v1/webhooks/github",
            content=webhook_payload,
            headers={
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": good_sig,
            },
        )
        assert ok_wh.status_code == 202
        wh_task_id = ok_wh.json()["task_id"]

        # Cancel the queued webhook task -> CANCELED
        cancel_res = client.post(f"/api/v1/tasks/{wh_task_id}/cancel").json()
        assert cancel_res["status"] == "CANCELED"

        # 8) SQL analytics summary endpoint + EvalRun persistence check
        repo_store = TaskRepository(db)
        eval_id = repo_store.record_eval_summary(
            run_tag="v3-tdd",
            model_name="deepseek-v4.1-flash-economy",
            summary={
                "total_tasks": 15,
                "resolved_tasks": 6,
                "resolved_rate": 0.4,
                "avg_steps": 11.67,
                "avg_total_tokens": 91483,
                "failure_attribution": {"max_steps_exceeded": 5, "incomplete_fix": 2, "locate_miss": 2},
                "tasks": [
                    {
                        "instance_id": "sympy__sympy-20442",
                        "repo": "sympy/sympy",
                        "resolved": True,
                        "category": "resolved",
                        "failure_reason": "",
                        "steps_used": 9,
                        "duration_sec": 39.76,
                    }
                ],
            },
        )
        assert eval_id >= 1

        analytics = client.get("/api/v1/analytics/summary").json()
        assert analytics["total_tasks"] == 2
        assert analytics["solved_tasks"] == 1
        assert analytics["by_status"]["SOLVED"] == 1
        assert analytics["by_status"]["CANCELED"] == 1
        assert "edit_file" in analytics["tool_status_distribution"]


def test_local_dev_console_and_background_worker_circuit_breaker(tmp_path: Path) -> None:
    import time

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
    app = create_app(config=cfg, local_dev=True, local_step_delay_sec=0.01)

    with TestClient(app) as client:
        # 1) Root endpoint serves live HTML console
        home = client.get("/")
        assert home.status_code == 200
        assert "BugHunter 异步修复平台实时控制台" in home.text

        # 2) Presets endpoint auto-initializes demo_price_repo and lists 4 presets
        presets = client.get("/api/v1/presets").json()["presets"]
        assert len(presets) == 4
        cb_preset = presets[0]
        assert cb_preset["simulate_mode"] == "circuit_breaker"

        # 3) Submit circuit-breaker preset -> background ThreadSafeRQWorker picks it up automatically
        sub = client.post(
            "/api/v1/tasks",
            json={
                "repo": cb_preset["repo"],
                "base_commit": cb_preset["base_commit"],
                "problem_statement": cb_preset["problem_statement"],
                "instance_id": cb_preset["instance_id"],
                "sandbox_backend": "local",
                "simulate_mode": "circuit_breaker",
            },
        )
        assert sub.status_code == 202
        tid = sub.json()["task_id"]

        # Poll until background worker completes
        detail: Dict[str, Any] = {}
        deadline = time.time() + 15.0
        while time.time() < deadline:
            detail = client.get(f"/api/v1/tasks/{tid}").json()
            if detail["status"] in ("SOLVED", "FAILED", "ERROR", "MAX_STEPS_EXCEEDED"):
                break
            time.sleep(0.1)

        assert detail.get("status") == "SOLVED", f"Unexpected task state: {detail}"
        assert detail["rollback_count"] == 1
        assert "normalizer.py" in detail["changed_files"]
        assert "parser.py" not in detail["changed_files"]
        assert "+    return raw.strip().lstrip('$').replace(',', '')" in detail["model_patch"]
        assert len(detail["rollbacks"]) == 1
        assert detail["rollbacks"][0]["discarded_files"] == ["parser.py"]

        analytics = client.get("/api/v1/analytics/summary").json()
        assert analytics["solved_tasks"] == 1
        assert analytics["total_circuit_breaker_events"] == 1


def test_github_webhook_fails_closed_without_secret() -> None:
    from bughunter.api.app import _verify_github_signature

    assert _verify_github_signature("", b"{}", None) is False
    assert _verify_github_signature("", b"{}", "sha256=deadbeef") is False
