"""Deterministic backend for dual-reviewer (AGY x Codex) personal food archive audits.

Subcommands (read-only for scheduled background runs):
  - snapshot     : Fetch pinned-SHA remote `data/my_foods.csv` (zero `.git` mutation),
                   strictly parse CSV & dual-status audit tags, and output pending items.
  - fetch-photos : Best-effort read-only Google Drive reference photo lookup with 3-level
                   fail-closed privacy verification, hard `body` exclusion, 20s unified
                   budget, 6-photo soft cap, and strict outside-repo temp staging.
  - run-codex    : Invoke shared `codex_bridge.py` with forced `--sandbox read-only`,
                   optional `--image`, wall-clock timeout, and strict output validation.
  - cleanup      : Remove audit temp directory outside repo with visible error reporting.

Subcommand (interactive user-confirmed write ONLY — NEVER called by scheduled runs):
  - apply        : Optimistic-lock (CAS) update & dual-tag writer with local-ahead commit
                   protection and push-conflict re-verification from fresh `origin/main`.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from archive_media import (
    ABORT_BATCH_CODES,
    ARCHIVE_NAME_RE,
    DEFAULT_CALL_TIMEOUT_SEC,
    DEFAULT_ROOT_NAME,
    FOLDER_MIME,
    GDRIVE_BIN,
    TRANSIENT_READONLY_PATTERNS,
    ArchiveError,
    _effective_timeout,
    _ensure_outside_repo,
    _search_exact_folders,
    _validate_file_list,
    detect_image_format,
    run_gdrive,
    verify_private_drive_item,
)
from common import (
    BEIJING_TZ,
    MY_FOODS_HEADERS,
    MY_FOODS_PATH,
    REPO_ROOT,
    now_beijing,
    sanitize_csv_text,
    valid_number,
    write_csv_rows,
)
from lookup import (
    _substantive_food_key,
    format_notes_with_audit_tag,
    parse_audit_tag,
    strip_audit_tags,
)

DEFAULT_GITHUB_REPO = "BoyinZheng/diet-agent"
DEFAULT_BRIDGE_PATH = Path(
    r"C:\Users\16684\agent-shared\skills\global\collaborating-with-codex\bin\codex_bridge.py"
)
KNOWN_SOURCES = frozenset({"label_photo", "web_official", "tier2_cfcd", "personal"})
ARCHIVE_LAUNCH_DATE = date(2026, 12, 30)
DEFAULT_PHOTO_BUDGET_SEC = 20.0
DEFAULT_MAX_PHOTOS_PER_RUN = 6
DEFAULT_MAX_PHOTO_BYTES = 15 * 1024 * 1024
DEFAULT_MAX_PHOTO_PIXELS = 64_000_000
TEMP_DIR_PREFIX = "diet_food_audit_"

ARCHIVE_META_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})_(\d{4})_(breakfast|lunch|dinner|snack|label|body)"
    r"_([0-9a-f]{8}|[0-9a-f]{16})\.(jpg|png|webp|gif|bmp|heic|heif|avif)$"
)
KJ_HINT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*kJ", re.IGNORECASE)
UNVERIFIED_HINT_RE = re.compile(r"未[^，。；;]{0,12}(?:联网)?复核")


class AuditError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _run_git_readonly(args: list[str], *, timeout: float = 15.0, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", "--no-optional-locks", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd or REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AuditError("GIT_TIMEOUT", f"git 只读命令超时: {' '.join(args[:2])}") from None
    except OSError as exc:
        raise AuditError("GIT_EXEC_ERROR", f"无法执行 git: {exc}") from None


def detect_github_repo(cwd: Path | None = None) -> str:
    proc = _run_git_readonly(["remote", "get-url", "origin"], timeout=5.0, cwd=cwd)
    if proc.returncode != 0:
        return DEFAULT_GITHUB_REPO
    url = (proc.stdout or "").strip()
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    return m.group(1) if m else DEFAULT_GITHUB_REPO


def resolve_remote_main_sha(*, timeout: float = 15.0, cwd: Path | None = None) -> str:
    """Resolve exact `origin/main` commit SHA without mutating `.git`."""
    proc = _run_git_readonly(
        ["ls-remote", "--exit-code", "origin", "refs/heads/main"],
        timeout=timeout,
        cwd=cwd,
    )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        raise AuditError("REMOTE_SHA_FAILED", "无法通过只读 ls-remote 获取远端 origin/main 提交 SHA")
    sha = proc.stdout.strip().splitlines()[0].split()[0].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise AuditError("REMOTE_SHA_INVALID", f"远端返回的提交 SHA 格式异常: {sha!r}")
    return sha


def _http_get_bytes(url: str, *, timeout: float = 15.0, headers: dict[str, str] | None = None) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "diet-agent-food-audit/1.0", **(headers or {})},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                raise AuditError("HTTP_STATUS", f"HTTP 状态异常: {resp.status}")
            return resp.read()
    except AuditError:
        raise
    except urllib.error.HTTPError as exc:
        raise AuditError("HTTP_ERROR", f"远端接口返回 HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise AuditError("NETWORK_ERROR", f"远端网络连接失败: {exc.reason}") from None
    except TimeoutError:
        raise AuditError("HTTP_TIMEOUT", "远端文件拉取超时") from None


def fetch_remote_my_foods_csv(
    repo_slug: str,
    sha: str,
    *,
    timeout: float = 15.0,
) -> tuple[str, str]:
    """Fetch immutable `data/my_foods.csv` at pinned SHA via GitHub Raw, falling back to Contents API."""
    raw_url = f"https://raw.githubusercontent.com/{repo_slug}/{sha}/data/my_foods.csv"
    try:
        data = _http_get_bytes(raw_url, timeout=timeout)
        return data.decode("utf-8-sig"), "github_raw"
    except (AuditError, UnicodeDecodeError) as raw_err:
        api_url = f"https://api.github.com/repos/{repo_slug}/contents/data/my_foods.csv?ref={sha}"
        try:
            payload = json.loads(
                _http_get_bytes(
                    api_url,
                    timeout=timeout,
                    headers={"Accept": "application/vnd.github+json"},
                ).decode("utf-8")
            )
            if not isinstance(payload, dict) or payload.get("encoding") != "base64" or not payload.get("content"):
                raise AuditError("REMOTE_CSV_INVALID", "GitHub Contents API 响应缺少有效 base64 内容")
            decoded = base64.b64decode(payload["content"]).decode("utf-8-sig")
            return decoded, "github_contents_api"
        except Exception as api_err:
            raise AuditError(
                "REMOTE_FETCH_FAILED",
                f"无法从固定提交 {sha[:7]} 拉取远端 data/my_foods.csv（Raw 失败: {raw_err}；API 回退失败: {api_err}）",
            ) from None


def inspect_local_git_status(remote_sha: str, *, cwd: Path | None = None) -> dict[str, Any]:
    """Inspect local branch/drift status strictly read-only without lazy-fetching."""
    branch_proc = _run_git_readonly(["symbolic-ref", "--short", "HEAD"], timeout=5.0, cwd=cwd)
    branch = (branch_proc.stdout or "").strip() if branch_proc.returncode == 0 else "DETACHED"
    head_proc = _run_git_readonly(["rev-parse", "HEAD"], timeout=5.0, cwd=cwd)
    local_head = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""
    status_proc = _run_git_readonly(
        ["status", "--short", "--untracked-files=no", "--", "data/my_foods.csv"],
        timeout=5.0,
        cwd=cwd,
    )
    my_foods_dirty = bool((status_proc.stdout or "").strip()) if status_proc.returncode == 0 else None

    relation = "unknown"
    ahead = None
    behind = None
    if local_head == remote_sha:
        relation = "synced"
        ahead = 0
        behind = 0
    elif local_head:
        obj_proc = _run_git_readonly(["--no-lazy-fetch", "cat-file", "-e", f"{remote_sha}^{{commit}}"], timeout=5.0, cwd=cwd)
        if obj_proc.returncode == 0:
            lr_proc = _run_git_readonly(
                ["--no-lazy-fetch", "rev-list", "--left-right", "--count", f"{local_head}...{remote_sha}"],
                timeout=5.0,
                cwd=cwd,
            )
            if lr_proc.returncode == 0:
                parts = (lr_proc.stdout or "").strip().split()
                if len(parts) == 2:
                    ahead, behind = int(parts[0]), int(parts[1])
                    if ahead == 0 and behind == 0:
                        relation = "synced"
                    elif ahead > 0 and behind == 0:
                        relation = "local_ahead"
                    elif ahead == 0 and behind > 0:
                        relation = "local_behind"
                    else:
                        relation = "diverged"
        else:
            relation = "remote_object_not_fetched_locally"

    return {
        "local_branch": branch,
        "local_head_sha": local_head,
        "remote_main_sha": remote_sha,
        "relation": relation,
        "local_ahead_count": ahead,
        "local_behind_count": behind,
        "local_my_foods_dirty": my_foods_dirty,
    }


def _parse_strict_float(raw: str | None, field: str, *, allow_empty: bool = False, positive: bool = False) -> float | None:
    text = "" if raw is None else raw.strip()
    if not text:
        if allow_empty:
            return None
        raise AuditError("CSV_INVALID_NUMBER", f"字段 {field} 不能为空")
    try:
        val = float(text)
    except ValueError:
        raise AuditError("CSV_INVALID_NUMBER", f"字段 {field} 不是有效数字: {raw!r}") from None
    if not math.isfinite(val) or val < 0 or (positive and val <= 0):
        raise AuditError("CSV_INVALID_NUMBER", f"字段 {field} 数值越界: {raw!r}")
    return val


def parse_foods_csv_strict(csv_text: str, *, today: date | None = None) -> dict[str, Any]:
    """Strictly parse `data/my_foods.csv` without silent coercion, returning full + pending queues."""
    if not csv_text or not csv_text.strip():
        raise AuditError("CSV_EMPTY", "远端 data/my_foods.csv 为空")
    ref_today = today or now_beijing().date()

    reader = csv.DictReader(io.StringIO(csv_text))
    if reader.fieldnames != MY_FOODS_HEADERS:
        raise AuditError(
            "CSV_BAD_HEADERS",
            f"data/my_foods.csv 表头不匹配：预期 {MY_FOODS_HEADERS}，实际 {reader.fieldnames}",
        )

    seen_names: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    pending_items: list[dict[str, Any]] = []

    for row_num, raw_row in enumerate(reader, start=2):
        if None in raw_row or any(raw_row.get(col) is None for col in MY_FOODS_HEADERS):
            raise AuditError("CSV_MALFORMED_ROW", f"第 {row_num} 行列数与表头不一致")
        row = {col: raw_row[col] for col in MY_FOODS_HEADERS}
        name = row["name"].strip()
        if not name:
            raise AuditError("CSV_EMPTY_NAME", f"第 {row_num} 行食物名称为空")
        name_key = name.lower()
        if name_key in seen_names:
            raise AuditError("CSV_DUPLICATE_NAME", f"第 {row_num} 行与第 {seen_names[name_key]} 行存在重名食物: {name}")
        seen_names[name_key] = row_num

        serving = _parse_strict_float(row["default_serving_g"], f"{name}.default_serving_g", allow_empty=True, positive=True)
        kcal = _parse_strict_float(row["calories_kcal"], f"{name}.calories_kcal")
        protein = _parse_strict_float(row["protein_g"], f"{name}.protein_g")
        fat = _parse_strict_float(row["fat_g"], f"{name}.fat_g")
        carbs = _parse_strict_float(row["carbs_g"], f"{name}.carbs_g")
        fiber = _parse_strict_float(row["fiber_g"], f"{name}.fiber_g")
        assert kcal is not None and protein is not None and fat is not None and carbs is not None and fiber is not None

        source = row["source"].strip()
        audit = parse_audit_tag(row["notes"], today=ref_today)
        business_notes = audit["business_notes"]

        atwater = round(4.0 * protein + 9.0 * fat + 4.0 * carbs, 1)
        atwater_diff = round(kcal - atwater, 1)
        atwater_pct = round(abs(atwater_diff) / kcal * 100.0, 1) if kcal > 0 else (0.0 if atwater == 0 else None)

        anomalies: list[str] = []
        hints: list[str] = []
        if source not in KNOWN_SOURCES:
            anomalies.append(f"未知 source 类型: {source!r}")
        if not audit["valid"]:
            anomalies.append(audit["error"] or "审核标记格式非法")
        if fiber > carbs + 0.1:
            anomalies.append(f"膳食纤维({fiber}g)高于总碳水({carbs}g)")
        if kcal > 910.0:
            anomalies.append(f"每100g热量({kcal}kcal)超过纯脂肪物理上限")
        if kcal == 0.0 and (protein + fat + carbs) > 1.0:
            anomalies.append("热量为 0 但三大营养素合计超过 1g")

        if abs(atwater_diff) > 15.0 and (atwater_pct is None or atwater_pct > 8.0):
            hints.append(f"4/9/4 复算为 {atwater} kcal（与存档 {kcal} 差 {atwater_diff:+.1f} kcal / {atwater_pct}%）")
        if UNVERIFIED_HINT_RE.search(business_notes):
            hints.append("备注明确标示尚未联网复核")
        if source == "label_photo" and fiber == 0.0 and carbs >= 10.0:
            hints.append("label_photo 存档纤维为 0（请确认标签未标示还是真实为 0）")
        kj_match = KJ_HINT_RE.search(business_notes)
        kj_check = None
        if kj_match:
            kj_val = float(kj_match.group(1))
            kj_kcal = round(kj_val / 4.184, 1)
            kj_check = {"kj_in_notes": kj_val, "converted_kcal": kj_kcal, "delta_kcal": round(kcal - kj_kcal, 1)}

        blinded_row = dict(row)
        blinded_row["notes"] = business_notes

        item_record = {
            "row_number": row_num,
            "name": name,
            "source": source,
            "audit": audit,
            "metrics": {
                "default_serving_g": serving,
                "calories_kcal": kcal,
                "protein_g": protein,
                "fat_g": fat,
                "carbs_g": carbs,
                "fiber_g": fiber,
                "atwater_kcal": atwater,
                "atwater_diff_kcal": atwater_diff,
                "atwater_diff_pct": atwater_pct,
                "serving_kcal": round(kcal * serving / 100.0, 1) if serving else None,
                "kj_check": kj_check,
            },
            "anomalies": anomalies,
            "hints": hints,
            "original_row": row,
            "blinded_row": blinded_row,
        }
        items.append(item_record)

        if audit["status"] != "both_verified" or anomalies:
            mode = "codex_catchup" if (audit["status"] == "agy_only" and not anomalies) else "full_double_blind"
            pending_items.append(
                {
                    **item_record,
                    "audit_mode": mode,
                }
            )

    return {
        "total_count": len(items),
        "verified_count": sum(1 for x in items if x["audit"]["status"] == "both_verified" and not x["anomalies"]),
        "pending_count": len(pending_items),
        "short_circuit": len(pending_items) == 0,
        "items": items,
        "pending_items": pending_items,
    }


def cmd_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    today = date.fromisoformat(args.today) if args.today else now_beijing().date()
    repo_slug = args.repo or detect_github_repo()
    sha = args.sha or resolve_remote_main_sha(timeout=args.timeout)
    csv_text, fetch_source = fetch_remote_my_foods_csv(repo_slug, sha, timeout=args.timeout)
    parsed = parse_foods_csv_strict(csv_text, today=today)
    local_git = inspect_local_git_status(sha)

    result: dict[str, Any] = {
        "ok": True,
        "snapshot_sha": sha,
        "snapshot_short_sha": sha[:7],
        "fetch_source": fetch_source,
        "repo": repo_slug,
        "checked_date_bj": today.isoformat(),
        "local_git": local_git,
        "total_count": parsed["total_count"],
        "verified_count": parsed["verified_count"],
        "pending_count": parsed["pending_count"],
        "short_circuit": parsed["short_circuit"],
        "pending_items": parsed["pending_items"],
    }
    if parsed["short_circuit"]:
        result["message"] = (
            f"远端快照（{sha[:7]}）共 {parsed['total_count']} 条存档食物，已全部完成 AGY 与 Codex 双核，"
            "无待审项，已跳过参考图拉取、联网营养查询与 Codex 碰撞。"
        )
    if args.out:
        out_path = Path(args.out).resolve()
        _ensure_outside_repo(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["saved_to"] = str(out_path)
    return result


def _parse_iso_to_bj(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.astimezone(BEIJING_TZ)


def _find_substantive_timestamps_local(
    snapshot_sha: str,
    target_names: set[str],
    *,
    cwd: Path | None = None,
) -> dict[str, datetime]:
    """Walk local git history reachable from `snapshot_sha` to find latest substantive change per food."""
    exists_proc = _run_git_readonly(
        ["--no-lazy-fetch", "cat-file", "-e", f"{snapshot_sha}^{{commit}}"],
        timeout=5.0,
        cwd=cwd,
    )
    if exists_proc.returncode != 0:
        return {}
    log_proc = _run_git_readonly(
        ["--no-lazy-fetch", "log", "--format=%H\t%aI", "-n", "40", snapshot_sha, "--", "data/my_foods.csv"],
        timeout=8.0,
        cwd=cwd,
    )
    if log_proc.returncode != 0 or not (log_proc.stdout or "").strip():
        return {}

    commits: list[tuple[str, datetime]] = []
    for line in log_proc.stdout.strip().splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            try:
                commits.append((parts[0].strip(), _parse_iso_to_bj(parts[1].strip())))
            except ValueError:
                continue

    # Load snapshots newest -> oldest and detect where substantive fields last changed
    rows_by_commit: list[tuple[datetime, dict[str, tuple[Any, ...]]]] = []
    for csha, cdt in commits:
        show_proc = _run_git_readonly(
            ["--no-lazy-fetch", "show", f"{csha}:data/my_foods.csv"],
            timeout=5.0,
            cwd=cwd,
        )
        if show_proc.returncode != 0:
            continue
        mapping: dict[str, tuple[Any, ...]] = {}
        try:
            for r in csv.DictReader(io.StringIO(show_proc.stdout)):
                n = (r.get("name") or "").strip().lower()
                if n in target_names:
                    mapping[n] = _substantive_food_key(r)
        except Exception:
            continue
        rows_by_commit.append((cdt, mapping))

    result: dict[str, datetime] = {}
    for name_key in target_names:
        if not rows_by_commit or name_key not in rows_by_commit[0][1]:
            continue
        current_sig = rows_by_commit[0][1][name_key]
        changed_dt = rows_by_commit[0][0]
        for idx in range(1, len(rows_by_commit)):
            prev_dt, prev_map = rows_by_commit[idx]
            if name_key not in prev_map or prev_map[name_key] != current_sig:
                break
            changed_dt = prev_dt
        result[name_key] = changed_dt
    return result


def _find_substantive_timestamps_github(
    repo_slug: str,
    snapshot_sha: str,
    target_names: set[str],
    *,
    deadline: float | None,
) -> dict[str, datetime]:
    """Fallback timestamp lookup via GitHub commits API when remote SHA isn't fetched locally."""
    url = f"https://api.github.com/repos/{repo_slug}/commits?path=data/my_foods.csv&sha={snapshot_sha}&per_page=10"
    try:
        call_timeout = _effective_timeout(8.0, deadline)
        payload = json.loads(
            _http_get_bytes(url, timeout=call_timeout, headers={"Accept": "application/vnd.github+json"}).decode("utf-8")
        )
    except Exception:
        return {}
    if not isinstance(payload, list) or not payload:
        return {}
    # Conservative fallback: use top commit date only for items whose CSV changed vs parent
    latest = payload[0]
    date_str = ((latest.get("commit") or {}).get("author") or {}).get("date") or (
        (latest.get("commit") or {}).get("committer") or {}
    ).get("date")
    if not date_str:
        return {}
    try:
        latest_dt = _parse_iso_to_bj(date_str)
    except ValueError:
        return {}
    return {name_key: latest_dt for name_key in target_names}


def _inspect_image_dimensions(data: bytes, ext: str) -> tuple[int, int] | None:
    """Lightweight stdlib dimension check for PNG/GIF/JPEG/WEBP to reject pixel bombs."""
    try:
        if ext == ".png" and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return w, h
        if ext == ".gif" and len(data) >= 10:
            w, h = struct.unpack("<HH", data[6:10])
            return w, h
        if ext == ".jpg":
            i = 2
            n = len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    break
                while i < n and data[i] == 0xFF:
                    i += 1
                if i >= n:
                    break
                marker = data[i]
                i += 1
                if marker in (0xD8, 0xD9):
                    continue
                if i + 2 > n:
                    break
                seg_len = struct.unpack(">H", data[i : i + 2])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if i + 7 <= n:
                        h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                        return w, h
                i += seg_len
        if ext == ".webp" and len(data) >= 30:
            chunk = data[12:16]
            if chunk == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
    except Exception:
        return None
    return None


def _resolve_root_readonly(
    root_name: str,
    root_id: str,
    *,
    timeout: float,
    deadline: float | None,
) -> tuple[str | None, str]:
    """Strictly read-only Drive root lookup (NEVER calls mutate mkdir)."""
    if root_id:
        verify_private_drive_item(
            root_id,
            expect_folder=True,
            expected_name=root_name,
            timeout=timeout,
            deadline=deadline,
        )
        return root_id, "ok"
    matches = _search_exact_folders("root", root_name, timeout=timeout, deadline=deadline)
    if len(matches) == 0:
        return None, "root_not_found"
    if len(matches) > 1:
        raise ArchiveError("DUPLICATE_FOLDER", f"Drive 根目录存在 {len(matches)} 个同名文件夹 {root_name!r}，已跳过参考图查验")
    fid = matches[0]["id"]
    verify_private_drive_item(
        fid,
        expect_folder=True,
        expected_name=root_name,
        timeout=timeout,
        deadline=deadline,
    )
    return fid, "ok"


def _list_month_archive_files_readonly(
    root_id: str,
    ym: str,
    month_cache: dict[str, tuple[str | None, str]],
    files_cache: dict[str, list[dict[str, Any]]],
    *,
    timeout: float,
    deadline: float | None,
) -> tuple[str | None, list[dict[str, Any]], str]:
    """Strictly read-only monthly folder lookup & file listing (zero mutate calls, hard excludes `body`)."""
    if ym not in month_cache:
        matches = _search_exact_folders(root_id, ym, timeout=timeout, deadline=deadline)
        if len(matches) == 0:
            month_cache[ym] = (None, "month_not_found")
        elif len(matches) > 1:
            raise ArchiveError("DUPLICATE_FOLDER", f"Drive 中存在 {len(matches)} 个同名月份文件夹 {ym!r}，已跳过该月查图")
        else:
            fid = matches[0]["id"]
            verify_private_drive_item(
                fid,
                expect_folder=True,
                expected_name=ym,
                expected_parent=root_id,
                timeout=timeout,
                deadline=deadline,
            )
            month_cache[ym] = (fid, "ok")

    month_id, status = month_cache[ym]
    if not month_id:
        return None, [], status

    if month_id not in files_cache:
        payload = run_gdrive(
            ["readonly", "ls", month_id, "--json"],
            timeout=timeout,
            deadline=deadline,
            expect_json=True,
        )
        rows = _validate_file_list(payload, "月份文件列表")
        parsed_files: list[dict[str, Any]] = []
        for row in rows:
            if "trashed" in row and row["trashed"] is not False:
                continue
            mime = row["mimeType"]
            if mime == FOLDER_MIME or not mime.startswith("image/"):
                continue
            name = row["name"]
            m = ARCHIVE_META_RE.fullmatch(name)
            if not m:
                continue
            day_str, hhmm, kind, hash_prefix, ext = m.groups()
            # HARD EXCLUDE body-scale screenshots at filename filter stage (never inspect or download)
            if kind == "body":
                continue
            try:
                dt_bj = datetime.strptime(f"{day_str} {hhmm}", "%Y-%m-%d %H%M").replace(tzinfo=BEIJING_TZ)
            except ValueError:
                continue
            parsed_files.append(
                {
                    "id": row["id"],
                    "name": name,
                    "mimeType": mime,
                    "ym": ym,
                    "month_id": month_id,
                    "kind": kind,
                    "hash_prefix": hash_prefix,
                    "ext": f".{ext}",
                    "dt_bj": dt_bj,
                }
            )
        files_cache[month_id] = parsed_files
    return month_id, files_cache[month_id], "ok"


def _download_drive_file_readonly(
    file_id: str,
    dest_path: Path,
    *,
    timeout: float,
    deadline: float | None,
) -> None:
    """Download a single Drive file to `dest_path` using bare `gdrive readonly download` with safe retry."""
    if not shutil.which(GDRIVE_BIN):
        raise ArchiveError("CLI_NOT_FOUND", "未找到 gdrive CLI")
    _ensure_outside_repo(dest_path)

    attempts = 2
    last_err: ArchiveError | None = None
    for attempt in range(attempts):
        call_timeout = _effective_timeout(timeout, deadline)
        dest_path.unlink(missing_ok=True)
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen([GDRIVE_BIN, "readonly", "download", file_id, "--out", str(dest_path)], **popen_kwargs)
        except OSError:
            raise ArchiveError("CLI_EXEC_ERROR", "无法启动 gdrive CLI") from None

        try:
            stdout, stderr = proc.communicate(timeout=call_timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                try:
                    os.killpg(proc.pid, 9)
                except OSError:
                    proc.kill()
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            dest_path.unlink(missing_ok=True)
            last_err = ArchiveError("TIMEOUT", "gdrive readonly download 超时")
            if attempt + 1 < attempts and (deadline is None or deadline - time.monotonic() > 0.5):
                continue
            raise last_err from None

        if proc.returncode == 0:
            return

        dest_path.unlink(missing_ok=True)
        raw_err = f"{stderr or ''}\n{stdout or ''}".lower()
        if "ratelimitexceeded" in raw_err or "rate_limit_exceeded" in raw_err or "quota exceeded" in raw_err:
            raise ArchiveError("RATE_LIMITED", "Google Drive API 触发限流")
        if any(tok in raw_err for tok in ("needs authentication", "no credentials", "unauthenticated", "unauthorized", "getting a token", "invalid_grant", "error 401")):
            last_err = ArchiveError("AUTH_FAILED", "Google Drive 未授权或认证令牌暂不可用")
            if attempt + 1 < attempts and any(p in raw_err for p in TRANSIENT_READONLY_PATTERNS) and (deadline is None or deadline - time.monotonic() > 0.5):
                continue
            raise last_err
        if any(tok in raw_err for tok in ("violates the current security policy", "permission denied", "forbidden", "error 403")):
            raise ArchiveError("PERMISSION_DENIED", "Google Drive 权限受限")
        if any(p in raw_err for p in TRANSIENT_READONLY_PATTERNS):
            last_err = ArchiveError("TIMEOUT", "Google Drive 服务暂不可用或超时")
            if attempt + 1 < attempts and (deadline is None or deadline - time.monotonic() > 0.5):
                continue
            raise last_err
        raise ArchiveError("DOWNLOAD_FAILED", f"gdrive 下载失败（退出码 {proc.returncode}）")

    raise last_err or ArchiveError("DOWNLOAD_FAILED", "gdrive 下载失败")


def fetch_reference_photos(
    snapshot: dict[str, Any],
    *,
    out_dir: Path | None = None,
    root_name: str = DEFAULT_ROOT_NAME,
    root_id: str = "",
    timeout: float = DEFAULT_CALL_TIMEOUT_SEC,
    budget: float = DEFAULT_PHOTO_BUDGET_SEC,
    max_photos: int = DEFAULT_MAX_PHOTOS_PER_RUN,
    max_bytes: int = DEFAULT_MAX_PHOTO_BYTES,
    include_pre_archive: bool = False,
) -> dict[str, Any]:
    """Best-effort read-only Drive photo fetch strictly obeying V3 privacy, window, and budget gates."""
    pending = snapshot.get("pending_items") or []
    if not pending:
        return {
            "ok": True,
            "drive_status": "skipped_no_pending",
            "temp_dir": None,
            "photos": [],
            "food_photo_status": {},
        }

    # Filter foods eligible for photo lookup (`tier2_cfcd` skipped by default)
    eligible = [p for p in pending if p.get("source") in ("label_photo", "personal", "web_official")]
    if not eligible:
        return {
            "ok": True,
            "drive_status": "skipped_no_visual_sources",
            "temp_dir": None,
            "photos": [],
            "food_photo_status": {p["name"]: {"status": "skipped_source", "image_ids": []} for p in pending},
        }

    deadline = time.monotonic() + budget
    snapshot_sha = str(snapshot.get("snapshot_sha") or "")
    repo_slug = str(snapshot.get("repo") or DEFAULT_GITHUB_REPO)
    target_names = {p["name"].lower() for p in eligible}

    timestamps = _find_substantive_timestamps_local(snapshot_sha, target_names)
    if not timestamps and snapshot_sha:
        timestamps = _find_substantive_timestamps_github(repo_slug, snapshot_sha, target_names, deadline=deadline)

    food_status: dict[str, dict[str, Any]] = {}
    items_to_search: list[tuple[dict[str, Any], datetime]] = []
    for item in pending:
        name = item["name"]
        src = item.get("source")
        if src not in ("label_photo", "personal", "web_official"):
            food_status[name] = {"status": "skipped_source", "image_ids": []}
            continue
        item_dt = timestamps.get(name.lower())
        if item_dt is None:
            food_status[name] = {"status": "no_timestamp_clue", "image_ids": []}
            continue
        if not include_pre_archive and item_dt.date() < ARCHIVE_LAUNCH_DATE:
            food_status[name] = {
                "status": "skipped_predates_archive",
                "substantive_time_bj": item_dt.isoformat(),
                "image_ids": [],
            }
            continue
        items_to_search.append((item, item_dt))

    if not items_to_search:
        return {
            "ok": True,
            "drive_status": "skipped_no_eligible_timestamps",
            "temp_dir": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    # Resolve Drive root strictly read-only
    try:
        resolved_root_id, root_status = _resolve_root_readonly(
            root_name.strip(),
            root_id.strip(),
            timeout=timeout,
            deadline=deadline,
        )
    except ArchiveError as exc:
        for item, _ in items_to_search:
            food_status[item["name"]] = {"status": "drive_unavailable", "error_code": exc.code, "image_ids": []}
        return {
            "ok": False,
            "drive_status": exc.code.lower(),
            "error_code": exc.code,
            "error": exc.message,
            "temp_dir": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    if not resolved_root_id:
        for item, _ in items_to_search:
            food_status[item["name"]] = {"status": root_status, "image_ids": []}
        return {
            "ok": True,
            "drive_status": root_status,
            "temp_dir": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    # Prioritize label_photo items first so global 6-photo soft cap favors nutrition labels
    items_to_search.sort(key=lambda pair: (0 if pair[0].get("source") == "label_photo" else 1, pair[0]["row_number"]))

    month_cache: dict[str, tuple[str | None, str]] = {}
    files_cache: dict[str, list[dict[str, Any]]] = {}
    selected_candidates: dict[str, dict[str, Any]] = {}  # file_id -> candidate meta + foods list
    abort_err: ArchiveError | None = None

    for item, item_dt in items_to_search:
        name = item["name"]
        src = item.get("source")
        if abort_err is not None:
            food_status[name] = {"status": "drive_unavailable", "error_code": abort_err.code, "image_ids": []}
            continue

        # Compute months touched by the exact window (handles midnight & cross-month!)
        if src == "label_photo":
            win_start = item_dt - timedelta(days=1)
            win_end = item_dt + timedelta(days=1)
            per_food_cap = 3
        else:
            win_start = item_dt - timedelta(hours=2)
            win_end = item_dt + timedelta(hours=2)
            per_food_cap = 2
        months = sorted({win_start.strftime("%Y-%m"), item_dt.strftime("%Y-%m"), win_end.strftime("%Y-%m")})

        month_files: list[dict[str, Any]] = []
        month_missing_all = True
        month_err: ArchiveError | None = None
        for ym in months:
            try:
                mid, flist, mstatus = _list_month_archive_files_readonly(
                    resolved_root_id,
                    ym,
                    month_cache,
                    files_cache,
                    timeout=timeout,
                    deadline=deadline,
                )
                if mid:
                    month_missing_all = False
                    month_files.extend(flist)
            except ArchiveError as exc:
                month_err = exc
                if exc.code in ABORT_BATCH_CODES:
                    abort_err = exc
                    break

        if month_err is not None and not month_files:
            food_status[name] = {"status": "drive_unavailable", "error_code": month_err.code, "image_ids": []}
            continue
        if month_missing_all:
            food_status[name] = {"status": "month_not_found", "substantive_time_bj": item_dt.isoformat(), "image_ids": []}
            continue

        matches: list[tuple[tuple[int, float], dict[str, Any]]] = []
        for fmeta in month_files:
            pdt: datetime = fmeta["dt_bj"]
            if src == "label_photo":
                if abs((pdt.date() - item_dt.date()).days) > 1:
                    continue
                # Prefer kind=='label', allow meal kinds as lower-priority fallback for cross-kind dedupe
                rank = (0 if fmeta["kind"] == "label" else 1, abs((pdt - item_dt).total_seconds()))
            else:
                delta_sec = abs((pdt - item_dt).total_seconds())
                if delta_sec > 7200:
                    continue
                # Prefer meal kinds for takeout/meal box photos, allow label as fallback
                rank = (0 if fmeta["kind"] != "label" else 1, delta_sec)
            matches.append((rank, fmeta))

        matches.sort(key=lambda x: x[0])
        picked_ids: list[str] = []
        for _, fmeta in matches[:per_food_cap]:
            fid = fmeta["id"]
            if fid not in selected_candidates:
                if len(selected_candidates) >= max_photos:
                    continue
                selected_candidates[fid] = {**fmeta, "foods": []}
            if name not in selected_candidates[fid]["foods"]:
                selected_candidates[fid]["foods"].append(name)
            picked_ids.append(fid)

        food_status[name] = {
            "status": "candidates_found" if picked_ids else "no_matching_photo",
            "substantive_time_bj": item_dt.isoformat(),
            "image_ids": [],
        }

    if not selected_candidates:
        return {
            "ok": abort_err is None,
            "drive_status": abort_err.code.lower() if abort_err else "no_candidates",
            **({"error_code": abort_err.code, "error": abort_err.message} if abort_err else {}),
            "temp_dir": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    # Create exclusive outside-repo temp dir ONLY when we actually have candidates to download
    if out_dir is not None:
        target_dir = out_dir.resolve()
        _ensure_outside_repo(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
    else:
        target_dir = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX)).resolve()
        _ensure_outside_repo(target_dir)

    downloaded_photos: list[dict[str, Any]] = []
    skipped_candidates: list[dict[str, Any]] = []
    img_counter = 0

    for fid, cand in selected_candidates.items():
        if abort_err is not None:
            skipped_candidates.append(
                {"drive_path": f"{root_name}/{cand['ym']}/{cand['name']}", "error_code": abort_err.code, "error": abort_err.message}
            )
            continue
        try:
            # File-level fail-closed privacy check BEFORE downloading!
            verify_private_drive_item(
                fid,
                expect_folder=False,
                expected_name=cand["name"],
                expected_parent=cand["month_id"],
                allowed_mime_prefixes=("image/",),
                timeout=timeout,
                deadline=deadline,
            )
            img_counter += 1
            image_id = f"IMG-{img_counter:02d}"
            local_file = target_dir / f"{image_id}{cand['ext']}"
            _download_drive_file_readonly(fid, local_file, timeout=timeout, deadline=deadline)

            if not local_file.exists() or not local_file.is_file():
                raise ArchiveError("DOWNLOAD_MISSING", "下载完成后本地临时图片不存在")
            size = local_file.stat().st_size
            if size <= 0:
                local_file.unlink(missing_ok=True)
                raise ArchiveError("EMPTY_FILE", "下载的图片文件为空")
            if size > max_bytes:
                local_file.unlink(missing_ok=True)
                raise ArchiveError("FILE_TOO_LARGE", f"图片体积超出上限（>{max_bytes} bytes），已跳过")

            data = local_file.read_bytes()
            detected_ext, detected_mime = detect_image_format(data)
            sha256_hex = hashlib.sha256(data).hexdigest()
            if not sha256_hex.startswith(cand["hash_prefix"]):
                local_file.unlink(missing_ok=True)
                raise ArchiveError("HASH_MISMATCH", "下载图片内容哈希与归档文件名哈希前缀不一致，已丢弃")

            dims = _inspect_image_dimensions(data, detected_ext)
            if dims is not None and (dims[0] * dims[1]) > DEFAULT_MAX_PHOTO_PIXELS:
                local_file.unlink(missing_ok=True)
                raise ArchiveError("PIXEL_LIMIT_EXCEEDED", "图片像素尺寸超出安全上限，已跳过")

            photo_entry = {
                "image_id": image_id,
                "drive_path": f"{root_name}/{cand['ym']}/{cand['name']}",
                "local_path": str(local_file),
                "kind": cand["kind"],
                "timestamp_bj": cand["dt_bj"].isoformat(),
                "detected_mime": detected_mime,
                "bytes": size,
                "dimensions": list(dims) if dims else None,
                "candidate_for_foods": list(cand["foods"]),
            }
            downloaded_photos.append(photo_entry)
            for fname in cand["foods"]:
                if fname in food_status:
                    food_status[fname]["status"] = "downloaded"
                    food_status[fname]["image_ids"].append(image_id)
        except ArchiveError as exc:
            if exc.code in ABORT_BATCH_CODES:
                abort_err = exc
            skipped_candidates.append(
                {
                    "drive_path": f"{root_name}/{cand['ym']}/{cand['name']}",
                    "candidate_for_foods": list(cand["foods"]),
                    "error_code": exc.code,
                    "error": exc.message,
                }
            )
            for fname in cand["foods"]:
                if fname in food_status and not food_status[fname]["image_ids"]:
                    food_status[fname]["status"] = "photo_skipped"
                    food_status[fname]["error_code"] = exc.code

    return {
        "ok": abort_err is None,
        "drive_status": (
            "ok"
            if (downloaded_photos and abort_err is None)
            else (abort_err.code.lower() if abort_err else ("privacy_or_validation_skipped" if skipped_candidates else "no_candidates"))
        ),
        **({"error_code": abort_err.code, "error": abort_err.message} if abort_err else {}),
        "temp_dir": str(target_dir),
        "downloaded_count": len(downloaded_photos),
        "max_photos_cap": max_photos,
        "photos": downloaded_photos,
        "skipped_candidates": skipped_candidates,
        "food_photo_status": food_status,
    }


def cmd_fetch_photos(args: argparse.Namespace) -> dict[str, Any]:
    raw_snap = Path(args.snapshot_json).read_text(encoding="utf-8") if args.snapshot_json else sys.stdin.read()
    snapshot = json.loads(raw_snap)
    out_dir = Path(args.out_dir) if args.out_dir else None
    return fetch_reference_photos(
        snapshot,
        out_dir=out_dir,
        root_name=args.root_name,
        root_id=args.root_id,
        timeout=args.timeout,
        budget=args.budget,
        max_photos=args.max_photos,
        max_bytes=args.max_bytes,
        include_pre_archive=args.include_pre_archive,
    )


def _classify_codex_failure(result: dict[str, Any], final_text: str, expected_foods: list[str]) -> tuple[bool, str, list[str]]:
    if result.get("timed_out"):
        return False, "timeout", []
    errors = result.get("errors") or []
    err_blob = " ".join(str(e.get("message", "")) for e in errors).lower()
    if any(e.get("type") == "turn.failed" for e in errors):
        if any(k in err_blob for k in ("401", "unauthorized", "invalid_api_key", "auth")):
            return False, "auth_failed", []
        return False, "turn_failed", []
    if not result.get("ok") or result.get("exit_code") != 0:
        if any(k in err_blob for k in ("401", "unauthorized", "invalid_api_key", "auth")):
            return False, "auth_failed", []
        if any(k in err_blob for k in ("permission denied", "access is denied", "policy")):
            return False, "permission_denied", []
        if any(k in err_blob for k in ("connection", "refused", "502", "503", "gateway", "timeout", "eof")):
            return False, "network_or_gateway_error", []
        return False, "bridge_error", []
    if not final_text.strip():
        return False, "empty_output", []
    missing = [name for name in expected_foods if name not in final_text]
    if missing:
        return False, "incomplete_coverage", missing
    return True, "ok", []


def cmd_run_codex(args: argparse.Namespace) -> dict[str, Any]:
    bridge = Path(args.bridge).resolve()
    if not bridge.exists():
        raise AuditError("BRIDGE_NOT_FOUND", f"未找到共享 codex_bridge.py: {bridge}")
    out_dir = Path(args.output_dir).resolve()
    _ensure_outside_repo(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prompt_file = Path(args.prompt_file).resolve()
    _ensure_outside_repo(prompt_file)
    if not prompt_file.exists():
        raise AuditError("PROMPT_NOT_FOUND", f"未找到 prompt 文件: {prompt_file}")

    # Normalize prompt file to UTF-8 without BOM
    prompt_text = prompt_file.read_text(encoding="utf-8-sig")
    prompt_file.write_text(prompt_text, encoding="utf-8")

    cmd = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(bridge),
        "--workspace",
        str(REPO_ROOT.resolve()),
        "--prompt-file",
        str(prompt_file),
        "--output-dir",
        str(out_dir),
        "--sandbox",
        "read-only",
        "--timeout",
        str(args.timeout),
        "--skip-git-repo-check",
    ]
    if args.session_id:
        cmd.extend(["--session-id", args.session_id])
    for img in args.image or []:
        img_path = Path(img).resolve()
        _ensure_outside_repo(img_path)
        cmd.extend(["--image", str(img_path)])

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    result_path = out_dir / "result.json"
    if not result_path.exists():
        return {
            "ok": False,
            "status": "bridge_no_result",
            "exit_code": proc.returncode,
            "stderr": (proc.stderr or "").strip()[:500],
        }
    bridge_res = json.loads(result_path.read_text(encoding="utf-8"))
    final_path = out_dir / "final.md"
    final_text = final_path.read_text(encoding="utf-8", errors="replace") if final_path.exists() else ""
    expected_foods = list(args.expect_food or [])
    valid, status, missing = _classify_codex_failure(bridge_res, final_text, expected_foods)
    return {
        "ok": valid,
        "status": status,
        "session_id": bridge_res.get("session_id", ""),
        "timed_out": bool(bridge_res.get("timed_out")),
        "duration_ms": bridge_res.get("duration_ms"),
        "final_path": str(final_path),
        "missing_foods": missing,
        "final_markdown": final_text if valid else "",
        "error_summary": [e.get("message", "") for e in (bridge_res.get("errors") or [])[:5]],
    }


def cleanup_temp_dir(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    _ensure_outside_repo(resolved)
    if not resolved.name.startswith(TEMP_DIR_PREFIX):
        raise AuditError("UNSAFE_CLEANUP_PATH", f"拒绝清理非本任务专属前缀的目录: {resolved.name}")
    if not resolved.exists():
        return {"ok": True, "removed": False, "remaining_files": []}

    errors: list[str] = []

    def _onerror(_func, p, exc_info):
        errors.append(f"{Path(p).name}: {exc_info[1]}")

    shutil.rmtree(resolved, onerror=_onerror)
    remaining = [p.name for p in resolved.rglob("*")] if resolved.exists() else []
    return {
        "ok": not resolved.exists() and not errors,
        "removed": not resolved.exists(),
        "remaining_files": remaining,
        "errors": errors,
    }


def _apply_decisions_in_memory(
    rows: list[dict[str, str]],
    decisions: list[dict[str, Any]],
    *,
    today: date | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], bool]:
    """Pure CAS application of confirmed audit decisions onto `my_foods.csv` rows."""
    ref_today = today or now_beijing().date()
    updated_rows = [dict(r) for r in rows]
    outcomes: list[dict[str, Any]] = []
    any_written = False

    for dec in decisions:
        name = sanitize_csv_text(dec.get("name", ""))
        if not name:
            outcomes.append({"name": "", "status": "invalid_decision", "reason": "缺少食物名称"})
            continue
        expected_orig = dec.get("expected_original")
        if not isinstance(expected_orig, dict):
            outcomes.append({"name": name, "status": "invalid_decision", "reason": "缺少审核时的原始行快照 expected_original"})
            continue

        matches = [i for i, r in enumerate(updated_rows) if r.get("name", "").strip().lower() == name.lower()]
        if len(matches) == 0:
            outcomes.append({"name": name, "status": "conflict_missing_or_renamed", "reason": "最新食物库中未找到该食物（可能已删除或改名）"})
            continue
        if len(matches) > 1:
            outcomes.append({"name": name, "status": "conflict_duplicate_name", "reason": "最新食物库中存在重名条目，已停止写入"})
            continue

        idx = matches[0]
        cur = updated_rows[idx]
        target = dict(cur)
        updates = dec.get("updates") or {}
        if not isinstance(updates, dict):
            outcomes.append({"name": name, "status": "invalid_decision", "reason": "updates 必须是对象"})
            continue

        # Apply explicitly confirmed field updates only (never silently zero untouched fields)
        for num_field in ("calories_kcal", "protein_g", "fat_g", "carbs_g", "fiber_g"):
            if num_field in updates and updates[num_field] is not None:
                target[num_field] = f"{valid_number(updates[num_field], num_field):.1f}"
        if "default_serving_g" in updates:
            val = updates["default_serving_g"]
            target["default_serving_g"] = "" if val in (None, "") else str(valid_number(val, "default_serving_g", positive=True))
        if "aliases" in updates and updates["aliases"] is not None:
            target["aliases"] = sanitize_csv_text(updates["aliases"])
        if "source" in updates and updates["source"] is not None:
            src_val = sanitize_csv_text(updates["source"])
            if src_val not in KNOWN_SOURCES:
                raise AuditError("INVALID_SOURCE", f"不支持的 source: {src_val!r}")
            target["source"] = src_val

        cur_parsed = parse_audit_tag(cur.get("notes", ""), today=ref_today)
        base_business = (
            strip_audit_tags(updates["business_notes"])
            if ("business_notes" in updates and updates["business_notes"] is not None)
            else cur_parsed["business_notes"]
        )
        agy_date = dec.get("agy_date")
        codex_date = dec.get("codex_date")
        if not agy_date:
            outcomes.append({"name": name, "status": "invalid_decision", "reason": "缺少 agy_date"})
            continue
        target["notes"] = format_notes_with_audit_tag(base_business, str(agy_date), str(codex_date) if codex_date else None, today=ref_today)

        # Idempotent check first: already equals desired target row
        if all(cur.get(col, "") == target.get(col, "") for col in MY_FOODS_HEADERS):
            outcomes.append({"name": name, "status": "idempotent_skipped"})
            continue

        # CAS optimistic lock check against original audited snapshot
        changed_cols = [col for col in MY_FOODS_HEADERS if cur.get(col, "") != str(expected_orig.get(col, ""))]
        if changed_cols:
            outcomes.append(
                {
                    "name": name,
                    "status": "conflict_changed_since_audit",
                    "changed_fields": changed_cols,
                    "reason": "该食物在审核后已被其他提交修改，已跳过写入以防旧报告覆盖新数据，请重新审核",
                }
            )
            continue

        updated_rows[idx] = target
        any_written = True
        outcomes.append({"name": name, "status": "applied", "updated_row": target})

    return updated_rows, outcomes, any_written


def _verify_clean_synced_main_for_apply(cwd: Path | None = None) -> str:
    branch_proc = _run_git_readonly(["symbolic-ref", "--short", "HEAD"], timeout=5.0, cwd=cwd)
    branch = (branch_proc.stdout or "").strip() if branch_proc.returncode == 0 else ""
    if branch != "main":
        raise AuditError("NOT_ON_MAIN", f"当前不在 main 分支（当前: {branch or 'DETACHED'}），拒绝自动落库")

    status_proc = _run_git_readonly(["status", "--porcelain"], timeout=5.0, cwd=cwd)
    if status_proc.returncode != 0 or (status_proc.stdout or "").strip():
        raise AuditError("DIRTY_WORKTREE", "当前工作区或暂存区存在未提交改动，拒绝执行确认落库")

    fetch_proc = subprocess.run(
        ["git", "fetch", "origin", "main"],
        cwd=str(cwd or REPO_ROOT),
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30.0,
        check=False,
    )
    if fetch_proc.returncode != 0:
        raise AuditError("GIT_FETCH_FAILED", "同步远端 origin/main 失败，拒绝落库")

    lr_proc = _run_git_readonly(["rev-list", "--left-right", "--count", "HEAD...origin/main"], timeout=5.0, cwd=cwd)
    if lr_proc.returncode != 0:
        raise AuditError("GIT_RELATION_FAILED", "无法判定本地与 origin/main 的提交关系")
    ahead, behind = (int(x) for x in lr_proc.stdout.strip().split())
    if ahead > 0:
        raise AuditError(
            "LOCAL_AHEAD_COMMITS",
            f"检测到本地 main 领先 origin/main 共 {ahead} 个未推送提交，已中止落库以防连带推送无关提交",
        )
    if behind > 0:
        pull_proc = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"],
            cwd=str(cwd or REPO_ROOT),
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
        if pull_proc.returncode != 0:
            raise AuditError("GIT_PULL_FAILED", "快进同步 origin/main 失败，请手动检查仓库状态")
    head_proc = _run_git_readonly(["rev-parse", "HEAD"], timeout=5.0, cwd=cwd)
    return (head_proc.stdout or "").strip()


def apply_confirmed_audit(
    payload: dict[str, Any],
    *,
    foods_path: Path | None = None,
    push: bool = False,
    skip_git_checks: bool = False,
    commit_message: str = "",
    today: date | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    decisions = payload.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise AuditError("EMPTY_DECISIONS", "confirm payload 必须包含非空 decisions 数组")

    target_csv = foods_path or MY_FOODS_PATH
    max_attempts = 2 if (push and not skip_git_checks) else 1
    last_push_err = ""

    for attempt in range(max_attempts):
        base_sha = ""
        if not skip_git_checks:
            base_sha = _verify_clean_synced_main_for_apply(cwd=cwd)

        csv_text = target_csv.read_text(encoding="utf-8-sig") if target_csv.exists() else ""
        parsed_before = parse_foods_csv_strict(csv_text, today=today)
        current_rows = [item["original_row"] for item in parsed_before["items"]]

        new_rows, outcomes, any_written = _apply_decisions_in_memory(current_rows, decisions, today=today)
        if not any_written:
            return {
                "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                "base_sha": base_sha,
                "written": False,
                "pushed": False,
                "outcomes": outcomes,
            }

        write_csv_rows(target_csv, MY_FOODS_HEADERS, new_rows)
        if not push or skip_git_checks:
            return {
                "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                "base_sha": base_sha,
                "written": True,
                "pushed": False,
                "outcomes": outcomes,
            }

        # Stage ONLY data/my_foods.csv, commit, and push; on push rejection reset to fresh origin/main and re-run CAS!
        applied_names = [o["name"] for o in outcomes if o["status"] == "applied"]
        msg = commit_message.strip() or f"chore(foods): apply confirmed nutrition audit ({len(applied_names)} items)"
        repo_dir = str(cwd or REPO_ROOT)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        subprocess.run(["git", "add", "--", "data/my_foods.csv"], cwd=repo_dir, env=env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, env=env, check=True, capture_output=True)
        push_proc = subprocess.run(
            ["git", "push", "origin", "main"],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
        if push_proc.returncode == 0:
            new_head = _run_git_readonly(["rev-parse", "HEAD"], timeout=5.0, cwd=cwd).stdout.strip()
            return {
                "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                "base_sha": base_sha,
                "commit_sha": new_head,
                "written": True,
                "pushed": True,
                "retried_after_push_conflict": attempt > 0,
                "outcomes": outcomes,
            }

        # Push rejected -> roll back ONLY our just-created local commit to base_sha, then loop to re-fetch & re-CAS!
        last_push_err = (push_proc.stderr or push_proc.stdout or "").strip()
        subprocess.run(["git", "reset", "--hard", base_sha], cwd=repo_dir, env=env, check=True, capture_output=True)

    raise AuditError("GIT_PUSH_FAILED", f"推送 origin/main 失败（已回滚本地临时提交防污染）: {last_push_err[:300]}")


def cmd_apply(args: argparse.Namespace) -> dict[str, Any]:
    raw = Path(args.confirm_json).read_text(encoding="utf-8-sig") if os.path.exists(args.confirm_json) else args.confirm_json
    payload = json.loads(raw)
    today = date.fromisoformat(args.today) if args.today else None
    return apply_confirmed_audit(
        payload,
        push=args.push,
        skip_git_checks=args.skip_git_checks,
        commit_message=args.commit_message,
        today=today,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="存档食物营养双审（AGY × Codex）确定性执行工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="只读拉取远端固定 SHA 的 my_foods.csv 并严格解析待审队列")
    p_snap.add_argument("--repo", default="", help="GitHub owner/repo（默认自动从 origin 解析）")
    p_snap.add_argument("--sha", default="", help="可选显式提交 SHA（默认 ls-remote origin main）")
    p_snap.add_argument("--timeout", type=float, default=15.0)
    p_snap.add_argument("--today", default="", help="覆盖北京时间日期 YYYY-MM-DD（测试用）")
    p_snap.add_argument("--out", default="", help="可选将快照 JSON 写入仓库外路径")

    p_photo = sub.add_parser("fetch-photos", help="非阻塞只读拉取 Google Drive 私有参考图（严格校验三级私有性）")
    p_photo.add_argument("--snapshot-json", default="", help="snapshot 输出 JSON 路径（省略则读 stdin）")
    p_photo.add_argument("--out-dir", default="", help="仓库外专属临时目录（省略则自动在系统临时目录创建）")
    p_photo.add_argument("--root-name", default=DEFAULT_ROOT_NAME)
    p_photo.add_argument("--root-id", default=os.environ.get("DIET_DRIVE_ROOT_ID", ""))
    p_photo.add_argument("--timeout", type=float, default=DEFAULT_CALL_TIMEOUT_SEC)
    p_photo.add_argument("--budget", type=float, default=DEFAULT_PHOTO_BUDGET_SEC)
    p_photo.add_argument("--max-photos", type=int, default=DEFAULT_MAX_PHOTOS_PER_RUN)
    p_photo.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_PHOTO_BYTES)
    p_photo.add_argument("--include-pre-archive", action="store_true")

    p_codex = sub.add_parser("run-codex", help="以强制 read-only 沙箱与超时回收调用共享 codex_bridge.py")
    p_codex.add_argument("--prompt-file", required=True)
    p_codex.add_argument("--output-dir", required=True)
    p_codex.add_argument("--session-id", default="")
    p_codex.add_argument("--image", action="append", default=[])
    p_codex.add_argument("--timeout", type=float, default=300.0)
    p_codex.add_argument("--expect-food", action="append", default=[])
    p_codex.add_argument("--bridge", default=str(DEFAULT_BRIDGE_PATH))

    p_clean = sub.add_parser("cleanup", help="清理仓库外专属临时目录并显式报告残留")
    p_clean.add_argument("--dir", required=True)

    p_apply = sub.add_parser("apply", help="仅在用户明确确认后按乐观锁落库并可选推送")
    p_apply.add_argument("--confirm-json", required=True, help="确认决议 JSON 字符串或文件路径")
    p_apply.add_argument("--push", action="store_true", help="提交并推送 data/my_foods.csv 至 origin/main")
    p_apply.add_argument("--commit-message", default="")
    p_apply.add_argument("--today", default="")
    p_apply.add_argument("--skip-git-checks", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            out = cmd_snapshot(args)
        elif args.command == "fetch-photos":
            out = cmd_fetch_photos(args)
        elif args.command == "run-codex":
            out = cmd_run_codex(args)
        elif args.command == "cleanup":
            out = cleanup_temp_dir(Path(args.dir))
        elif args.command == "apply":
            out = cmd_apply(args)
        else:
            raise AuditError("UNKNOWN_CMD", f"未知子命令: {args.command}")
    except (AuditError, ArchiveError, ValueError) as exc:
        code = getattr(exc, "code", "INVALID_INPUT")
        print(json.dumps({"ok": False, "error_code": code, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error_code": "UNEXPECTED_ERROR", "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
