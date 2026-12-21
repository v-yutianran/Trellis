"""Safe single-session commit, push, and PR/MR publication."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import get_codex_single_session_auto_publish
from .git import current_branch_name, has_git_remote, run_git_retry_index_lock
from .paths import FILE_TASK_JSON, get_repo_root
from .task_utils import resolve_task_dir


def _porcelain(repo_root: Path) -> list[str]:
    rc, out, err = run_git_retry_index_lock(["status", "--porcelain=v1", "-z"], cwd=repo_root)
    if rc != 0:
        raise RuntimeError(f"git status failed: {err.strip()}")
    return [item for item in out.split("\0") if item]


def _status_path(entry: str) -> str:
    # Porcelain v1 uses two status columns followed by a space and path.
    return entry[3:] if len(entry) >= 3 else entry


def _load_task(task_dir: Path) -> dict:
    try:
        data = json.loads((task_dir / FILE_TASK_JSON).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read task.json: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("task.json must contain an object")
    return data


def _relative(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _run_provider(provider: str, args: list[str], repo_root: Path) -> tuple[int, str, str]:
    result = subprocess.run(
        [provider, *args], cwd=repo_root, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def _publish_pr(repo_root: Path, branch: str, base: str, title: str, body: str) -> str:
    if shutil.which("gh"):
        rc, out, err = _run_provider("gh", ["pr", "list", "--head", branch, "--base", base, "--json", "url", "--jq", ".[0].url"], repo_root)
        if rc != 0:
            raise RuntimeError(f"gh pr list failed: {err or out}")
        if out:
            return out
        rc, out, err = _run_provider("gh", ["pr", "create", "--draft", "--base", base, "--title", title, "--body", body], repo_root)
        if rc != 0:
            raise RuntimeError(f"gh pr create failed: {err or out}")
        return out
    if shutil.which("glab"):
        rc, out, err = _run_provider("glab", ["mr", "list", "--source-branch", branch, "--target-branch", base, "--output", "json"], repo_root)
        if rc != 0:
            raise RuntimeError(f"glab mr list failed: {err or out}")
        if out:
            try:
                items = json.loads(out)
                if items and isinstance(items[0], dict):
                    return str(items[0].get("web_url") or items[0].get("webUrl") or "")
            except json.JSONDecodeError:
                pass
        rc, out, err = _run_provider("glab", ["mr", "create", "--draft", "--source-branch", branch, "--target-branch", base, "--title", title, "--description", body], repo_root)
        if rc != 0:
            raise RuntimeError(f"glab mr create failed: {err or out}")
        return out
    raise RuntimeError("neither gh nor glab is installed; refusing to commit without a PR/MR provider")


def _provider_available() -> bool:
    return bool(shutil.which("gh") or shutil.which("glab"))


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = get_repo_root()
    task_dir = resolve_task_dir(args.dir, repo_root)
    if task_dir is None or not task_dir.is_dir():
        print("Error: task directory not found", file=sys.stderr)
        return 1
    if not get_codex_single_session_auto_publish(repo_root):
        print("Error: automatic publication is disabled; enable codex.single_session.auto_publish for Codex inline mode", file=sys.stderr)
        return 1
    if not args.verified:
        print("Error: publish requires --verified after a passing Verify phase", file=sys.stderr)
        return 1
    task = _load_task(task_dir)
    if not _provider_available():
        print("Error: neither gh nor glab is installed; refusing to commit without a PR/MR provider", file=sys.stderr)
        return 1
    branch = current_branch_name(repo_root)
    base = str(task.get("base_branch") or "main")
    if not branch or branch == base:
        print(f"Error: task branch must be distinct from base branch ({base!r})", file=sys.stderr)
        return 1
    recorded_branch = task.get("branch")
    if recorded_branch and recorded_branch != branch:
        print(f"Error: current branch {branch!r} does not match task branch {recorded_branch!r}", file=sys.stderr)
        return 1
    if not has_git_remote(repo_root):
        print("Error: no git remote configured", file=sys.stderr)
        return 1
    requested = {_relative((repo_root / p), repo_root) for p in (args.files or [])}
    requested.add(_relative(task_dir, repo_root).rstrip("/"))
    try:
        dirty = _porcelain(repo_root)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    unexpected = [p for p in (_status_path(x) for x in dirty) if not any(p == allowed or p.startswith(allowed + "/") for allowed in requested)]
    if unexpected:
        print("Error: refusing to publish with dirty files outside this task:", file=sys.stderr)
        print("  " + "\n  ".join(unexpected), file=sys.stderr)
        return 1
    files = sorted({p for p in requested if p != "."})
    rc, _, err = run_git_retry_index_lock(["add", "--", *files], cwd=repo_root)
    if rc != 0:
        print(f"Error: git add failed: {err.strip()}", file=sys.stderr)
        return 1
    rc, _, _ = run_git_retry_index_lock(["diff", "--cached", "--quiet"], cwd=repo_root)
    if rc == 0:
        print("Error: no staged changes to commit", file=sys.stderr)
        return 1
    title = str(task.get("title") or task.get("name") or task_dir.name)
    commit_message = f"feat: {title}"
    rc, _, err = run_git_retry_index_lock(["commit", "-m", commit_message], cwd=repo_root)
    if rc != 0:
        print(f"Error: git commit failed: {err.strip()}", file=sys.stderr)
        return 1
    rc, _, err = run_git_retry_index_lock(["push", "--set-upstream", "origin", branch], cwd=repo_root)
    if rc != 0:
        print(f"Error: non-force git push failed: {err.strip()}", file=sys.stderr)
        return 1
    body = ""
    prd = task_dir / "prd.md"
    if prd.is_file():
        body = prd.read_text(encoding="utf-8")
    try:
        url = _publish_pr(repo_root, branch, base, title, body)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Published {branch} to {url}; task.json was left unchanged to keep the worktree clean")
    return 0
