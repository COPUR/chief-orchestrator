"""Idempotent, atomic git mirror bootstrap for the Lima VM (PLT-170 / UC-PLT-66)."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import uuid
from typing import Any, Callable

from .mask import mask

DEFAULT_CREDENTIAL_HELPER = "/opt/agent-host/bin/git-credential-ghapp"
GitRunner = Callable[[list[str], int], tuple[int, str, str]]


def _default_git_runner(cmd: list[str], timeout_s: int) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def is_valid_git_mirror(path: pathlib.Path) -> bool:
    if not path.is_dir() or path.name.startswith("._"):
        return False
    proc = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return proc.returncode == 0


def ensure_mirror(
    repo: str,
    mirror_path: pathlib.Path,
    *,
    credential_helper: str = DEFAULT_CREDENTIAL_HELPER,
    configured_repos: set[str] | None = None,
    git_base: str = "https://github.com",
    runner: GitRunner | None = None,
    timeout_s: int = 300,
) -> dict[str, Any]:
    """Ensure a bare git mirror exists at mirror_path; never overwrite existing mirrors or collisions."""
    if configured_repos is not None and repo not in configured_repos:
        raise RuntimeError(mask(f"mirror bootstrap refused: unconfigured repo {repo} ({mirror_path})"))

    if is_valid_git_mirror(mirror_path):
        return {"repo": repo, "path": str(mirror_path), "action": "skipped_existing"}

    if mirror_path.exists() or mirror_path.is_symlink():
        raise RuntimeError(mask(f"mirror bootstrap refused: non-git collision at {mirror_path} for {repo}"))

    use_gh_helper = git_base.rstrip("/").startswith("https://github.com")
    if runner is None and use_gh_helper:
        helper_path = pathlib.Path(credential_helper)
        if not helper_path.is_file() or not os.access(helper_path, os.X_OK):
            raise RuntimeError(
                mask(f"mirror bootstrap failed for {repo} ({mirror_path}): credential helper unavailable at {credential_helper}")
            )

    mirror_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = mirror_path.parent / f".{mirror_path.name}.tmp-{uuid.uuid4().hex[:8]}"
    git_run = runner or _default_git_runner
    url = f"{git_base.rstrip('/')}/{repo}.git"
    cmd = ["git"]
    if use_gh_helper:
        cmd += ["-c", f"credential.https://github.com.helper={credential_helper}"]
    cmd += ["clone", "--bare", "-q", url, str(tmp_dir)]
    try:
        rc, _, err = git_run(cmd, timeout_s)
        if rc != 0:
            raise RuntimeError(mask(f"mirror clone failed for {repo} ({mirror_path}): {err.strip()[-300:]}"))
        if tmp_dir.exists():
            if not is_valid_git_mirror(tmp_dir):
                raise RuntimeError(mask(f"mirror clone produced invalid git dir for {repo} ({mirror_path})"))
            os.replace(tmp_dir, mirror_path)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    return {"repo": repo, "path": str(mirror_path), "action": "cloned"}


def bootstrap_all_mirrors(
    cfg: dict[str, Any],
    *,
    runtime_root: pathlib.Path | None = None,
    git_base: str = "https://github.com",
    runner: GitRunner | None = None,
) -> list[dict[str, Any]]:
    helper = str((cfg.get("vm_github") or {}).get("credential_helper") or DEFAULT_CREDENTIAL_HELPER)
    repos = cfg.get("repos") or []
    configured = {str(r["repo"]) for r in repos if r.get("repo")}
    root = runtime_root or pathlib.Path(str(cfg.get("root") or "."))
    results: list[dict[str, Any]] = []
    for r in repos:
        repo = str(r.get("repo") or "").strip()
        if not repo:
            continue
        mirror_raw = str(r.get("mirror") or "").strip()
        if mirror_raw:
            mpath = pathlib.Path(mirror_raw)
            if not mpath.is_absolute():
                mpath = root / mpath
        else:
            slug = str(r.get("slug") or repo.split("/")[-1]).strip()
            mpath = root / "var" / "mirrors" / slug
        results.append(
            ensure_mirror(
                repo,
                mpath,
                credential_helper=helper,
                configured_repos=configured,
                git_base=git_base,
                runner=runner,
            )
        )
    return results
