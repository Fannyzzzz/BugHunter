"""End-to-end tests for BugHunterRunner, verification guard, circuit-breaker rollback, and CLI."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from git import Repo

from bughunter.agent import AgentState, BugHunterRunner, LLMResponse, SolveTask
from bughunter.cli import main as cli_main
from bughunter.config import Config


VENV_ROOT = Path(sys.prefix)


class ScriptedLLMClient:
    """Deterministic scripted Function-Calling client recording received messages per turn."""

    name = "scripted-test-model"

    def __init__(self, turns: List[Tuple[str, List[Tuple[str, Dict[str, Any]]]]]) -> None:
        self.turns = list(turns)
        self.call_idx = 0
        self.received_snapshots: List[List[Dict[str, Any]]] = []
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
        # Deep-copy message list so tests can inspect injected guard/circuit-breaker prompts
        self.received_snapshots.append(json.loads(json.dumps(messages)))
        if self.call_idx >= len(self.turns):
            content, raw_calls = "Stopping.", []
        else:
            content, raw_calls = self.turns[self.call_idx]
        self.call_idx += 1

        tcs: List[Dict[str, Any]] = []
        for idx, (t_name, t_args) in enumerate(raw_calls, start=1):
            tcs.append(
                {
                    "id": f"call_{self.call_idx}_{idx}",
                    "type": "function",
                    "function": {
                        "name": t_name,
                        "arguments": json.dumps(t_args, ensure_ascii=False),
                    },
                }
            )
        assistant_msg: Dict[str, Any] = {"role": "assistant", "content": content}
        if tcs:
            assistant_msg["tool_calls"] = tcs

        self.total_usage["prompt_tokens"] += 120
        self.total_usage["completion_tokens"] += 40
        self.total_usage["total_tokens"] += 160
        self.total_usage["llm_calls"] += 1
        return LLMResponse(
            content=content,
            tool_calls=tcs,
            assistant_message=assistant_msg,
            usage={"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
        )


def _create_two_module_buggy_repo(repo_dir: Path) -> str:
    """Create a mini git repo where `parser.parse_price` delegates to buggy `normalizer.clean_currency`."""
    repo_dir.mkdir(parents=True)
    repo = Repo.init(str(repo_dir))
    with repo.config_writer() as cw:
        cw.set_value("user", "name", "BugHunter Test")
        cw.set_value("user", "email", "test@example.com")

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
    return repo.index.commit("Initial buggy commit").hexsha


def test_agent_loop_verification_guard_and_clean_solve(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo_dir = tmp_path / "origin_repo"
    base_commit = _create_two_module_buggy_repo(repo_dir)

    scripted = ScriptedLLMClient(
        [
            # Step 1: Locate & reproduce
            (
                "Let's search and run the failing test.",
                [
                    ("search_code", {"pattern": "def clean_currency"}),
                    ("read_file", {"path": "normalizer.py", "start_line": 1, "end_line": 20}),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            # Step 2: Apply valid fix in normalizer.py
            (
                "Fixing clean_currency to remove commas.",
                [
                    (
                        "edit_file",
                        {
                            "path": "normalizer.py",
                            "search_block": "def clean_currency(raw: str) -> str:\n    # BUG: forgets to strip ',' thousand separators!\n    return raw.strip().lstrip('$')",
                            "replace_block": "def clean_currency(raw: str) -> str:\n    return raw.strip().lstrip('$').replace(',', '')",
                        },
                    )
                ],
            ),
            # Step 3: Prematurely try to stop WITHOUT calling run_test -> must be rejected by verification_guard!
            ("Done! Fixed without running pytest.", []),
            # Step 4: Respond to <verification_guard> by running full test file
            (
                "Running pytest to verify.",
                [("run_test", {"target": "test_parser.py"})],
            ),
            # Step 5: Conclude cleanly after green test
            ("Root cause fixed in normalizer.clean_currency and verified via test_parser.py.", []),
        ]
    )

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
    runner = BugHunterRunner(config=cfg, llm_client=scripted)
    res = runner.solve(
        SolveTask(
            instance_id="demo__price-1",
            repo=str(repo_dir),
            base_commit=base_commit,
            problem_statement="parse_price('$1,250.50') fails with ValueError.",
            repo_venv=VENV_ROOT,
        )
    )

    assert res.status == "solved"
    assert res.reproduced is True
    assert res.rollback_count == 0
    assert res.changed_files == ["normalizer.py"]
    assert ".replace(',', '')" in res.model_patch
    assert res.trajectory_path is not None and res.trajectory_path.is_file()
    assert res.patch_path is not None and res.patch_path.is_file()

    # Verify <verification_guard> was injected before Step 4
    step4_msgs = scripted.received_snapshots[3]
    assert "<verification_guard>" in step4_msgs[-1]["content"]

    # Also test CLI `inspect` subcommand on the saved trajectory
    rc = cli_main(["inspect", str(res.trajectory_path)])
    assert rc == 0
    captured = capsys.readouterr().out
    assert "demo__price-1" in captured
    assert "solved" in captured


def test_circuit_breaker_rolls_back_after_3_identical_fingerprints_and_recovers(tmp_path: Path) -> None:
    repo_dir = tmp_path / "origin_cb_repo"
    base_commit = _create_two_module_buggy_repo(repo_dir)

    scripted = ScriptedLLMClient(
        [
            # Step 1: Reproduce baseline failure
            ("", [("run_test", {"target": "test_parser.py::test_thousands_price"})]),
            # Step 2 (Attempt 1 in wrong file parser.py): adds useless strip(), still ValueError on '1,250.50'
            (
                "Wrong fix 1 in parser.py",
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
            # Step 3 (Attempt 2 in wrong file parser.py): adds extra lines, still exact same ValueError fingerprint!
            (
                "Wrong fix 2 in parser.py",
                [
                    (
                        "edit_file",
                        {
                            "path": "parser.py",
                            "search_block": "    text = text.strip()\n    cleaned = clean_currency(text)",
                            "replace_block": "    # extra comment shifting line numbers\n    text = text.strip(' ')\n    cleaned = clean_currency(text)",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            # Step 4 (Attempt 3 in wrong file parser.py): 3rd identical fingerprint -> triggers CIRCUIT BREAKER!
            (
                "Wrong fix 3 in parser.py",
                [
                    (
                        "edit_file",
                        {
                            "path": "parser.py",
                            "search_block": "    text = text.strip(' ')\n    cleaned = clean_currency(text)",
                            "replace_block": "    text = str(text).strip()\n    cleaned = clean_currency(text)",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py::test_thousands_price"}),
                ],
            ),
            # Step 5: After automatic git reset --hard + <circuit_breaker>, agent shifts to normalizer.py!
            (
                "Switching to upstream normalizer.py after rollback!",
                [
                    ("read_file", {"path": "normalizer.py", "start_line": 1, "end_line": 20}),
                    (
                        "edit_file",
                        {
                            "path": "normalizer.py",
                            "search_block": "    # BUG: forgets to strip ',' thousand separators!\n    return raw.strip().lstrip('$')",
                            "replace_block": "    return raw.strip().lstrip('$').replace(',', '')",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py"}),
                ],
            ),
            # Step 6: Finish cleanly
            ("Solved in normalizer.py after circuit-breaker rollback.", []),
        ]
    )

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
        circuit_breaker_streak=3,
    )
    events: List[Dict[str, Any]] = []
    runner = BugHunterRunner(config=cfg, llm_client=scripted, on_event=events.append)
    res = runner.solve(
        SolveTask(
            instance_id="demo__cb-1",
            repo=str(repo_dir),
            base_commit=base_commit,
            problem_statement="parse_price('$1,250.50') fails with ValueError.",
            repo_venv=VENV_ROOT,
        )
    )

    assert res.status == "solved"
    assert res.rollback_count == 1
    # Crucial check: wrong edits to `parser.py` were completely wiped by git reset --hard!
    assert res.changed_files == ["normalizer.py"]
    assert "parser.py" not in res.model_patch
    assert "normalizer.py" in res.model_patch

    cb_events = [e for e in events if e.get("type") == "circuit_breaker"]
    assert len(cb_events) == 1
    assert cb_events[0]["discarded_files"] == ["parser.py"]

    # Check `<circuit_breaker>` reflection prompt was delivered to the LLM on Step 5
    step5_msgs = scripted.received_snapshots[4]
    assert "<circuit_breaker rollback=\"1/2\">" in step5_msgs[-1]["content"]
    assert "parser.py" in step5_msgs[-1]["content"]


def test_empty_patch_termination_is_rejected_until_a_patch_exists(tmp_path: Path) -> None:
    """Regression (kimi-k3.1-pro 50-task run: sympy-19254 / flask-5063).

    A reasoning-style model may emit a long plain-text `content` with NO `tool_call` (e.g. it hit
    `max_tokens` mid-thought). Such a turn must not be treated as "the model chose to finish" while
    the workspace is still untouched: the guard has to nudge it back to tool use.
    """
    repo_dir = tmp_path / "origin_empty_repo"
    base_commit = _create_two_module_buggy_repo(repo_dir)

    scripted = ScriptedLLMClient(
        [
            # Step 1: Reproduce baseline failure
            ("", [("run_test", {"target": "test_parser.py::test_thousands_price"})]),
            # Step 2: Model "thinks out loud" in plain text and emits NO tool call -> still no patch
            ("Now let me recall the exact formula ... Actually, the commonly used bound is:", []),
            # Step 3: After <verification_guard reason="no_patch">, apply the real fix and verify
            (
                "Applying fix in normalizer.py.",
                [
                    (
                        "edit_file",
                        {
                            "path": "normalizer.py",
                            "search_block": "    # BUG: forgets to strip ',' thousand separators!\n    return raw.strip().lstrip('$')",
                            "replace_block": "    return raw.strip().lstrip('$').replace(',', '')",
                        },
                    ),
                    ("run_test", {"target": "test_parser.py"}),
                ],
            ),
            # Step 4: Finish cleanly on green tests
            ("Fixed and verified.", []),
        ]
    )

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
    events: List[Dict[str, Any]] = []
    runner = BugHunterRunner(config=cfg, llm_client=scripted, on_event=events.append)
    res = runner.solve(
        SolveTask(
            instance_id="demo__empty-1",
            repo=str(repo_dir),
            base_commit=base_commit,
            problem_statement="parse_price('$1,250.50') fails with ValueError.",
            repo_venv=VENV_ROOT,
        )
    )

    # Without the guard this episode ended at step 2 with status=failed and an empty patch.
    assert res.status == "solved"
    assert res.changed_files == ["normalizer.py"]
    assert ".replace(',', '')" in res.model_patch

    guard_events = [e for e in events if e.get("type") == "verification_guard_rejected"]
    assert len(guard_events) == 1
    assert guard_events[0]["reason"] == "no_patch"
    assert guard_events[0]["step"] == 2
    # The nudge was the last message the model saw before it resumed tool use on step 3
    step3_msgs = scripted.received_snapshots[2]
    assert 'reason="no_patch"' in step3_msgs[-1]["content"]


def test_termination_guard_empty_patch_budget_is_bounded_and_independent() -> None:
    s = AgentState(max_steps=5)
    # Step budget remains -> nudged, but at most `max_empty_patch_rejections` (2) times
    s.step = 1
    assert s.check_termination_guard("") is not None
    s.step = 2
    assert s.check_termination_guard("") is not None
    s.step = 3
    assert s.check_termination_guard("") is None
    assert s.empty_patch_rejections == 2
    # Empty-patch nudges must not consume the separate unverified-edit budget
    assert s.termination_rejections == 0
    assert s.max_termination_rejections == 1

    # No step budget left -> never nudge (let the episode end instead of spinning)
    exhausted = AgentState(max_steps=5)
    exhausted.step = 5
    assert exhausted.check_termination_guard("") is None
    assert exhausted.empty_patch_rejections == 0
