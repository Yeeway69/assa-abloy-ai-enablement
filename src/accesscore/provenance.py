"""Deterministic code provenance for tying evaluation numbers to deployed code."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

_CODE_GIT_PATHSPECS: tuple[str, ...] = (
    ":(glob)src/accesscore/**/*.py",
    "config/models.yaml",
    "evals/datasets",
    "evals/run_evals.py",
)


def resolve_project_root(
    *,
    module_file: Path | None = None,
    cwd: Path | None = None,
) -> Path:
    """Locate the project root containing `config/models.yaml` and `src/accesscore`.

    Works identically for editable local installs (where `__file__` is under
    `<repo>/src/accesscore/`) and non-editable container installs (where
    `__file__` is under `/app/.venv/lib/python3.12/site-packages/accesscore/`
    and `cwd` is `/app`).
    """
    src_file = (module_file or Path(__file__)).resolve()
    working_dir = (cwd or Path.cwd()).resolve()
    candidates: list[Path] = []
    if len(src_file.parents) > 2:
        candidates.append(src_file.parents[2])
    candidates.append(working_dir)
    candidates.extend(working_dir.parents)
    candidates.extend(src_file.parents)

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if (cand / "config" / "models.yaml").exists() and (cand / "src" / "accesscore").is_dir():
            return cand
    return working_dir


def _tracked_eval_paths(root: Path) -> list[Path]:
    """Files whose changes can affect S1/S2 runtime or evaluation outputs."""
    candidates: list[Path] = []
    src_dir = root / "src" / "accesscore"
    if src_dir.exists():
        for path in sorted(src_dir.rglob("*.py")):
            candidates.append(path)
    for rel in (
        Path("config/models.yaml"),
        Path("evals/run_evals.py"),
        Path("evals/datasets/s1_workflow.json"),
        Path("evals/datasets/s2_incident.json"),
    ):
        full = root / rel
        if full.exists():
            candidates.append(full)
    return candidates


def compute_code_digest(root: Path | None = None) -> str:
    """Compute a deterministic 12-char SHA-256 digest over backend code, model config, and evals."""
    base = root or resolve_project_root()
    paths = _tracked_eval_paths(base)
    if not paths:
        return "unavailable"
    hasher = hashlib.sha256()
    for path in paths:
        rel = path.relative_to(base).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()[:12]


def _git_output(args: list[str], cwd: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", *args],
            cwd=str(cwd),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or None
    except Exception:  # noqa: BLE001
        return None


def resolve_code_commit(root: Path | None = None) -> str:
    """Short git commit SHA of the latest change to backend Python code, config, or eval definitions."""
    base = root or resolve_project_root()
    env_sha = (os.getenv("ACCESSCORE_CODE_COMMIT") or os.getenv("ACCESSCORE_GIT_COMMIT") or "").strip()
    if env_sha and env_sha.lower() != "unknown":
        return env_sha[:7]
    sha = _git_output(["log", "-1", "--format=%h", "--", *_CODE_GIT_PATHSPECS], base)
    if sha:
        return sha
    head = _git_output(["rev-parse", "--short", "HEAD"], base)
    return head or "unknown"


def resolve_build_commit(root: Path | None = None) -> str:
    """Short git commit SHA of the currently built/running repository revision."""
    base = root or resolve_project_root()
    env_sha = (os.getenv("ACCESSCORE_GIT_COMMIT") or "").strip()
    if env_sha and env_sha.lower() != "unknown":
        return env_sha[:7]
    return _git_output(["rev-parse", "--short", "HEAD"], base) or "unknown"
