"""Isolated black-box SWE-bench evaluation harness (strictly decoupled from agent solving)."""
from __future__ import annotations

import re
import shlex
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..sandbox import RepoManager, SandboxError, create_sandbox
from .task_selector import BenchmarkTask


@dataclass
class EvalOutcome:
    instance_id: str
    repo: str
    resolved: bool
    fail_to_pass_ok: bool
    pass_to_pass_ok: bool
    patch_applied: bool
    failure_reason: str = ""
    f2p_output_tail: str = ""
    p2p_output_tail: str = ""
    duration_sec: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def resolve_pytest_nodes(
    workspace: Path,
    raw_nodes: List[str],
    fallback_test_files: List[str],
) -> List[str]:
    """Map SWE-bench test identifiers (either pytest node IDs or bare function names) to runnable pytest targets."""
    py_test_files = [f for f in fallback_test_files if f.endswith(".py") and (workspace / f).is_file()]
    resolved: List[str] = []

    for item in raw_nodes:
        tok = item.strip()
        if not tok:
            continue
        # SWE-bench Lite metadata truncates parametrized node IDs at spaces (leaving unclosed `[param`);
        # strip incomplete `[` suffix so pytest executes all parametrized variants of that test function.
        if "[" in tok and not tok.endswith("]"):
            tok = tok.split("[", 1)[0]
        if "::" in tok or tok.endswith(".py"):
            file_part = tok.split("::", 1)[0]
            if (workspace / file_part).exists():
                resolved.append(tok)
            continue

        # Bare function name (e.g. SymPy's `test_prefix_operations`) -> find defining test file
        matched_node: Optional[str] = None
        pat = re.compile(rf"^\s*def\s+{re.escape(tok)}\s*\(", re.MULTILINE)
        for tf in py_test_files:
            content = (workspace / tf).read_text(encoding="utf-8", errors="replace")
            if pat.search(content):
                matched_node = f"{tf}::{tok}"
                break
        if matched_node:
            resolved.append(matched_node)
        elif py_test_files:
            resolved.append(f"{py_test_files[0]}::{tok}")

    # Deduplicate preserving order
    seen = set()
    unique: List[str] = []
    for n in resolved:
        if n not in seen:
            seen.add(n)
            unique.append(n)
    return unique


class EvalHarness:
    """Black-box verifier applying `model_patch` + official `test_patch` on a fresh workspace."""

    def __init__(
        self,
        config: Optional[Config] = None,
        repo_venv_map: Optional[Dict[str, Path]] = None,
    ) -> None:
        self.config = config or Config()
        self.config.ensure_dirs()
        self.repo_manager = RepoManager(self.config.repo_cache_dir)
        self.repo_venv_map = repo_venv_map or {}

    def _resolve_repo_venv(self, repo: str, explicit_venv: Optional[Path] = None) -> Optional[Path]:
        if explicit_venv is not None:
            return explicit_venv
        if repo in self.repo_venv_map:
            return self.repo_venv_map[repo]
        from ..sandbox import normalize_repo_key

        candidate = self.config.repo_venv_dir / normalize_repo_key(repo)
        if (candidate / "bin" / "python3").exists():
            return candidate
        return None

    def evaluate_patch(
        self,
        task: BenchmarkTask,
        model_patch: str,
        repo_venv: Optional[Path] = None,
        timeout_sec: int = 60,
    ) -> EvalOutcome:
        """Verify `model_patch` against `task.test_patch` (`FAIL_TO_PASS` + `PASS_TO_PASS`)."""
        t0 = time.monotonic()
        if not model_patch or not model_patch.strip():
            return EvalOutcome(
                instance_id=task.instance_id,
                repo=task.repo,
                resolved=False,
                fail_to_pass_ok=False,
                pass_to_pass_ok=False,
                patch_applied=False,
                failure_reason="empty_patch",
                duration_sec=round(time.monotonic() - t0, 2),
            )

        safe_id = task.instance_id.replace("/", "__")
        eval_ws = self.config.workspaces_dir / f"eval_{safe_id}_{int(time.time() * 1000)}"
        venv_path = self._resolve_repo_venv(task.repo, repo_venv)

        try:
            self.repo_manager.prepare_workspace(
                repo_source=task.repo,
                base_commit=task.base_commit,
                workspace_dir=eval_ws,
            )
            try:
                self.repo_manager.apply_patch(eval_ws, model_patch)
            except SandboxError as exc:
                return EvalOutcome(
                    instance_id=task.instance_id,
                    repo=task.repo,
                    resolved=False,
                    fail_to_pass_ok=False,
                    pass_to_pass_ok=False,
                    patch_applied=False,
                    failure_reason=f"patch_apply_error: {exc}",
                    duration_sec=round(time.monotonic() - t0, 2),
                )

            # Official SWE-bench protocol: reset any `test_patch` target files back to `base_commit`
            # before applying the ground-truth `test_patch` (prevents both test-file EOF hunk conflicts
            # when the agent wrote a reproduction test AND test-tampering reward hacking).
            self._reset_test_files(eval_ws, task.base_commit, task.test_files)

            try:
                self.repo_manager.apply_patch(eval_ws, task.test_patch)
            except SandboxError as exc:
                return EvalOutcome(
                    instance_id=task.instance_id,
                    repo=task.repo,
                    resolved=False,
                    fail_to_pass_ok=False,
                    pass_to_pass_ok=False,
                    patch_applied=False,
                    failure_reason=f"test_patch_conflict: {exc}",
                    duration_sec=round(time.monotonic() - t0, 2),
                )

            f2p_nodes = resolve_pytest_nodes(eval_ws, task.fail_to_pass, task.test_files)
            p2p_nodes = resolve_pytest_nodes(eval_ws, task.pass_to_pass, task.test_files)
            if not f2p_nodes:
                return EvalOutcome(
                    instance_id=task.instance_id,
                    repo=task.repo,
                    resolved=False,
                    fail_to_pass_ok=False,
                    pass_to_pass_ok=False,
                    patch_applied=True,
                    failure_reason="no_f2p_targets_resolved",
                    duration_sec=round(time.monotonic() - t0, 2),
                )

            sandbox = create_sandbox(eval_ws, config=self.config, repo_venv=venv_path)
            with sandbox:
                f2p_cmd = self._build_pytest_cmd(f2p_nodes, eval_ws)
                f2p_res = sandbox.exec_cmd(f2p_cmd, timeout_sec=timeout_sec)
                if f2p_res.timed_out:
                    return EvalOutcome(
                        instance_id=task.instance_id,
                        repo=task.repo,
                        resolved=False,
                        fail_to_pass_ok=False,
                        pass_to_pass_ok=False,
                        patch_applied=True,
                        failure_reason="timeout",
                        f2p_output_tail=f2p_res.output[-1500:],
                        duration_sec=round(time.monotonic() - t0, 2),
                    )
                f2p_ok = f2p_res.exit_code == 0

                p2p_ok = True
                p2p_tail = ""
                if f2p_ok and p2p_nodes:
                    # Batch PASS_TO_PASS nodes (up to 60 per invocation to avoid overly long argv)
                    for idx in range(0, len(p2p_nodes), 60):
                        batch = p2p_nodes[idx : idx + 60]
                        p2p_cmd = self._build_pytest_cmd(batch, eval_ws)
                        p2p_res = sandbox.exec_cmd(p2p_cmd, timeout_sec=timeout_sec)
                        p2p_tail = p2p_res.output[-1500:]
                        if p2p_res.timed_out or p2p_res.exit_code != 0:
                            p2p_ok = False
                            break

            resolved = bool(f2p_ok and p2p_ok)
            reason = ""
            if not f2p_ok:
                reason = "f2p_failed"
            elif not p2p_ok:
                reason = "test_regression"

            return EvalOutcome(
                instance_id=task.instance_id,
                repo=task.repo,
                resolved=resolved,
                fail_to_pass_ok=f2p_ok,
                pass_to_pass_ok=p2p_ok,
                patch_applied=True,
                failure_reason=reason,
                f2p_output_tail=f2p_res.output[-1500:],
                p2p_output_tail=p2p_tail,
                duration_sec=round(time.monotonic() - t0, 2),
                details={"f2p_count": len(f2p_nodes), "p2p_count": len(p2p_nodes)},
            )
        finally:
            if eval_ws.exists():
                shutil.rmtree(eval_ws, ignore_errors=True)

    @staticmethod
    def _reset_test_files(eval_ws: Path, base_commit: str, test_files: List[str]) -> None:
        if not test_files:
            return
        from git import GitCommandError, Repo

        repo = Repo(str(eval_ws))
        for tf in test_files:
            try:
                repo.git.checkout(base_commit, "--", tf)
            except GitCommandError:
                target = eval_ws / tf
                if target.is_file():
                    target.unlink()

    @staticmethod
    def _build_pytest_cmd(nodes: List[str], workspace: Optional[Path] = None) -> str:
        parts = [
            "python3",
            "-m",
            "pytest",
            "--rootdir=.",
        ]
        # Preserve pytest's own `-p pytester` addopts when testing pytest itself;
        # clear optional third-party plugin flags (e.g. `--benchmark-disable`) on other repos.
        if workspace is not None and not (workspace / "src" / "_pytest").is_dir():
            parts.extend(["-o", "addopts="])
        parts.extend(
            [
                "--tb=short",
                "--disable-warnings",
                "-rfE",
                *nodes,
            ]
        )
        return " ".join(shlex.quote(p) for p in parts)
