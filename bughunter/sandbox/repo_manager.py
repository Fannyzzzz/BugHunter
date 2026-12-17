"""Git repository mirror caching, isolated commit checkout, hard rollback, and diff export."""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional, Union

from git import GitCommandError, Repo

from .base import SandboxError


def normalize_repo_key(repo_source: Union[str, Path]) -> str:
    """Convert 'psf/requests' or a git URL/path into a safe directory key 'psf__requests'."""
    raw = str(repo_source).strip().rstrip("/")
    if raw.endswith(".git"):
        raw = raw[:-4]
    if "://" in raw:
        raw = raw.split("://", 1)[1]
        if "/" in raw:
            raw = raw.split("/", 1)[1]
    raw = raw.strip("/")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "__", raw.replace("/", "__"))
    return safe or "repo"


def resolve_git_url(repo_source: Union[str, Path]) -> str:
    src_path = Path(repo_source)
    if src_path.exists():
        return str(src_path.resolve())
    raw = str(repo_source).strip()
    if raw.startswith(("https://", "http://", "git@", "file://")):
        return raw
    if "/" in raw and not raw.startswith("."):
        return f"https://github.com/{raw.strip('/')}.git"
    raise SandboxError(f"Unrecognized repository source: {repo_source!r}")


class RepoManager:
    """Manages local read-only git caches and per-task isolated working copies."""

    def __init__(self, repo_cache_dir: Path) -> None:
        self.repo_cache_dir = repo_cache_dir.resolve()
        self.repo_cache_dir.mkdir(parents=True, exist_ok=True)

    def ensure_repo_cache(
        self,
        repo_source: Union[str, Path],
        required_commit: Optional[str] = None,
    ) -> Path:
        """Return a local git repository path containing `required_commit`."""
        local_candidate = Path(repo_source)
        if local_candidate.is_dir() and (
            (local_candidate / ".git").exists() or (local_candidate / "HEAD").is_file()
        ):
            return local_candidate.resolve()

        key = normalize_repo_key(repo_source)
        cache_path = self.repo_cache_dir / key
        url = resolve_git_url(repo_source)

        if not cache_path.exists():
            try:
                Repo.clone_from(url, str(cache_path))
            except GitCommandError as exc:
                shutil.rmtree(cache_path, ignore_errors=True)
                raise SandboxError(f"Failed to clone {url}: {exc}") from exc

        repo = Repo(str(cache_path))
        if required_commit and not self._has_commit(repo, required_commit):
            try:
                repo.git.fetch("--all", "--tags")
                if not self._has_commit(repo, required_commit):
                    repo.git.fetch("origin", required_commit)
            except GitCommandError as exc:
                raise SandboxError(
                    f"Commit {required_commit} not found in {repo_source}: {exc}"
                ) from exc
        return cache_path

    @staticmethod
    def _has_commit(repo: Repo, commit_sha: str) -> bool:
        try:
            repo.git.cat_file("-e", f"{commit_sha}^{{commit}}")
            return True
        except GitCommandError:
            return False

    def prepare_workspace(
        self,
        repo_source: Union[str, Path],
        base_commit: str,
        workspace_dir: Path,
    ) -> Path:
        """Clone from local cache into an isolated `workspace_dir` at exact `base_commit`."""
        src_repo_path = self.ensure_repo_cache(repo_source, required_commit=base_commit)
        ws = workspace_dir.resolve()
        if ws.exists():
            shutil.rmtree(ws)
        ws.parent.mkdir(parents=True, exist_ok=True)

        try:
            repo = Repo.clone_from(
                str(src_repo_path),
                str(ws),
                multi_options=["--local", "--no-checkout"],
            )
            repo.git.checkout("-f", base_commit)
            repo.git.clean("-fdx")
        except GitCommandError as exc:
            shutil.rmtree(ws, ignore_errors=True)
            raise SandboxError(
                f"Failed to prepare workspace at {base_commit} from {src_repo_path}: {exc}"
            ) from exc

        head_sha = repo.head.commit.hexsha
        if not head_sha.startswith(base_commit[:7]):
            raise SandboxError(
                f"Checked out HEAD {head_sha} does not match requested base_commit {base_commit}"
            )
        self._bootstrap_scm_metadata(ws)
        return ws

    @staticmethod
    def _bootstrap_scm_metadata(ws: Path) -> None:
        """Populate build-time setuptools_scm version stub (e.g. pytest's `_pytest/_version.py`)
        and register it in `.git/info/exclude` so git diff/status/clean ignore it completely.
        """
        pytest_pkg = ws / "src" / "_pytest"
        version_file = pytest_pkg / "_version.py"
        if pytest_pkg.is_dir() and not version_file.exists():
            version_file.write_text(
                'version = "8.0.0.dev0"\nversion_tuple = (8, 0, 0, "dev0")\n',
                encoding="utf-8",
            )
            exclude_file = ws / ".git" / "info" / "exclude"
            exclude_file.parent.mkdir(parents=True, exist_ok=True)
            existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
            if "src/_pytest/_version.py" not in existing:
                with exclude_file.open("a", encoding="utf-8") as fh:
                    fh.write("\nsrc/_pytest/_version.py\n")

    def reset_hard(self, workspace_dir: Path, base_commit: Optional[str] = None) -> None:
        """Circuit-breaker rollback: wipe all tracked modifications and untracked files."""
        repo = Repo(str(workspace_dir))
        try:
            if base_commit:
                repo.git.reset("--hard", base_commit)
            else:
                repo.git.reset("--hard", "HEAD")
            repo.git.checkout("--", ".")
            repo.git.clean("-fd")
        except GitCommandError as exc:
            raise SandboxError(f"Failed to reset workspace {workspace_dir}: {exc}") from exc

    def export_diff(self, workspace_dir: Path, base_commit: Optional[str] = None) -> str:
        """Export standard Unified Diff relative to `base_commit` (or HEAD), trailing-newline safe."""
        repo = Repo(str(workspace_dir))
        target = base_commit or "HEAD"
        diff_text: str = repo.git.diff(target)
        if diff_text and not diff_text.endswith("\n"):
            diff_text += "\n"
        return diff_text

    def changed_files(self, workspace_dir: Path, base_commit: Optional[str] = None) -> List[str]:
        """List modified or untracked non-ignored files in workspace."""
        repo = Repo(str(workspace_dir))
        target = base_commit or "HEAD"
        tracked = [
            line.strip()
            for line in repo.git.diff("--name-only", target).splitlines()
            if line.strip()
        ]
        untracked = [str(p) for p in repo.untracked_files if str(p).strip()]
        seen = set()
        ordered: List[str] = []
        for path in tracked + untracked:
            if path not in seen:
                seen.add(path)
                ordered.append(path)
        return ordered

    def apply_patch(self, workspace_dir: Path, patch_text: str) -> None:
        """Apply a unified diff patch cleanly to `workspace_dir` (used by eval harness)."""
        if not patch_text or not patch_text.strip():
            return
        normalized = patch_text if patch_text.endswith("\n") else patch_text + "\n"
        repo = Repo(str(workspace_dir))
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".patch",
            delete=False,
        ) as tmp:
            tmp.write(normalized)
            patch_path = Path(tmp.name)

        try:
            repo.git.apply("--whitespace=nowarn", str(patch_path))
        except GitCommandError:
            try:
                repo.git.apply("--whitespace=nowarn", "--reject", str(patch_path))
                # Reject files mean partial failure; abort!
                self.reset_hard(workspace_dir)
                raise SandboxError("Patch failed to apply cleanly (conflicts detected)")
            except GitCommandError as exc:
                raise SandboxError(f"Failed to apply patch: {exc}") from exc
        finally:
            patch_path.unlink(missing_ok=True)
