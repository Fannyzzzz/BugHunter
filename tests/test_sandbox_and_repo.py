"""Tests for Stage 0 (config/LLM foundation) and Stage 1 (dual-backend sandbox & RepoManager)."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest
from git import Repo

from bughunter.agent.credentials import resolve_credential_path
from bughunter.agent.llm_client import OpenAIChatClient
from bughunter.config import Config
from bughunter.sandbox import (
    DockerSandbox,
    LocalSubprocessSandbox,
    RepoManager,
    SandboxError,
    create_sandbox,
    normalize_repo_key,
    resolve_safe_workspace_path,
)


# ---------------------------------------------------------------------------
# Stage 0: Config & LLM Client Foundation
# ---------------------------------------------------------------------------


def test_config_and_credentials_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BUGHUNTER_API_BASE", raising=False)
    monkeypatch.delenv("BUGHUNTER_API_KEY", raising=False)
    cfg = Config(runs_dir=tmp_path / "runs", cache_dir=tmp_path / ".cache")
    assert cfg.sandbox_backend == "auto"
    assert cfg.max_steps == 25
    assert cfg.circuit_breaker_streak == 3

    with pytest.raises(ValueError):
        Config(sandbox_backend="invalid")

    # Use a temporary dummy credential instead of reading the developer's local files.
    cred_file = tmp_path / "api_key.txt"
    cred_file.write_text(
        '{"base_url": "https://api.example.com/v1", "api_key": "test-api-key"}\n',
        encoding="utf-8",
    )
    cred_path = resolve_credential_path(cred_file)
    assert cred_path == cred_file
    client = OpenAIChatClient(credential_path=cred_path)
    assert client.base.startswith("https://")
    assert len(client.key) > 8
    assert client.total_usage["llm_calls"] == 0


# ---------------------------------------------------------------------------
# Workspace Path Confinement
# ---------------------------------------------------------------------------


def test_workspace_path_confinement_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "pkg").mkdir()
    target = ws / "pkg" / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")

    assert resolve_safe_workspace_path(ws, "pkg/mod.py") == target.resolve()

    with pytest.raises(SandboxError):
        resolve_safe_workspace_path(ws, "../outside.py")

    with pytest.raises(SandboxError):
        resolve_safe_workspace_path(ws, "/etc/passwd")

    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    escape_link = ws / "escape_link.txt"
    escape_link.symlink_to(outside)

    with pytest.raises(SandboxError):
        resolve_safe_workspace_path(ws, "escape_link.txt")


# ---------------------------------------------------------------------------
# LocalSubprocessSandbox: Isolation & Process-Group Timeout Kill
# ---------------------------------------------------------------------------


def test_local_sandbox_execution_and_tmpdir_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sample_mod.py").write_text("VALUE = 42\n", encoding="utf-8")

    sandbox = LocalSubprocessSandbox(ws)
    with sandbox:
        tmp_dir = sandbox._tmp_dir
        assert tmp_dir is not None and tmp_dir.is_dir()

        res = sandbox.exec_cmd("python3 -c 'import os, sample_mod; print(sample_mod.VALUE, os.environ[\"PYTHONNOUSERSITE\"])'")
        assert res.exit_code == 0
        assert not res.timed_out
        assert "42 1" in res.stdout

    # Isolated TMPDIR must be wiped after context exit
    assert tmp_dir is not None and not tmp_dir.exists()


def test_local_sandbox_kills_entire_process_group_on_timeout(tmp_path: Path) -> None:
    ws = tmp_path / "ws_timeout"
    ws.mkdir()
    pid_file = ws / "child.pid"
    hang_script = ws / "hang_worker.py"
    hang_script.write_text(
        "import os, pathlib, time\n"
        "pathlib.Path('child.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "while True:\n"
        "    time.sleep(0.2)\n",
        encoding="utf-8",
    )

    # Spawn a grandchild infinite-loop Python process inside bash to verify killpg
    cmd = "python3 hang_worker.py & wait"
    with LocalSubprocessSandbox(ws, kill_grace_sec=0.3) as sandbox:
        res = sandbox.exec_cmd(cmd, timeout_sec=1)

    assert res.timed_out is True
    assert res.exit_code == 124
    assert "timed out" in res.stderr.lower()
    assert pid_file.is_file()

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give OS a tiny moment to reap the process table entry
    time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


# ---------------------------------------------------------------------------
# DockerSandbox: Security Quotas, Dual-Layer Watchdog & Cleanup Contract
# ---------------------------------------------------------------------------


class _FakeContainer:
    def __init__(self, mode: str = "normal") -> None:
        self.mode = mode
        self.removed = False
        self.last_exec_kwargs: Dict[str, Any] = {}

    def exec_run(self, **kwargs: Any) -> Tuple[int, Tuple[bytes, bytes]]:
        self.last_exec_kwargs = kwargs
        if self.mode == "timeout_inner":
            return 124, (b"", b"")
        if self.mode == "hang_forever":
            time.sleep(5.0)
            return 0, (b"never", b"")
        return 0, (b"hello_container\n", b"")

    def remove(self, force: bool = False) -> None:
        self.removed = force


class _FakeContainersAPI:
    def __init__(self, mode: str = "normal") -> None:
        self.mode = mode
        self.run_calls: list[Dict[str, Any]] = []
        self.created: list[_FakeContainer] = []

    def run(self, **kwargs: Any) -> _FakeContainer:
        self.run_calls.append(kwargs)
        c = _FakeContainer(mode=self.mode)
        self.created.append(c)
        return c


class _FakeDockerClient:
    def __init__(self, mode: str = "normal") -> None:
        self.containers = _FakeContainersAPI(mode=mode)


def test_docker_sandbox_security_quotas_and_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "docker_ws"
    ws.mkdir()
    fake_client = _FakeDockerClient(mode="normal")

    with DockerSandbox(ws, docker_client=fake_client) as sandbox:
        assert len(fake_client.containers.run_calls) == 1
        call = fake_client.containers.run_calls[0]
        assert call["network_disabled"] is True
        assert call["mem_limit"] == "2g"
        assert call["memswap_limit"] == "2g"
        assert call["nano_cpus"] == 2_000_000_000
        assert call["pids_limit"] == 128
        assert call["cap_drop"] == ["ALL"]
        assert call["security_opt"] == ["no-new-privileges:true"]
        assert call["working_dir"] == "/workspace"
        assert not call["user"].startswith("0:")

        res = sandbox.exec_cmd("pytest -q", timeout_sec=30)
        assert res.exit_code == 0
        assert res.stdout.strip() == "hello_container"
        wrapped = fake_client.containers.created[0].last_exec_kwargs["cmd"][-1]
        assert "timeout --signal=TERM --kill-after=5s 30s" in wrapped

    assert fake_client.containers.created[0].removed is True


def test_docker_sandbox_host_watchdog_resets_hung_container(tmp_path: Path) -> None:
    ws = tmp_path / "docker_hang"
    ws.mkdir()
    fake_client = _FakeDockerClient(mode="hang_forever")

    with DockerSandbox(ws, docker_client=fake_client, watchdog_grace_sec=0.2) as sandbox:
        res = sandbox.exec_cmd("while true; do :; done", timeout_sec=1)
        assert res.timed_out is True
        assert res.exit_code == 124
        assert "watchdog" in res.stderr.lower()
        # First hung container was force-removed and a replacement container was started
        assert len(fake_client.containers.created) == 2
        assert fake_client.containers.created[0].removed is True

    assert fake_client.containers.created[1].removed is True


def test_create_sandbox_auto_falls_back_when_no_docker(tmp_path: Path) -> None:
    ws = tmp_path / "auto_ws"
    ws.mkdir()
    cfg = Config(sandbox_backend="auto")
    sb = create_sandbox(ws, config=cfg)
    assert isinstance(sb, LocalSubprocessSandbox)


# ---------------------------------------------------------------------------
# RepoManager: Checkout, Diff Export, Hard Rollback & Patch Application
# ---------------------------------------------------------------------------


def test_repo_manager_checkout_diff_rollback_and_apply(tmp_path: Path) -> None:
    assert normalize_repo_key("psf/requests") == "psf__requests"
    assert normalize_repo_key("https://github.com/pallets/flask.git") == "pallets__flask"

    origin_dir = tmp_path / "origin_repo"
    origin_dir.mkdir()
    origin = Repo.init(str(origin_dir))
    with origin.config_writer() as cw:
        cw.set_value("user", "name", "Test Bot")
        cw.set_value("user", "email", "bot@example.com")

    calc_file = origin_dir / "calc.py"
    calc_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    origin.index.add(["calc.py"])
    base_commit = origin.index.commit("Buggy base commit").hexsha

    # Add a later commit to ensure prepare_workspace checks out exact base_commit, not HEAD
    calc_file.write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
    origin.index.add(["calc.py"])
    origin.index.commit("Unrelated later commit")

    mgr = RepoManager(tmp_path / "repo_cache")
    ws = mgr.prepare_workspace(origin_dir, base_commit, tmp_path / "task_ws")
    assert (ws / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"
    assert mgr.changed_files(ws, base_commit) == []

    # Simulate an edit + untracked temporary file
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (ws / "scratch_debug.py").write_text("print('debug')\n", encoding="utf-8")

    changed = mgr.changed_files(ws, base_commit)
    assert "calc.py" in changed
    assert "scratch_debug.py" in changed

    diff_patch = mgr.export_diff(ws, base_commit)
    assert "-    return a - b" in diff_patch
    assert "+    return a + b" in diff_patch
    assert diff_patch.endswith("\n")

    # Circuit-breaker hard reset must restore calc.py and remove scratch_debug.py
    mgr.reset_hard(ws, base_commit)
    assert (ws / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"
    assert not (ws / "scratch_debug.py").exists()
    assert mgr.export_diff(ws, base_commit) == ""

    # Eval harness patch application must cleanly re-apply exported diff
    mgr.apply_patch(ws, diff_patch)
    assert (ws / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
