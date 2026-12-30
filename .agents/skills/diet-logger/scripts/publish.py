"""Scoped Git commit/push with concurrent, non-blocking Google Drive media archiving.

Validates that only whitelisted data/config files are committed and no images or secrets
exist in the working tree, commits strictly the target paths (`git commit --only`), and
runs `git push` concurrently with optional `archive_media.archive_items(...)` so archive
latency overlaps with network push and never blocks or fails the Git record.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import archive_media
from common import REPO_ROOT, compact_json

ALLOWED_EXACT_PATHS = frozenset(
    {
        "data/my_foods.csv",
        "data/body_metrics.csv",
        "data/supplements.csv",
        "data/workouts.csv",
        "config/profile.json",
    }
)
ALLOWED_MEAL_RE = re.compile(r"^data/meals/\d{4}-\d{2}\.csv$")
FORBIDDEN_EXTS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".bmp",
        ".heic",
        ".heif",
        ".avif",
        ".pem",
        ".key",
    }
)
NON_FAST_FORWARD_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "updates were rejected",
    "[rejected]",
)
HARD_PUSH_ERROR_MARKERS = (
    "permission denied",
    "authentication failed",
    "could not read username",
    "error 403",
    "remote rejected",
    "hook declined",
    "pre-receive hook",
)


def _normalize_repo_path(raw: str) -> str:
    clean = raw.strip().replace("\\", "/")
    if clean.startswith("./"):
        clean = clean[2:]
    p = Path(clean)
    if p.is_absolute():
        resolved = p.resolve()
        repo = REPO_ROOT.resolve()
        if not resolved.is_relative_to(repo):
            raise ValueError(f"路径不在仓库内: {raw}")
        clean = resolved.relative_to(repo).as_posix()
    return clean


def _validate_whitelisted_files(paths: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        rel = _normalize_repo_path(raw)
        if rel not in ALLOWED_EXACT_PATHS and not ALLOWED_MEAL_RE.fullmatch(rel):
            raise ValueError(f"禁止通过 publish.py 提交非数据白名单路径: {rel}")
        if rel not in seen:
            seen.add(rel)
            normalized.append(rel)
    return normalized


def _run_git(args: list[str], *, cwd: Path = REPO_ROOT, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _check_privacy_worktree(cwd: Path = REPO_ROOT) -> None:
    proc = _run_git(["status", "--porcelain", "-uall"], cwd=cwd)
    if proc.returncode != 0:
        raise RuntimeError(f"git status 失败: {(proc.stderr or proc.stdout).strip()}")
    forbidden: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        name = Path(rel).name.lower()
        ext = Path(rel).suffix.lower()
        if ext in FORBIDDEN_EXTS or name == ".env" or name.startswith(".env."):
            forbidden.append(rel)
    if forbidden:
        raise ValueError(f"工作区检测到禁止入库的图片或敏感文件，已中止提交: {', '.join(forbidden)}")


def _is_non_fast_forward(err_text: str) -> bool:
    low = err_text.lower()
    if any(m in low for m in HARD_PUSH_ERROR_MARKERS):
        return False
    return any(m in low for m in NON_FAST_FORWARD_MARKERS)


def _push_with_rebase_retry(
    *,
    cwd: Path,
    dry_run_push: bool,
    no_push: bool,
    timeout: float = 30.0,
) -> dict[str, Any]:
    if no_push:
        return {"ok": True, "pushed": False, "dry_run": False}
    push_args = ["push", "--dry-run", "origin", "HEAD:main"] if dry_run_push else ["push", "origin", "main"]
    try:
        proc = _run_git(push_args, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "pushed": False,
            "status": "unknown",
            "error_code": "PUSH_TIMEOUT_UNKNOWN",
            "error": "git push 超时，远端状态未知；请先 git fetch 检查后再决定是否重推",
        }
    except Exception as exc:
        return {"ok": False, "pushed": False, "error_code": "PUSH_FAILED", "error": str(exc)[:300]}

    if proc.returncode == 0:
        return {"ok": True, "pushed": not dry_run_push, "dry_run": dry_run_push, "rebased": False}

    err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    if not dry_run_push and _is_non_fast_forward(err):
        try:
            rb = _run_git(["pull", "--rebase", "origin", "main"], cwd=cwd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "pushed": False,
                "error_code": "REBASE_TIMEOUT",
                "error": "git pull --rebase 超时，请检查仓库状态后手动处理",
            }
        if rb.returncode != 0:
            rb_err = ((rb.stderr or "") + "\n" + (rb.stdout or "")).strip()
            return {
                "ok": False,
                "pushed": False,
                "error_code": "REBASE_CONFLICT",
                "error": f"远端领先且 rebase 失败，请手动合并保留双方有效记录后重推: {rb_err[:300]}",
            }
        try:
            proc2 = _run_git(push_args, cwd=cwd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "pushed": False,
                "status": "unknown",
                "error_code": "PUSH_TIMEOUT_UNKNOWN",
                "error": "rebase 后 git push 超时，远端状态未知；请先 git fetch 检查后再决定是否重推",
            }
        if proc2.returncode == 0:
            return {"ok": True, "pushed": True, "dry_run": False, "rebased": True}
        err2 = ((proc2.stderr or "") + "\n" + (proc2.stdout or "")).strip()
        return {"ok": False, "pushed": False, "error_code": "PUSH_FAILED", "error": err2[:300]}

    return {"ok": False, "pushed": False, "error_code": "PUSH_FAILED", "error": err[:300]}


def _run_archive_safe(
    specs: list[dict[str, Any]],
    *,
    root_name: str,
    root_id: str,
    default_date: str | None,
    default_time: str | None,
    timeout: float,
    budget: float,
    dry_run: bool,
    dedupe: bool,
    strict_privacy: bool,
    use_cache: bool,
) -> dict[str, Any]:
    try:
        res = archive_media.archive_items(
            specs,
            root_name=root_name,
            root_id=root_id,
            default_date=default_date,
            default_time=default_time,
            timeout=timeout,
            budget=budget,
            dry_run=dry_run,
            dedupe=dedupe,
            strict_privacy=strict_privacy,
            use_cache=use_cache,
        )
        if not res.get("ok"):
            res["reminder"] = "原图私有归档未全部完成（不影响已入账记录），可稍后按需补档。"
        return res
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "reminder": "原图私有归档执行异常（不影响已入账记录）。",
        }


def publish(
    *,
    files: list[str],
    message: str,
    archive_specs: list[dict[str, Any]],
    dry_run_push: bool = False,
    no_push: bool = False,
    dry_run_archive: bool = False,
    dedupe: bool = False,
    strict_privacy: bool = False,
    use_cache: bool = True,
    root_name: str = archive_media.DEFAULT_ROOT_NAME,
    root_id: str = "",
    default_date: str | None = None,
    default_time: str | None = None,
    archive_timeout: float = archive_media.DEFAULT_CALL_TIMEOUT_SEC,
    archive_budget: float = archive_media.DEFAULT_BATCH_BUDGET_SEC,
    cwd: Path = REPO_ROOT,
) -> dict[str, Any]:
    has_git = bool(files)
    has_archive = bool(archive_specs)
    if not has_git and not has_archive:
        raise ValueError("至少需要提供 --files（提交推送）或归档图片参数")

    git_res: dict[str, Any] | None = None
    archive_res: dict[str, Any] | None = None
    should_push = False

    if has_git:
        if not message.strip():
            raise ValueError("提供 --files 时必须指定 --message")
        whitelisted = _validate_whitelisted_files(files)
        _check_privacy_worktree(cwd=cwd)

        if not no_push and not dry_run_push:
            br = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
            if br.returncode != 0:
                raise RuntimeError(f"无法确认当前 Git 分支，已中止推送: {(br.stderr or br.stdout).strip()}")
            if br.stdout.strip() != "main":
                raise ValueError(f"当前分支为 {br.stdout.strip()!r}，正式推送仅允许在 main 分支执行")
            ahead = _run_git(["rev-list", "--count", "origin/main..HEAD"], cwd=cwd)
            if ahead.returncode != 0 or not ahead.stdout.strip().isdigit():
                raise RuntimeError(
                    f"无法核对 origin/main..HEAD 领先提交数，已中止推送以防误推: {(ahead.stderr or ahead.stdout).strip()}"
                )
            if int(ahead.stdout.strip()) > 0:
                raise ValueError(
                    f"本地 main 已有 {ahead.stdout.strip()} 个未推送提交，已中止以防误推无关历史提交；请先核对后手动推送"
                )

        st = _run_git(["status", "--porcelain", "--", *whitelisted], cwd=cwd)
        if st.returncode != 0:
            raise RuntimeError(f"git status 检查目标文件失败: {(st.stderr or st.stdout).strip()}")
        if not st.stdout.strip():
            git_res = {"ok": True, "committed": False, "pushed": False, "files": whitelisted, "skipped": "no_changes"}
        else:
            add = _run_git(["add", "--", *whitelisted], cwd=cwd)
            if add.returncode != 0:
                raise RuntimeError(f"git add 失败: {(add.stderr or add.stdout).strip()}")
            commit = _run_git(["commit", "--only", "-m", message.strip(), "--", *whitelisted], cwd=cwd)
            if commit.returncode != 0:
                raise RuntimeError(f"git commit 失败: {(commit.stderr or commit.stdout).strip()}")
            sha_proc = _run_git(["rev-parse", "--short", "HEAD"], cwd=cwd)
            sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""
            git_res = {"ok": True, "committed": True, "commit": sha, "files": whitelisted}
            should_push = True

    archive_kwargs = dict(
        root_name=root_name,
        root_id=root_id,
        default_date=default_date,
        default_time=default_time,
        timeout=archive_timeout,
        budget=archive_budget,
        dry_run=dry_run_archive,
        dedupe=dedupe,
        strict_privacy=strict_privacy,
        use_cache=use_cache,
    )

    if should_push and has_archive:
        with ThreadPoolExecutor(max_workers=2) as pool:
            push_fut = pool.submit(
                _push_with_rebase_retry, cwd=cwd, dry_run_push=dry_run_push, no_push=no_push
            )
            arch_fut = pool.submit(_run_archive_safe, archive_specs, **archive_kwargs)
            try:
                push_out = push_fut.result()
            except Exception as exc:
                push_out = {"ok": False, "pushed": False, "error_code": "PUSH_FAILED", "error": str(exc)[:300]}
            try:
                archive_res = arch_fut.result()
            except Exception as exc:
                archive_res = {
                    "ok": False,
                    "error": str(exc),
                    "reminder": "原图私有归档执行异常（不影响已入账记录）。",
                }
        assert git_res is not None
        git_res.update(push_out)
    elif should_push:
        assert git_res is not None
        git_res.update(_push_with_rebase_retry(cwd=cwd, dry_run_push=dry_run_push, no_push=no_push))
    elif has_archive:
        archive_res = _run_archive_safe(archive_specs, **archive_kwargs)

    overall_ok = git_res["ok"] if git_res is not None else bool(archive_res and archive_res.get("ok"))
    out: dict[str, Any] = {"ok": overall_ok}
    if git_res is not None:
        out["git"] = git_res
    if archive_res is not None:
        out["archive"] = archive_res
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="精准提交推送白名单数据文件，并并发执行非阻塞 Google Drive 原图归档")
    parser.add_argument("--files", nargs="+", default=[], help="本次变更的白名单数据文件路径")
    parser.add_argument("--message", "-m", default="", help="Git 提交说明")
    parser.add_argument("--dry-run-push", action="store_true", help="推送阶段仅执行 git push --dry-run origin HEAD:main")
    parser.add_argument("--no-push", action="store_true", help="仅本地提交，不执行 git push")
    parser.add_argument("--archive-paths", nargs="+", default=[], help="同类别待归档图片路径")
    parser.add_argument("--archive-kind", default="", choices=["", *archive_media.VALID_KINDS], help="单类归档图片类别")
    parser.add_argument("--archive-date", default="", help="归档北京时间日期 YYYY-MM-DD")
    parser.add_argument("--archive-time", default="", help="归档北京时间 HH:MM")
    parser.add_argument("--archive-items-json", default="", help="多类归档 JSON 数组")
    parser.add_argument("--dry-run-archive", action="store_true", help="归档阶段仅校验魔数与命名，不调用 gdrive")
    parser.add_argument("--dedupe", action="store_true", help="归档时列举远端月份目录做跨会话去重")
    parser.add_argument("--strict-privacy", action="store_true", help="归档时启用严格目录私有性复检")
    parser.add_argument("--no-cache", action="store_true", help="归档时跳过本地目录与哈希缓存")
    parser.add_argument("--root-name", default=archive_media.DEFAULT_ROOT_NAME)
    parser.add_argument("--root-id", default=os.environ.get("DIET_DRIVE_ROOT_ID", ""))
    parser.add_argument("--archive-timeout", type=float, default=archive_media.DEFAULT_CALL_TIMEOUT_SEC)
    parser.add_argument("--archive-budget", type=float, default=archive_media.DEFAULT_BATCH_BUDGET_SEC)
    args = parser.parse_args()

    try:
        if args.archive_items_json and args.archive_paths:
            raise ValueError("不能同时传入 --archive-paths 和 --archive-items-json")
        archive_specs: list[dict[str, Any]] = []
        if args.archive_items_json:
            raw = json.loads(args.archive_items_json)
            if not isinstance(raw, list) or not all(isinstance(x, dict) for x in raw):
                raise ValueError("--archive-items-json 必须是对象数组")
            archive_specs = raw
        elif args.archive_paths:
            if not args.archive_kind:
                raise ValueError("传入 --archive-paths 时必须指定 --archive-kind")
            archive_specs = [{"path": p, "kind": args.archive_kind} for p in args.archive_paths]

        out = publish(
            files=args.files,
            message=args.message,
            archive_specs=archive_specs,
            dry_run_push=args.dry_run_push,
            no_push=args.no_push,
            dry_run_archive=args.dry_run_archive,
            dedupe=args.dedupe,
            strict_privacy=args.strict_privacy,
            use_cache=not args.no_cache,
            root_name=args.root_name,
            root_id=args.root_id,
            default_date=args.archive_date or None,
            default_time=args.archive_time or None,
            archive_timeout=args.archive_timeout,
            archive_budget=args.archive_budget,
        )
    except Exception as exc:
        print(compact_json({"ok": False, "error": str(exc)}), file=sys.stderr)
        sys.exit(1)

    print(compact_json(out))
    if not out["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
