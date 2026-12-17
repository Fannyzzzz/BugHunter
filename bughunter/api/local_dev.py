"""Zero-Docker `--local-dev` embedded runtime for hands-on platform demonstration.

Spins up in a single Python process (no external Postgres/Redis daemon required):
1. SQLite-backed SQLAlchemy 2.0 database (`runs/local_platform.sqlite3`) running the exact same
   4 ORM tables (`repair_tasks`, `task_step_logs`, `circuit_breaker_events`, `eval_runs`);
2. Shared `fakeredis` server supporting atomic `SET NX EX` idempotency locks, `RQ` priority queues,
   and cross-thread `Pub/Sub` for FastAPI SSE streaming;
3. Single-slot background `RQ` worker thread (intentionally 1 slot so submitting 3 tasks at once
   visibly demonstrates `1 RUNNING + 2 QUEUED` container-pool backpressure);
4. Built-in mini buggy Git repository (`demo_price_repo`) + optional paced Circuit-Breaker teaching
   mode (`simulate_mode='circuit_breaker' | 'quick_fix'`) so every platform capability can be
   observed live in seconds even without burning LLM API tokens.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from git import Repo
from rq import SimpleWorker
from rq.timeouts import BaseDeathPenalty

from ..agent import LLMResponse
from ..config import Config
from ..db import DatabaseManager, TaskRepository
from ..worker import (
    BATCH_EVAL_QUEUE_NAME,
    INTERACTIVE_QUEUE_NAME,
    execute_repair_job,
)


class _NoOpDeathPenalty(BaseDeathPenalty):
    """Thread-safe RQ timeout wrapper (sandbox process-group killpg handles hard command timeouts)."""

    def setup_death_penalty(self) -> None:
        pass

    def cancel_death_penalty(self) -> None:
        pass


class ThreadSafeRQWorker(SimpleWorker):
    """RQ SimpleWorker safe to run inside a background daemon thread (no main-thread SIGALRM)."""

    death_penalty_class = _NoOpDeathPenalty

    def _install_signal_handlers(self) -> None:
        pass


class PacedTeachingLLMClient:
    """Paced deterministic Function-Calling client running REAL tools/pytest/git-reset inside the sandbox.

    Modes:
    - `circuit_breaker`: Reproduces bug -> makes 3 wrong edits in `parser.py` triggering 3x identical
      `error_fingerprint` -> triggers real `CIRCUIT BREAKER` (`git reset --hard`) -> switches to
      `normalizer.py` -> passes full pytest suite!
    - `quick_fix`: Locates -> reproduces RED failure -> fixes `normalizer.py` -> passes GREEN!
    """

    name = "teaching-paced-simulator"

    def __init__(self, mode: str = "circuit_breaker", step_delay_sec: float = 0.75) -> None:
        self.mode = mode
        self.step_delay_sec = step_delay_sec
        self.call_idx = 0
        self.total_usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "llm_calls": 0,
        }
        self.turns = self._build_turns(mode)

    @staticmethod
    def _build_turns(mode: str) -> List[Tuple[str, List[Tuple[str, Dict[str, Any]]]]]:
        if mode == "quick_fix":
            return [
                (
                    "Locating currency normalizer and running baseline test.",
                    [
                        ("search_code", {"pattern": "def clean_currency"}),
                        ("read_file", {"path": "normalizer.py", "start_line": 1, "end_line": 30}),
                        ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                    ],
                ),
                (
                    "Patching thousand-separator stripping in normalizer.py.",
                    [
                        (
                            "edit_file",
                            {
                                "path": "normalizer.py",
                                "search_block": "def clean_currency(raw: str) -> str:\n    # BUG: forgets to strip ',' thousand separators!\n    return raw.strip().lstrip('$')",
                                "replace_block": "def clean_currency(raw: str) -> str:\n    return raw.strip().lstrip('$').replace(',', '')",
                            },
                        ),
                        ("run_test", {"target": "test_parser.py"}),
                    ],
                ),
                (
                    "Root cause fixed in `normalizer.clean_currency` (strip `,` separators) and verified via `test_parser.py` (2 passed).",
                    [],
                ),
            ]

        # Full circuit-breaker showcase
        return [
            (
                "Step 1: Search symbols and reproduce failing test.",
                [
                    ("search_code", {"pattern": "def parse_price"}),
                    ("read_file", {"path": "parser.py", "start_line": 1, "end_line": 30}),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            (
                "Attempt 1 (wrong layer `parser.py`): strip whitespace before calling clean_currency.",
                [
                    (
                        "edit_file",
                        {
                            "path": "parser.py",
                            "search_block": "def parse_price(text: str) -> float:\n    cleaned = clean_currency(text)",
                            "replace_block": "def parse_price(text: str) -> float:\n    text = text.strip()\n    cleaned = clean_currency(text)",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            (
                "Attempt 2 (still wrong layer `parser.py`): strip spaces/tabs, shifting line numbers.",
                [
                    (
                        "edit_file",
                        {
                            "path": "parser.py",
                            "search_block": "    text = text.strip()\n    cleaned = clean_currency(text)",
                            "replace_block": "    # extra line to show fingerprint ignores line shifts\n    text = text.strip(' \\t')\n    cleaned = clean_currency(text)",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            (
                "Attempt 3 (3rd identical error fingerprint -> will trigger CIRCUIT BREAKER git reset!).",
                [
                    (
                        "edit_file",
                        {
                            "path": "parser.py",
                            "search_block": "    text = text.strip(' \\t')\n    cleaned = clean_currency(text)",
                            "replace_block": "    text = str(text).strip()\n    cleaned = clean_currency(text)",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            (
                "After automatic git reset --hard & <circuit_breaker>, tracing upstream `normalizer.py`!",
                [
                    ("read_file", {"path": "normalizer.py", "start_line": 1, "end_line": 30}),
                    (
                        "edit_file",
                        {
                            "path": "normalizer.py",
                            "search_block": "def clean_currency(raw: str) -> str:\n    # BUG: forgets to strip ',' thousand separators!\n    return raw.strip().lstrip('$')",
                            "replace_block": "def clean_currency(raw: str) -> str:\n    return raw.strip().lstrip('$').replace(',', '')",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py"}),
                ],
            ),
            (
                "Recovered after Circuit-Breaker rollback! Wiped wrong edits in `parser.py`, fixed upstream `normalizer.py`, and passed full `test_parser.py` regression.",
                [],
            ),
        ]

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        timeout: float = 45.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        if self.step_delay_sec > 0:
            time.sleep(self.step_delay_sec)
        if self.call_idx >= len(self.turns):
            content, raw_calls = "Done.", []
        else:
            content, raw_calls = self.turns[self.call_idx]
        self.call_idx += 1

        tcs = [
            {
                "id": f"sim_{self.call_idx}_{i}",
                "type": "function",
                "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)},
            }
            for i, (n, a) in enumerate(raw_calls, 1)
        ]
        msg: Dict[str, Any] = {"role": "assistant", "content": content}
        if tcs:
            msg["tool_calls"] = tcs

        self.total_usage["prompt_tokens"] += 640
        self.total_usage["completion_tokens"] += 95
        self.total_usage["total_tokens"] += 735
        self.total_usage["llm_calls"] += 1
        return LLMResponse(
            content=content,
            tool_calls=tcs,
            assistant_message=msg,
            usage={"prompt_tokens": 640, "completion_tokens": 95, "total_tokens": 735},
        )


def ensure_demo_price_repo(cache_dir: Path) -> Tuple[str, str]:
    """Ensure a ready-to-run two-module buggy Git repo exists locally for instant console demos."""
    repo_dir = (cache_dir / "demo_price_repo").resolve()
    if (repo_dir / ".git").exists():
        repo = Repo(str(repo_dir))
        return str(repo_dir), repo.head.commit.hexsha

    repo_dir.mkdir(parents=True, exist_ok=True)
    repo = Repo.init(str(repo_dir))
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "BugHunter Demo")
        cw.set_value("user", "email", "demo@bughunter.local")

    (repo_dir / "normalizer.py").write_text(
        "def clean_currency(raw: str) -> str:\n"
        "    # BUG: forgets to strip ',' thousand separators!\n"
        "    return raw.strip().lstrip('$')\n",
        encoding="utf-8",
    )
    (repo_dir / "parser.py").write_text(
        "from normalizer import clean_currency\n\n"
        "def parse_price(text: str) -> float:\n"
        "    cleaned = clean_currency(text)\n"
        "    return float(cleaned)\n",
        encoding="utf-8",
    )
    (repo_dir / "test_parser.py").write_text(
        "from parser import parse_price\n\n"
        "def test_thousands_price():\n"
        "    assert parse_price('$1,250.50') == 1250.50\n\n"
        "def test_simple_price():\n"
        "    assert parse_price('$42.00') == 42.0\n",
        encoding="utf-8",
    )
    repo.index.add(["normalizer.py", "parser.py", "test_parser.py"])
    sha = repo.index.commit("Initial buggy commit for interactive console demo").hexsha
    return str(repo_dir), sha


# Module-level hooks used by `execute_local_dev_job` inside the threaded RQ worker
_LOCAL_DEV_STATE: Dict[str, Any] = {}


def execute_local_dev_job(
    task_id: str,
    simulate_mode: Optional[str] = None,
    step_delay_sec: float = 0.75,
    **kwargs: Any,
) -> Dict[str, Any]:
    """RQ job entrypoint for `--local-dev` mode sharing the in-process FakeRedis & SQLite engine."""
    db: DatabaseManager = _LOCAL_DEV_STATE["db"]
    cfg_base: Optional[Config] = _LOCAL_DEV_STATE.get("config")
    server = _LOCAL_DEV_STATE["fake_server"]
    import fakeredis

    r_conn = fakeredis.FakeRedis(server=server)
    llm_client = None
    repo_venv = None
    if simulate_mode in ("circuit_breaker", "quick_fix"):
        llm_client = PacedTeachingLLMClient(mode=simulate_mode, step_delay_sec=step_delay_sec)
        repo_venv = Path(sys.prefix)
    else:
        # Check if using the demo_price_repo with real LLM -> use current venv for pytest
        task_row = TaskRepository(db).get_task(task_id, include_details=False)
        if task_row and "demo_price_repo" in str(task_row.get("repo", "")):
            repo_venv = Path(sys.prefix)

    return execute_repair_job(
        task_id=task_id,
        sandbox_backend="local",
        config_override=cfg_base,
        db_manager=db,
        redis_conn=r_conn,
        llm_client=llm_client,
        repo_venv_override=repo_venv,
    )


class LocalDevRuntime:
    """Manages SQLite + shared FakeRedis + 1-slot background RQ worker thread."""

    def __init__(self, config: Optional[Config] = None, step_delay_sec: float = 0.75) -> None:
        import fakeredis

        self.config = config or Config(sandbox_backend="local")
        self.config.ensure_dirs()
        db_path = self.config.runs_dir / "local_platform.sqlite3"
        self.config.database_url = f"sqlite:///{db_path}"
        self.db = DatabaseManager(self.config.database_url)
        self.db.init_schema()

        self.fake_server = fakeredis.FakeServer()
        self.redis_conn = fakeredis.FakeRedis(server=self.fake_server)
        self.demo_repo_path, self.demo_base_commit = ensure_demo_price_repo(self.config.cache_dir)
        self.step_delay_sec = step_delay_sec

        _LOCAL_DEV_STATE["db"] = self.db
        _LOCAL_DEV_STATE["config"] = self.config
        _LOCAL_DEV_STATE["fake_server"] = self.fake_server

        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

    def start_background_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="bughunter-local-rq-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_background_worker(self) -> None:
        self._stop_event.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=2.0)

    def _worker_loop(self) -> None:
        import fakeredis

        w_redis = fakeredis.FakeRedis(server=self.fake_server)
        queues = [INTERACTIVE_QUEUE_NAME, BATCH_EVAL_QUEUE_NAME]
        while not self._stop_event.is_set():
            try:
                worker = ThreadSafeRQWorker(queues, connection=w_redis)
                worker.work(burst=True, logging_level="WARNING")
            except Exception:
                pass
            self._stop_event.wait(0.25)
