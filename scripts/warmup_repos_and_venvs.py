"""Clone the 5 benchmark repositories and build their isolated test virtual environments."""
from __future__ import annotations

import subprocess
import sys
from typing import Dict, List

from bughunter.config import Config
from bughunter.sandbox import RepoManager, normalize_repo_key


REPO_DEPS: Dict[str, List[str]] = {
    "pallets/flask": [
        "pytest>=7.0,<8.0",
        "Werkzeug>=2.2.2,<2.4.0",
        "Jinja2>=3.1.2",
        "itsdangerous>=2.1.2",
        "click>=8.1.3",
        "blinker>=1.6.2",
        "asgiref>=3.6.0",
        "importlib-metadata>=4.0",
        "python-dotenv",
        "tomli",
    ],
    "pytest-dev/pytest": [
        "pytest>=7.0,<8.2",
        "pluggy>=0.13.1,<2.0",
        "iniconfig",
        "packaging",
        "attrs>=19.2.0",
        "py>=1.8.2",
        "more-itertools",
        "toml",
        "tomli",
        "exceptiongroup",
        "Pygments>=2.7.2",
        "xmlschema",
        "mock",
    ],
    "pylint-dev/pylint": [
        "pytest>=7.0,<8.0",
        "pytest-timeout",
        "astroid>=2.14.2,<2.16.0",
        "dill>=0.3.6",
        "platformdirs>=2.2.0",
        "isort>=4.2.5,<6.0",
        "mccabe>=0.6,<0.8",
        "tomli>=1.1.0",
        "tomlkit>=0.10.1",
        "typing-extensions>=3.10.0",
        "gitpython>3",
    ],
    "sphinx-doc/sphinx": [
        "pytest>=7.0,<8.0",
        "docutils>=0.17.1,<0.19",
        "Jinja2>=3.0.3,<3.1.0",
        "MarkupSafe>=2.0.1,<2.1.0",
        "Pygments>=2.12.0",
        "snowballstemmer>=2.0",
        "babel>=2.9",
        "alabaster>=0.7,<0.8",
        "imagesize>=1.3",
        "requests>=2.25.0",
        "packaging>=21.0",
        "html5lib",
        "importlib-metadata>=4.8",
        "sphinxcontrib-applehelp<1.0.8",
        "sphinxcontrib-devhelp<1.0.6",
        "sphinxcontrib-jsmath",
        "sphinxcontrib-htmlhelp<2.0.5",
        "sphinxcontrib-serializinghtml<1.1.9",
        "sphinxcontrib-qthelp<1.0.7",
    ],
    "sympy/sympy": [
        "pytest>=7.0,<8.2",
        "mpmath>=1.2.0,<1.4.0",
    ],
}


def main() -> None:
    cfg = Config()
    cfg.ensure_dirs()
    mgr = RepoManager(cfg.repo_cache_dir)

    for repo, deps in REPO_DEPS.items():
        print(f"=== [1/2] Caching git repo: {repo} ===", flush=True)
        cache_path = mgr.ensure_repo_cache(repo)
        print(f"  Cached at: {cache_path}", flush=True)

        venv_key = normalize_repo_key(repo)
        venv_dir = cfg.repo_venv_dir / venv_key
        pip_bin = venv_dir / "bin" / "pip"
        marker = venv_dir / ".warmup_v2_done"
        wanted_sig = "\n".join(deps) + "\n"

        if marker.is_file() and marker.read_text(encoding="utf-8") == wanted_sig:
            print(f"=== [2/2] Repo venv already up-to-date: {venv_dir} ===", flush=True)
            continue

        print(f"=== [2/2] Updating isolated repo venv: {venv_dir} ===", flush=True)
        if not (venv_dir / "bin" / "python3").exists():
            subprocess.check_call([sys.executable, "-m", "venv", str(venv_dir)])

        subprocess.check_call([str(pip_bin), "install", "--quiet", *deps])
        marker.write_text(wanted_sig, encoding="utf-8")
        print(f"  Installed {len(deps)} deps into {venv_dir}", flush=True)

    print("All 5 repositories and isolated test virtualenvs are ready!", flush=True)


if __name__ == "__main__":
    main()
