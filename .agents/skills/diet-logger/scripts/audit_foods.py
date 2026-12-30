"""Deterministic backend for dual-reviewer (AGY x Codex) personal food archive audits.

Subcommands (read-only for scheduled background runs):
  - snapshot     : Fetch pinned-SHA remote `data/my_foods.csv` (zero `.git` mutation),
                   strictly parse CSV & dual-status audit tags, and output pending items.
                   Creates zero directories/files when `pending_count == 0`.
  - fetch-photos : Best-effort read-only Google Drive reference photo lookup with 3-level
                   fail-closed privacy verification, hard `body` exclusion, 20s unified
                   budget, 6-photo soft cap, fail-closed dimension checks, and exclusive
                   outside-repo temp staging with ownership marker & manifest.
  - run-codex    : Invoke trusted shared `codex_bridge.py` with forced `--sandbox read-only`,
                   verified manifest-only `--image` enforcement, anti-leak checks, outer
                   bounded timeout + process-tree cleanup, and strict output validation.
  - cleanup      : Remove audit-owned exclusive temp directory outside repo with explicit
                   ownership-marker verification and visible error reporting.

Subcommand (interactive user-confirmed write ONLY — NEVER called by scheduled runs):
  - apply        : Optimistic-lock (CAS) update, dual-tag writer, or explicit `clear_audit_tag`
                   with path-scoped commit, local-ahead protection, concurrent-worktree guard,
                   push-timeout remote verification, and push-conflict re-CAS.
"""

from __future__ import annotations

import argparse
import base64
import csv
import ctypes
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from archive_media import (
    ABORT_BATCH_CODES,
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
    ANY_AUDIT_TOKEN_RE,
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
ALLOWED_PHOTO_KINDS = frozenset({"label", "breakfast", "lunch", "dinner", "snack"})
ARCHIVE_LAUNCH_DATE = date(2026, 12, 30)
DEFAULT_PHOTO_BUDGET_SEC = 20.0
CLEANUP_RESERVE_SEC = 1.5
DEFAULT_MAX_PHOTOS_PER_RUN = 6
DEFAULT_MAX_PHOTO_BYTES = 15 * 1024 * 1024
DEFAULT_MAX_PHOTO_PIXELS = 64_000_000
TEMP_DIR_PREFIX = "diet_food_audit_"
CODEX_RUN_DIR_PREFIX = "codex_run_"
OWNER_MARKER_FILE = ".diet_food_audit_owner.json"
MANIFEST_FILE = "photo_manifest.json"
MANDATORY_CODEX_GUARD = "仅读取分析，不修改任何文件。禁止自行读取本地 `data/my_foods.csv`。"
LOCAL_HISTORY_MAX_COMMITS = 40
GITHUB_HISTORY_MAX_COMMITS = 6
_PARSE_ERROR = object()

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


if os.name == "nt":
    from ctypes import wintypes

    class _WIN32_IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _WIN32_JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _WIN32_JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _WIN32_JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _WIN32_IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class _Win32JobObject:
    """Windows Job Object for atomic termination of a process and all descendants."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JobObjectExtendedLimitInformation = 9

    def __init__(self) -> None:
        self.handle: int | None = None
        self.assigned = False
        if os.name != "nt":
            return
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        self._kernel32.SetInformationJobObject.restype = wintypes.BOOL
        self._kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        self._kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel32.TerminateJobObject.restype = wintypes.BOOL
        self._kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = self._kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _WIN32_JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._kernel32.SetInformationJobObject(
            handle, self.JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            self._kernel32.CloseHandle(handle)
            return
        self.handle = handle

    def assign(self, proc: subprocess.Popen[Any]) -> bool:
        if not self.handle or not hasattr(proc, "_handle"):
            return False
        ok = bool(self._kernel32.AssignProcessToJobObject(self.handle, int(proc._handle)))
        if ok:
            self.assigned = True
        return ok

    def terminate(self, exit_code: int = 124) -> tuple[bool, str]:
        if not self.handle:
            return False, "job object unavailable"
        if not self.assigned:
            return False, "process not assigned to job object"
        if self._kernel32.TerminateJobObject(self.handle, exit_code):
            return True, "job object terminated"
        return False, f"TerminateJobObject failed (winerror={ctypes.get_last_error()})"

    def close(self) -> None:
        if self.handle:
            try:
                self._kernel32.CloseHandle(self.handle)
            finally:
                self.handle = None


def _terminate_tree(
    proc: subprocess.Popen[Any],
    win_job: _Win32JobObject | None,
    *,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    if os.name == "nt":
        if win_job is not None and win_job.handle and win_job.assigned:
            ok, detail = win_job.terminate(124)
            if ok:
                return True, detail
        if timeout <= 0.05:
            return False, "cleanup budget exhausted before taskkill"
        try:
            tk = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=float(timeout),
                check=False,
            )
            if tk.returncode == 0:
                return True, "taskkill terminated process tree"
            # Without an assigned Job Object, parent exit does NOT prove orphan grandchildren exited!
            return False, f"job unassigned and taskkill could not verify descendants (rc={tk.returncode})"
        except Exception as exc:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            return False, f"taskkill exception: {exc}"
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        return True, "killpg terminated"
    except ProcessLookupError:
        return True, "already exited"
    except OSError as exc:
        try:
            proc.kill()
        except OSError:
            pass
        return False, f"killpg failed: {exc}"


def _safe_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _run_git_readonly(
    args: list[str],
    *,
    timeout: float = 15.0,
    deadline: float | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    call_timeout = _effective_timeout(timeout, deadline)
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
            timeout=call_timeout,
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


def _http_get_bytes(
    url: str,
    *,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
) -> bytes:
    eff_timeout = _effective_timeout(timeout, deadline) if deadline is not None else timeout
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "diet-agent-food-audit/1.0", **(headers or {})},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                raise AuditError("HTTP_STATUS", f"HTTP 状态异常: {resp.status}")
            if deadline is None:
                return resp.read()
            reader = getattr(resp, "read1", None) or resp.read
            chunks: list[bytes] = []
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    raise ArchiveError("BUDGET_EXCEEDED", "远端读取已达时间预算上限")
                raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
                sock = getattr(raw_sock, "_sock", None)
                if sock is not None and hasattr(sock, "settimeout"):
                    try:
                        sock.settimeout(min(eff_timeout, remaining))
                    except OSError:
                        pass
                chunk = reader(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
    except (AuditError, ArchiveError):
        raise
    except urllib.error.HTTPError as exc:
        raise AuditError("HTTP_ERROR", f"远端接口返回 HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise AuditError("NETWORK_ERROR", f"远端网络连接失败: {exc.reason}") from None
    except TimeoutError:
        if deadline is not None and (deadline - time.monotonic()) <= 0.1:
            raise ArchiveError("BUDGET_EXCEEDED", "远端读取已达时间预算上限") from None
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

        # Strictly guarantee zero audit-status token leakage into ANY field of blinded_row
        blinded_notes = strip_audit_tags(business_notes)
        if ANY_AUDIT_TOKEN_RE.search(blinded_notes):
            blinded_notes = "[备注含未清洗审核标记，已隐藏供 AGY 人工复核]"
            if "审核标记剥离后仍有残留" not in anomalies:
                anomalies.append("审核标记剥离后仍有残留，已对盲审隐藏备注")

        blinded_row = dict(row)
        blinded_row["notes"] = blinded_notes
        for col, val in list(blinded_row.items()):
            if col == "notes":
                continue
            if isinstance(val, str) and ANY_AUDIT_TOKEN_RE.search(val):
                cleaned_val = strip_audit_tags(val)
                blinded_row[col] = cleaned_val if not ANY_AUDIT_TOKEN_RE.search(cleaned_val) else "[含未清洗审核标记已隐藏]"
                if f"字段 {col} 含异常审核标记" not in anomalies:
                    anomalies.append(f"字段 {col} 含异常审核标记")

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
            pending_items.append({**item_record, "audit_mode": mode})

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
        "run_id": "" if parsed["short_circuit"] else secrets.token_hex(16),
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
        # Gate 14: zero-pending short-circuit NEVER creates directories or writes snapshot files!
        return result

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


def _extract_substantive_map(csv_text: str, target_names: set[str]) -> dict[str, Any] | None:
    """Extract substantive keys per food using STRICT numeric parsing; distinguish absent vs _PARSE_ERROR."""
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        if not reader.fieldnames or list(reader.fieldnames) != MY_FOODS_HEADERS:
            return None
        mapping: dict[str, Any] = {}
        for r in reader:
            if None in r or any(v is None for v in r.values()):
                return None
            n = (r.get("name") or "").strip().lower()
            if n in target_names:
                try:
                    # Strictly parse all numeric columns (never coerce empty required nutrition fields to 0.0!)
                    serving = _parse_strict_float(r.get("default_serving_g"), f"{n}.default_serving_g", allow_empty=True)
                    if serving is not None and serving <= 0:
                        raise ValueError("default_serving_g must be positive")
                    for col in ("calories_kcal", "protein_g", "fat_g", "carbs_g", "fiber_g"):
                        _parse_strict_float(r.get(col), f"{n}.{col}", allow_empty=False)
                    mapping[n] = _substantive_food_key(r)
                except (AuditError, ValueError, TypeError):
                    mapping[n] = _PARSE_ERROR
        return mapping
    except Exception:
        return None


def _resolve_change_timestamps_from_snapshots(
    rows_by_commit: list[tuple[datetime, dict[str, Any] | None]],
    target_names: set[str],
    *,
    history_truncated: bool,
) -> dict[str, datetime]:
    """Return proven substantive-change timestamps; omit foods hitting truncated/unparseable boundaries."""
    result: dict[str, datetime] = {}
    if not rows_by_commit or rows_by_commit[0][1] is None:
        return result
    head_map = rows_by_commit[0][1]
    assert head_map is not None
    for name_key in target_names:
        if name_key not in head_map or head_map[name_key] is _PARSE_ERROR:
            continue
        current_sig = head_map[name_key]
        changed_dt = rows_by_commit[0][0]
        proven = False
        hit_unparseable = False
        for idx in range(1, len(rows_by_commit)):
            prev_dt, prev_map = rows_by_commit[idx]
            if prev_map is None or prev_map.get(name_key) is _PARSE_ERROR:
                # Cannot distinguish real change from broken historical row -> fail closed!
                hit_unparseable = True
                break
            if name_key not in prev_map or prev_map[name_key] != current_sig:
                proven = True
                break
            changed_dt = prev_dt
        if proven or (not history_truncated and not hit_unparseable):
            result[name_key] = changed_dt
    return result


def _find_substantive_timestamps_local(
    snapshot_sha: str,
    target_names: set[str],
    *,
    deadline: float | None = None,
    cwd: Path | None = None,
) -> dict[str, datetime]:
    """Walk local git history reachable from `snapshot_sha` within unified `deadline`."""
    try:
        exists_proc = _run_git_readonly(
            ["--no-lazy-fetch", "cat-file", "-e", f"{snapshot_sha}^{{commit}}"],
            timeout=5.0,
            deadline=deadline,
            cwd=cwd,
        )
        if exists_proc.returncode != 0:
            return {}
        shallow_proc = _run_git_readonly(
            ["--no-lazy-fetch", "rev-parse", "--is-shallow-repository"],
            timeout=3.0,
            deadline=deadline,
            cwd=cwd,
        )
        is_shallow = shallow_proc.returncode != 0 or (shallow_proc.stdout or "").strip().lower() == "true"
        log_proc = _run_git_readonly(
            [
                "--no-lazy-fetch",
                "log",
                "--format=%H\t%aI",
                "-n",
                str(LOCAL_HISTORY_MAX_COMMITS + 1),
                snapshot_sha,
                "--",
                "data/my_foods.csv",
            ],
            timeout=5.0,
            deadline=deadline,
            cwd=cwd,
        )
    except (AuditError, ArchiveError):
        return {}
    if log_proc.returncode != 0 or not (log_proc.stdout or "").strip():
        return {}

    commits: list[tuple[str, datetime]] = []
    meta_broken = False
    for line in log_proc.stdout.strip().splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            meta_broken = True
            break
        try:
            commits.append((parts[0].strip(), _parse_iso_to_bj(parts[1].strip())))
        except ValueError:
            meta_broken = True
            break

    history_truncated = is_shallow or meta_broken or (len(commits) > LOCAL_HISTORY_MAX_COMMITS)
    if len(commits) > LOCAL_HISTORY_MAX_COMMITS:
        commits = commits[:LOCAL_HISTORY_MAX_COMMITS]

    rows_by_commit: list[tuple[datetime, dict[str, Any] | None]] = []
    for csha, cdt in commits:
        try:
            show_proc = _run_git_readonly(
                ["--no-lazy-fetch", "show", f"{csha}:data/my_foods.csv"],
                timeout=3.0,
                deadline=deadline,
                cwd=cwd,
            )
        except (AuditError, ArchiveError):
            history_truncated = True
            break
        if show_proc.returncode != 0:
            history_truncated = True
            break
        rows_by_commit.append((cdt, _extract_substantive_map(show_proc.stdout, target_names)))

    return _resolve_change_timestamps_from_snapshots(
        rows_by_commit, target_names, history_truncated=history_truncated
    )


def _find_substantive_timestamps_github(
    repo_slug: str,
    snapshot_sha: str,
    target_names: set[str],
    *,
    deadline: float | None,
) -> dict[str, datetime]:
    """Per-food substantive change timestamp via GitHub commits + Raw CSV diff within `deadline`."""
    url = (
        f"https://api.github.com/repos/{repo_slug}/commits"
        f"?path=data/my_foods.csv&sha={snapshot_sha}&per_page={GITHUB_HISTORY_MAX_COMMITS + 1}"
    )
    try:
        call_timeout = _effective_timeout(6.0, deadline)
        payload = json.loads(
            _http_get_bytes(
                url,
                timeout=call_timeout,
                headers={"Accept": "application/vnd.github+json"},
                deadline=deadline,
            ).decode("utf-8")
        )
    except Exception:
        return {}
    if not isinstance(payload, list) or not payload:
        return {}

    history_truncated = len(payload) > GITHUB_HISTORY_MAX_COMMITS
    commits_slice = payload[:GITHUB_HISTORY_MAX_COMMITS]
    rows_by_commit: list[tuple[datetime, dict[str, Any] | None]] = []

    for entry in commits_slice:
        if not isinstance(entry, dict):
            history_truncated = True
            break
        csha = str(entry.get("sha") or "").strip()
        date_str = ((entry.get("commit") or {}).get("author") or {}).get("date") or (
            (entry.get("commit") or {}).get("committer") or {}
        ).get("date")
        if not csha or not date_str:
            history_truncated = True
            break
        try:
            cdt = _parse_iso_to_bj(date_str)
            call_timeout = _effective_timeout(5.0, deadline)
            raw_url = f"https://raw.githubusercontent.com/{repo_slug}/{csha}/data/my_foods.csv"
            text = _http_get_bytes(raw_url, timeout=call_timeout, deadline=deadline).decode("utf-8-sig")
        except Exception:
            history_truncated = True
            break
        rows_by_commit.append((cdt, _extract_substantive_map(text, target_names)))

    return _resolve_change_timestamps_from_snapshots(
        rows_by_commit, target_names, history_truncated=history_truncated
    )


def _iter_isobmff_boxes(data: bytes, start: int, end: int) -> list[tuple[bytes, int, int]]:
    """Parse ISO-BMFF box children strictly within `[start, end)` returning `(btype, content_start, box_end)`."""
    boxes: list[tuple[bytes, int, int]] = []
    pos = start
    while pos + 8 <= end:
        size = struct.unpack(">I", data[pos : pos + 4])[0]
        btype = data[pos + 4 : pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                return []
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return []
        boxes.append((btype, pos + header, pos + size))
        pos += size
    return boxes if pos == end else []


def _parse_heif_dimensions(data: bytes) -> tuple[int, int] | None:
    """Strictly parse HEIC/HEIF/AVIF dimensions via ISO-BMFF meta -> pitm + iprp(ipco/ispe + ipma)."""
    top_boxes = _iter_isobmff_boxes(data, 0, len(data))
    if not top_boxes or top_boxes[0][0] != b"ftyp":
        return None
    meta_box = next((b for b in top_boxes if b[0] == b"meta"), None)
    if meta_box is None:
        return None
    _, meta_start, meta_end = meta_box
    if meta_start + 4 > meta_end:
        return None
    meta_children = _iter_isobmff_boxes(data, meta_start + 4, meta_end)
    if not meta_children:
        return None

    primary_item_id: int | None = None
    ispe_by_idx: dict[int, tuple[int, int]] = {}
    item_props: dict[int, list[int]] = {}

    for btype, cstart, cend in meta_children:
        if btype == b"pitm":
            if cstart + 6 > cend:
                return None
            version = data[cstart]
            if version == 0:
                primary_item_id = struct.unpack(">H", data[cstart + 4 : cstart + 6])[0]
            else:
                if cstart + 8 > cend:
                    return None
                primary_item_id = struct.unpack(">I", data[cstart + 4 : cstart + 8])[0]
        elif btype == b"iprp":
            iprp_children = _iter_isobmff_boxes(data, cstart, cend)
            for ptype, pstart, pend in iprp_children:
                if ptype == b"ipco":
                    prop_boxes = _iter_isobmff_boxes(data, pstart, pend)
                    for prop_idx, (ktype, kstart, kend) in enumerate(prop_boxes, start=1):
                        if ktype == b"ispe" and (kend - kstart) == 12 and data[kstart : kstart + 4] == b"\x00\x00\x00\x00":
                            w, h = struct.unpack(">II", data[kstart + 4 : kstart + 12])
                            if w > 0 and h > 0:
                                ispe_by_idx[prop_idx] = (w, h)
                elif ptype == b"ipma":
                    if pstart + 8 > pend:
                        return None
                    ver = data[pstart]
                    flags = int.from_bytes(data[pstart + 1 : pstart + 4], "big")
                    entry_count = struct.unpack(">I", data[pstart + 4 : pstart + 8])[0]
                    cur = pstart + 8
                    for _ in range(entry_count):
                        if ver < 1:
                            if cur + 3 > pend:
                                return None
                            iid = struct.unpack(">H", data[cur : cur + 2])[0]
                            cur += 2
                        else:
                            if cur + 5 > pend:
                                return None
                            iid = struct.unpack(">I", data[cur : cur + 4])[0]
                            cur += 4
                        assoc_cnt = data[cur]
                        cur += 1
                        props = item_props.setdefault(iid, [])
                        for _ in range(assoc_cnt):
                            if flags & 1:
                                if cur + 2 > pend:
                                    return None
                                raw_p = struct.unpack(">H", data[cur : cur + 2])[0]
                                cur += 2
                                props.append(raw_p & 0x7FFF)
                            else:
                                if cur + 1 > pend:
                                    return None
                                raw_p = data[cur]
                                cur += 1
                                props.append(raw_p & 0x7F)

    if primary_item_id is None or not ispe_by_idx or primary_item_id not in item_props:
        return None
    primary_dims = [ispe_by_idx[pidx] for pidx in item_props[primary_item_id] if pidx in ispe_by_idx]
    if not primary_dims:
        return None
    all_associated = list(primary_dims)
    for pids in item_props.values():
        for pidx in pids:
            if pidx in ispe_by_idx:
                all_associated.append(ispe_by_idx[pidx])
    return max(all_associated, key=lambda d: d[0] * d[1])


def _parse_gif_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse GIF logical screen AND every local image descriptor frame bound (fail closed)."""
    if len(data) < 14 or not data.startswith((b"GIF87a", b"GIF89a")):
        return None
    screen_w, screen_h = struct.unpack("<HH", data[6:10])
    if screen_w <= 0 or screen_h <= 0:
        return None
    packed = data[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    if pos >= len(data):
        return None

    max_w, max_h = screen_w, screen_h
    frame_count = 0
    n = len(data)
    while pos < n:
        sentinel = data[pos]
        pos += 1
        if sentinel == 0x3B:  # Trailer
            break
        if sentinel == 0x21:  # Extension block
            if pos >= n:
                return None
            pos += 1  # extension label
            while True:
                if pos >= n:
                    return None
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
                if pos > n:
                    return None
        elif sentinel == 0x2C:  # Image Descriptor
            if pos + 9 > n:
                return None
            left, top, fw, fh, ipacked = struct.unpack("<HHHHB", data[pos : pos + 9])
            pos += 9
            if fw <= 0 or fh <= 0:
                return None
            max_w = max(max_w, left + fw, fw)
            max_h = max(max_h, top + fh, fh)
            frame_count += 1
            if ipacked & 0x80:
                pos += 3 * (1 << ((ipacked & 0x07) + 1))
            if pos >= n:
                return None
            pos += 1  # LZW minimum code size
            while True:
                if pos >= n:
                    return None
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
                if pos > n:
                    return None
        else:
            return None

    return (max_w, max_h) if frame_count >= 1 else None


def _inspect_image_dimensions(data: bytes, ext: str) -> tuple[int, int] | None:
    """Parse real pixel dimensions for all supported formats (PNG/GIF/BMP/JPEG/WEBP/HEIC/HEIF/AVIF)."""
    try:
        if ext == ".png" and len(data) >= 24 and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return (w, h) if w > 0 and h > 0 else None
        if ext == ".gif":
            return _parse_gif_dimensions(data)
        if ext == ".bmp" and len(data) >= 26:
            dib_size = struct.unpack("<I", data[14:18])[0]
            if dib_size >= 40:
                w, h = struct.unpack("<ii", data[18:26])
                h = abs(h)
                return (w, h) if w > 0 and h > 0 else None
            if dib_size == 12 and len(data) >= 22:
                w, h = struct.unpack("<HH", data[18:22])
                return (w, h) if w > 0 and h > 0 else None
        if ext == ".jpg":
            if len(data) < 4 or data[:2] != b"\xff\xd8":
                return None
            i = 2
            n = len(data)
            while i + 2 <= n:
                if data[i] != 0xFF:
                    break
                while i < n and data[i] == 0xFF:
                    i += 1
                if i >= n:
                    break
                marker = data[i]
                i += 1
                if marker in (0x01, 0xD8) or (0xD0 <= marker <= 0xD7):
                    continue
                if marker in (0xD9, 0xDA):  # EOI or SOS: stop immediately!
                    break
                if i + 2 > n:
                    break
                seg_len = struct.unpack(">H", data[i : i + 2])[0]
                if seg_len < 2 or i + seg_len > n:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if seg_len >= 7 and i + 7 <= n:
                        h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                        return (w, h) if w > 0 and h > 0 else None
                i += seg_len
        if ext == ".webp" and len(data) >= 30:
            chunk = data[12:16]
            if chunk == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return (w, h) if w > 0 and h > 0 else None
            if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
                w_raw, h_raw = struct.unpack("<HH", data[26:30])
                w, h = w_raw & 0x3FFF, h_raw & 0x3FFF
                return (w, h) if w > 0 and h > 0 else None
            if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = struct.unpack("<I", data[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return (w, h) if w > 0 and h > 0 else None
        if ext in (".heic", ".heif", ".avif"):
            return _parse_heif_dimensions(data)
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
            # HARD EXCLUDE body-scale screenshots and any non-allowlisted kind at filename filter stage
            if kind not in ALLOWED_PHOTO_KINDS:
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
    """Download a single Drive file via bare `gdrive readonly download` (resolved PATH shim) with Job Object tree cleanup."""
    gdrive_bin = shutil.which(GDRIVE_BIN)
    if not gdrive_bin:
        raise ArchiveError("CLI_NOT_FOUND", "未找到 gdrive CLI")
    _ensure_outside_repo(dest_path)

    attempts = 2
    last_err: ArchiveError | None = None
    for attempt in range(attempts):
        if deadline is not None:
            remaining_for_call = deadline - time.monotonic() - CLEANUP_RESERVE_SEC
            if remaining_for_call <= 0.1:
                raise ArchiveError("BUDGET_EXCEEDED", "参考图下载已接近总时间预算上限，已停止下载以预留回收时间")
            call_timeout = min(timeout, remaining_for_call)
        else:
            call_timeout = timeout
        _safe_unlink(dest_path)
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        win_job = _Win32JobObject() if os.name == "nt" else None
        try:
            try:
                proc = subprocess.Popen(
                    [gdrive_bin, "readonly", "download", file_id, "--out", str(dest_path)],
                    **popen_kwargs,
                )
            except OSError:
                raise ArchiveError("CLI_EXEC_ERROR", "无法启动 gdrive CLI") from None
            if win_job is not None:
                win_job.assign(proc)

            def _terminate_within_budget() -> bool:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.05:
                        if os.name == "nt" and win_job is not None and win_job.handle and win_job.assigned:
                            t_ok, _ = win_job.terminate(124)
                            return t_ok
                        if os.name != "nt":
                            t_ok, _ = _terminate_tree(proc, None, timeout=0.05)
                            return t_ok
                        return False
                    t_ok, _ = _terminate_tree(proc, win_job, timeout=min(1.0, rem))
                    rem2 = deadline - time.monotonic()
                    if rem2 > 0.05:
                        try:
                            proc.communicate(timeout=min(0.5, rem2))
                        except Exception:
                            pass
                    return t_ok
                t_ok, _ = _terminate_tree(proc, win_job, timeout=5.0)
                try:
                    proc.communicate(timeout=2.0)
                except Exception:
                    pass
                return t_ok

            # Recompute communicate() timeout AFTER Popen + Job assignment so spawn latency cannot breach deadline!
            if deadline is not None:
                rem_after_spawn = deadline - time.monotonic() - CLEANUP_RESERVE_SEC
                if rem_after_spawn <= 0.05:
                    term_ok = _terminate_within_budget()
                    _safe_unlink(dest_path)
                    raise ArchiveError(
                        "BUDGET_EXCEEDED",
                        "下载进程启动耗时已触发总时间预算上限（进程回收已确认）"
                        if term_ok
                        else "下载进程启动耗时已触发总时间预算上限且子进程回收未确认",
                    )
                comm_timeout = min(timeout, rem_after_spawn)
            else:
                comm_timeout = timeout

            try:
                stdout, stderr = proc.communicate(timeout=comm_timeout)
            except subprocess.TimeoutExpired:
                term_ok = _terminate_within_budget()
                _safe_unlink(dest_path)
                if deadline is not None and (deadline - time.monotonic()) <= 0.05:
                    raise ArchiveError(
                        "BUDGET_EXCEEDED",
                        "参考图下载已达总时间预算上限（进程回收已确认）" if term_ok else "参考图下载已达总时间预算上限且子进程回收未确认",
                    ) from None
                last_err = ArchiveError(
                    "TIMEOUT",
                    "gdrive readonly download 超时" if term_ok else "gdrive readonly download 超时且子进程回收未确认",
                )
                if term_ok and attempt + 1 < attempts and (deadline is None or (deadline - time.monotonic()) > (CLEANUP_RESERVE_SEC + 0.5)):
                    continue
                raise last_err from None
        finally:
            if win_job is not None:
                win_job.close()

        if proc.returncode == 0:
            if deadline is not None and (deadline - time.monotonic()) <= 0.05:
                _safe_unlink(dest_path)
                raise ArchiveError("BUDGET_EXCEEDED", "参考图下载完成时已达总时间预算上限，已丢弃该图并中止查图")
            return

        _safe_unlink(dest_path)
        raw_err = f"{stderr or ''}\n{stdout or ''}".lower()
        if "ratelimitexceeded" in raw_err or "rate_limit_exceeded" in raw_err or "quota exceeded" in raw_err:
            raise ArchiveError("RATE_LIMITED", "Google Drive API 触发限流")
        if any(tok in raw_err for tok in ("needs authentication", "no credentials", "unauthenticated", "unauthorized", "getting a token", "invalid_grant", "error 401")):
            last_err = ArchiveError("AUTH_FAILED", "Google Drive 未授权或认证令牌暂不可用")
            if attempt + 1 < attempts and any(p in raw_err for p in TRANSIENT_READONLY_PATTERNS) and (deadline is None or (deadline - time.monotonic()) > (CLEANUP_RESERVE_SEC + 0.5)):
                continue
            raise last_err
        if any(tok in raw_err for tok in ("violates the current security policy", "permission denied", "forbidden", "error 403")):
            raise ArchiveError("PERMISSION_DENIED", "Google Drive 权限受限")
        if any(p in raw_err for p in TRANSIENT_READONLY_PATTERNS):
            last_err = ArchiveError("TIMEOUT", "Google Drive 服务暂不可用或超时")
            if attempt + 1 < attempts and (deadline is None or (deadline - time.monotonic()) > (CLEANUP_RESERVE_SEC + 0.5)):
                continue
            raise last_err
        raise ArchiveError("DOWNLOAD_FAILED", f"gdrive 下载失败（退出码 {proc.returncode}）")

    raise last_err or ArchiveError("DOWNLOAD_FAILED", "gdrive 下载失败")


def _allowed_temp_root() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def _ensure_in_temp_root(path: Path) -> None:
    resolved = path.resolve()
    _ensure_outside_repo(resolved)
    temp_root = _allowed_temp_root()
    if resolved == temp_root or not resolved.is_relative_to(temp_root):
        raise AuditError("UNSAFE_TEMP_PATH", "临时参考图目录必须位于系统受控临时根目录内")


def _create_exclusive_temp_dir(
    parent_root: Path | None = None,
    *,
    run_id: str = "",
    snapshot_sha: str = "",
) -> Path:
    """Create a fresh exclusive audit temp subdir inside system temp root with atomic init rollback."""
    if parent_root is not None:
        if parent_root.is_symlink():
            raise AuditError("UNSAFE_TEMP_PATH", "拒绝使用符号链接作为临时父目录")
        base = parent_root.resolve()
        _ensure_outside_repo(base)
        temp_root = _allowed_temp_root()
        if base != temp_root and not base.is_relative_to(temp_root):
            raise AuditError("UNSAFE_TEMP_PATH", "临时父目录必须位于系统受控临时根目录内")
        base.mkdir(parents=True, exist_ok=True)
        target = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX, dir=str(base))).resolve()
    else:
        target = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX)).resolve()
    try:
        _ensure_in_temp_root(target)
        marker = {
            "owner": "diet_food_audit",
            "run_id": run_id or secrets.token_hex(16),
            "snapshot_sha": snapshot_sha,
            "pid": os.getpid(),
            "created_at_bj": now_beijing().isoformat(),
        }
        (target / OWNER_MARKER_FILE).write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
        return target
    except Exception:
        rm_errors: list[dict[str, str]] = []

        def _on_init_rm_err(_func, p, exc_info):
            exc_type = exc_info[0].__name__ if exc_info and exc_info[0] else "OSError"
            rm_errors.append({"file": Path(p).name, "error_code": exc_type})

        shutil.rmtree(target, onerror=_on_init_rm_err)
        if target.exists() or rm_errors:
            raise AuditError(
                "TEMP_DIR_INIT_CLEANUP_FAILED",
                f"初始化专属临时目录失败，且回滚删除存在残留（{len(rm_errors)} 项异常，请手动检查系统临时目录）",
            ) from None
        raise AuditError("TEMP_DIR_INIT_FAILED", "初始化专属临时目录或写入归属标记失败，已确认清理空目录") from None


def cleanup_temp_dir(path: Path, *, expected_run_id: str) -> dict[str, Any]:
    """Delete an audit-owned exclusive temp dir inside system temp root after verifying run_id."""
    if not expected_run_id or not expected_run_id.strip():
        raise AuditError("MISSING_RUN_ID", "清理临时目录必须提供本轮 run_id")
    if path.is_symlink():
        raise AuditError("UNSAFE_CLEANUP_PATH", "拒绝清理符号链接路径")
    resolved = path.resolve()
    _ensure_in_temp_root(resolved)
    if not resolved.name.startswith(TEMP_DIR_PREFIX):
        raise AuditError("UNSAFE_CLEANUP_PATH", f"拒绝清理非本任务专属前缀的目录: {resolved.name}")
    if not resolved.exists():
        return {"ok": True, "removed": False, "remaining_files": [], "errors": []}
    if not resolved.is_dir():
        raise AuditError("UNSAFE_CLEANUP_PATH", "目标清理路径不是目录")

    marker_path = resolved / OWNER_MARKER_FILE
    if not marker_path.is_file() or marker_path.is_symlink():
        raise AuditError("UNSAFE_CLEANUP_PATH", "目标目录缺少本任务归属标记文件，拒绝清理")
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except Exception:
        raise AuditError("UNSAFE_CLEANUP_PATH", "目标目录归属标记无法解析，拒绝清理") from None
    if not isinstance(marker, dict) or marker.get("owner") != "diet_food_audit":
        raise AuditError("UNSAFE_CLEANUP_PATH", "目标目录归属标记不匹配，拒绝清理")
    if marker.get("run_id") != expected_run_id.strip():
        raise AuditError("UNSAFE_CLEANUP_PATH", "目标目录 run_id 与本轮不匹配，拒绝清理")

    errors: list[dict[str, str]] = []

    def _onerror(_func, p, exc_info):
        exc_type = exc_info[0].__name__ if exc_info and exc_info[0] else "OSError"
        errors.append({"file": Path(p).name, "error_code": exc_type})

    shutil.rmtree(resolved, onerror=_onerror)
    remaining = [p.name for p in resolved.rglob("*")] if resolved.exists() else []
    return {
        "ok": not resolved.exists() and not errors,
        "removed": not resolved.exists(),
        "remaining_files": remaining,
        "errors": errors,
    }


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
            "manifest_path": None,
            "photos": [],
            "food_photo_status": {},
        }

    eligible = [p for p in pending if p.get("source") in ("label_photo", "personal", "web_official")]
    if not eligible:
        return {
            "ok": True,
            "drive_status": "skipped_no_visual_sources",
            "temp_dir": None,
            "manifest_path": None,
            "photos": [],
            "food_photo_status": {p["name"]: {"status": "skipped_source", "image_ids": []} for p in pending},
        }

    deadline = time.monotonic() + budget
    snapshot_sha = str(snapshot.get("snapshot_sha") or "")
    repo_slug = str(snapshot.get("repo") or DEFAULT_GITHUB_REPO)
    target_names = {p["name"].lower() for p in eligible}

    timestamps = _find_substantive_timestamps_local(snapshot_sha, target_names, deadline=deadline)
    if not timestamps and snapshot_sha and (deadline - time.monotonic()) > 1.0:
        timestamps = _find_substantive_timestamps_github(repo_slug, snapshot_sha, target_names, deadline=deadline)

    if deadline - time.monotonic() <= 0.05:
        return {
            "ok": False,
            "drive_status": "budget_exceeded",
            "error_code": "BUDGET_EXCEEDED",
            "error": "参考图查验已达时间预算上限，已中止本轮查图",
            "temp_dir": None,
            "manifest_path": None,
            "photos": [],
            "food_photo_status": {
                item["name"]: (
                    {"status": "drive_unavailable", "error_code": "BUDGET_EXCEEDED", "image_ids": []}
                    if item.get("source") in ("label_photo", "personal", "web_official")
                    else {"status": "skipped_source", "image_ids": []}
                )
                for item in pending
            },
        }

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
            "manifest_path": None,
            "photos": [],
            "food_photo_status": food_status,
        }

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
            "manifest_path": None,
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
            "manifest_path": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    items_to_search.sort(key=lambda pair: (0 if pair[0].get("source") == "label_photo" else 1, pair[0]["row_number"]))

    month_cache: dict[str, tuple[str | None, str]] = {}
    files_cache: dict[str, list[dict[str, Any]]] = {}
    selected_candidates: dict[str, dict[str, Any]] = {}
    abort_err: ArchiveError | None = None

    for item, item_dt in items_to_search:
        name = item["name"]
        src = item.get("source")
        if abort_err is not None:
            food_status[name] = {"status": "drive_unavailable", "error_code": abort_err.code, "image_ids": []}
            continue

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
                mid, flist, _mstatus = _list_month_archive_files_readonly(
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
                rank = (0 if fmeta["kind"] == "label" else 1, abs((pdt - item_dt).total_seconds()))
            else:
                delta_sec = abs((pdt - item_dt).total_seconds())
                if delta_sec > 7200:
                    continue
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
            "status": "candidates_found" if picked_ids else ("skipped_photo_cap" if matches else "no_matching_photo"),
            "substantive_time_bj": item_dt.isoformat(),
            "image_ids": [],
        }

    if not selected_candidates:
        return {
            "ok": abort_err is None,
            "drive_status": abort_err.code.lower() if abort_err else "no_candidates",
            **({"error_code": abort_err.code, "error": abort_err.message} if abort_err else {}),
            "temp_dir": None,
            "manifest_path": None,
            "photos": [],
            "food_photo_status": food_status,
        }

    run_id = str(snapshot.get("run_id") or "").strip() or secrets.token_hex(16)
    target_dir = _create_exclusive_temp_dir(out_dir, run_id=run_id, snapshot_sha=snapshot_sha)
    downloaded_photos: list[dict[str, Any]] = []
    skipped_candidates: list[dict[str, Any]] = []
    img_counter = 0

    try:
        for fid, cand in selected_candidates.items():
            if abort_err is not None:
                skipped_candidates.append(
                    {"drive_path": f"{root_name}/{cand['ym']}/{cand['name']}", "error_code": abort_err.code, "error": abort_err.message}
                )
                continue
            local_file: Path | None = None
            try:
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
                    _safe_unlink(local_file)
                    raise ArchiveError("EMPTY_FILE", "下载的图片文件为空")
                if size > max_bytes:
                    _safe_unlink(local_file)
                    raise ArchiveError("FILE_TOO_LARGE", f"图片体积超出上限（>{max_bytes} bytes），已跳过")

                data = local_file.read_bytes()
                detected_ext, detected_mime = detect_image_format(data)
                sha256_hex = hashlib.sha256(data).hexdigest()
                if not sha256_hex.startswith(cand["hash_prefix"]):
                    _safe_unlink(local_file)
                    raise ArchiveError("HASH_MISMATCH", "下载图片内容哈希与归档文件名哈希前缀不一致，已丢弃")

                dims = _inspect_image_dimensions(data, detected_ext)
                if dims is None or dims[0] <= 0 or dims[1] <= 0:
                    _safe_unlink(local_file)
                    raise ArchiveError("INVALID_DIMENSIONS", "无法解析图片有效像素尺寸，已拒绝传图")
                if (dims[0] * dims[1]) > DEFAULT_MAX_PHOTO_PIXELS:
                    _safe_unlink(local_file)
                    raise ArchiveError("PIXEL_LIMIT_EXCEEDED", "图片像素尺寸超出安全上限，已跳过")
                if (deadline - time.monotonic()) <= 0.05:
                    _safe_unlink(local_file)
                    raise ArchiveError("BUDGET_EXCEEDED", "参考图校验完成时已达总时间预算上限，已丢弃该图并中止查图")

                photo_entry = {
                    "image_id": image_id,
                    "drive_path": f"{root_name}/{cand['ym']}/{cand['name']}",
                    "local_path": str(local_file),
                    "kind": cand["kind"],
                    "timestamp_bj": cand["dt_bj"].isoformat(),
                    "detected_mime": detected_mime,
                    "bytes": size,
                    "sha256": sha256_hex,
                    "dimensions": [dims[0], dims[1]],
                    "candidate_for_foods": list(cand["foods"]),
                }
                downloaded_photos.append(photo_entry)
                for fname in cand["foods"]:
                    if fname in food_status:
                        food_status[fname]["status"] = "downloaded"
                        food_status[fname]["image_ids"].append(image_id)
            except ArchiveError as exc:
                _safe_unlink(local_file)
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
            except OSError:
                _safe_unlink(local_file)
                skipped_candidates.append(
                    {
                        "drive_path": f"{root_name}/{cand['ym']}/{cand['name']}",
                        "candidate_for_foods": list(cand["foods"]),
                        "error_code": "LOCAL_IO_ERROR",
                        "error": "本地临时图片读写失败，已跳过该候选图",
                    }
                )
                for fname in cand["foods"]:
                    if fname in food_status and not food_status[fname]["image_ids"]:
                        food_status[fname]["status"] = "photo_skipped"
                        food_status[fname]["error_code"] = "LOCAL_IO_ERROR"

        manifest_path: Path | None = None
        if downloaded_photos:
            manifest_path = target_dir / MANIFEST_FILE
            manifest_data = {
                "owner": "diet_food_audit",
                "run_id": run_id,
                "snapshot_sha": snapshot_sha,
                "temp_dir": str(target_dir),
                "photos": downloaded_photos,
            }
            manifest_path.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8")
        if abort_err is None and (deadline - time.monotonic()) <= 0.05:
            abort_err = ArchiveError("BUDGET_EXCEEDED", "参考图查验收尾时已达总时间预算上限")
    except Exception:
        # Fatal unexpected error: actively clean up exclusive temp dir and report sanitized failure
        clean_note = ""
        try:
            cres = cleanup_temp_dir(target_dir, expected_run_id=run_id)
            if not cres["ok"]:
                clean_note = f"（临时目录清理存在 {len(cres.get('errors') or [])} 项残留）"
        except Exception:
            clean_note = "（临时目录清理失败，请手动检查系统临时目录）"
        raise AuditError("FETCH_PHOTOS_ABORTED", f"参考图拉取过程发生异常并已中止{clean_note}") from None

    # If nothing succeeded and no photos exist, clean up the empty temp dir immediately
    if not downloaded_photos:
        clean_res = cleanup_temp_dir(target_dir, expected_run_id=run_id)
        return {
            "ok": abort_err is None and clean_res["ok"],
            "run_id": run_id,
            "snapshot_sha": snapshot_sha,
            "drive_status": abort_err.code.lower() if abort_err else "privacy_or_validation_skipped",
            **({"error_code": abort_err.code, "error": abort_err.message} if abort_err else {}),
            "temp_dir": None if clean_res["ok"] else str(target_dir),
            "manifest_path": None,
            "cleanup_warning": clean_res["errors"] if not clean_res["ok"] else [],
            "downloaded_count": 0,
            "max_photos_cap": max_photos,
            "photos": [],
            "skipped_candidates": skipped_candidates,
            "food_photo_status": food_status,
        }

    return {
        "ok": abort_err is None,
        "run_id": run_id,
        "snapshot_sha": snapshot_sha,
        "drive_status": "ok" if abort_err is None else abort_err.code.lower(),
        **({"error_code": abort_err.code, "error": abort_err.message} if abort_err else {}),
        "temp_dir": str(target_dir),
        "manifest_path": str(manifest_path),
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


def _load_authoritative_snapshot_identity(snapshot_json_str: str) -> tuple[str, str]:
    """Read authoritative `(run_id, snapshot_sha)` from this run's `snapshot.json` (B2 independent anchor)."""
    if not snapshot_json_str or not snapshot_json_str.strip():
        raise AuditError("MISSING_SNAPSHOT_JSON", "向 Codex 传图时必须提供本轮 snapshot 生成的 --snapshot-json 以绑定独立运行身份")
    sp = Path(snapshot_json_str)
    if sp.is_symlink():
        raise AuditError("INVALID_SNAPSHOT_JSON", "拒绝使用符号链接作为 snapshot.json")
    resolved = sp.resolve()
    _ensure_outside_repo(resolved)
    if not resolved.is_file():
        raise AuditError("INVALID_SNAPSHOT_JSON", "指定的 snapshot.json 不存在")
    try:
        snap = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise AuditError("INVALID_SNAPSHOT_JSON", "snapshot.json 损坏或无法解析") from None
    if not isinstance(snap, dict) or snap.get("ok") is not True or snap.get("short_circuit") is True:
        raise AuditError("INVALID_SNAPSHOT_JSON", "snapshot.json 不是有效的非短路待审快照")
    run_id = str(snap.get("run_id") or "").strip()
    snapshot_sha = str(snap.get("snapshot_sha") or "").strip()
    if not run_id:
        raise AuditError("INVALID_SNAPSHOT_JSON", "snapshot.json 缺少本轮签发的 run_id")
    if not re.fullmatch(r"[0-9a-f]{40}", snapshot_sha):
        raise AuditError("INVALID_SNAPSHOT_JSON", "snapshot.json 缺少有效的 40 位 snapshot_sha")
    return run_id, snapshot_sha


def _validate_images_against_manifest(
    images: list[str],
    manifest_path_str: str,
    *,
    snapshot_json_path: str = "",
    expected_run_id: str = "",
    expected_snapshot_sha: str = "",
) -> list[Path]:
    """Strictly restrict Codex image inputs to same-run verified allowlisted files anchored to snapshot.json."""
    if not images:
        return []
    if not manifest_path_str:
        raise AuditError("MISSING_PHOTO_MANIFEST", "向 Codex 传图时必须提供本轮 fetch-photos 生成的 --photo-manifest")
    if snapshot_json_path:
        auth_run_id, auth_sha = _load_authoritative_snapshot_identity(snapshot_json_path)
        if expected_run_id.strip() and expected_run_id.strip() != auth_run_id:
            raise AuditError("RUN_ID_MISMATCH", "传入的 --run-id 与本轮 snapshot.json 不一致")
        if expected_snapshot_sha.strip() and expected_snapshot_sha.strip() != auth_sha:
            raise AuditError("SNAPSHOT_SHA_MISMATCH", "传入的 --snapshot-sha 与本轮 snapshot.json 不一致")
        expected_run_id = auth_run_id
        expected_snapshot_sha = auth_sha
    if not expected_run_id.strip():
        raise AuditError("MISSING_RUN_ID", "向 Codex 传图时必须提供本轮 snapshot 签发的 run_id")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_snapshot_sha.strip()):
        raise AuditError("MISSING_SNAPSHOT_SHA", "向 Codex 传图时必须提供有效的 40 位 snapshot_sha")

    manifest_path = Path(manifest_path_str)
    if manifest_path.is_symlink():
        raise AuditError("INVALID_PHOTO_MANIFEST", "拒绝使用符号链接作为 photo manifest")
    manifest_resolved = manifest_path.resolve()
    _ensure_in_temp_root(manifest_resolved)
    if manifest_resolved.name != MANIFEST_FILE or not manifest_resolved.is_file():
        raise AuditError("INVALID_PHOTO_MANIFEST", "指定的 photo manifest 不存在或文件名不合法")
    try:
        manifest = json.loads(manifest_resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 文件损坏或无法解析") from None
    if not isinstance(manifest, dict) or manifest.get("owner") != "diet_food_audit":
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 归属标识无效")
    if manifest.get("run_id") != expected_run_id.strip():
        raise AuditError("RUN_ID_MISMATCH", "photo manifest 的 run_id 与本轮不匹配，拒绝跨轮复用旧参考图")
    if manifest.get("snapshot_sha") != expected_snapshot_sha.strip():
        raise AuditError("SNAPSHOT_SHA_MISMATCH", "photo manifest 的 snapshot_sha 与本轮快照不匹配，拒绝传图")

    raw_temp_dir = Path(str(manifest.get("temp_dir") or ""))
    if raw_temp_dir.is_symlink():
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 临时目录不能是符号链接")
    temp_dir = raw_temp_dir.resolve()
    _ensure_in_temp_root(temp_dir)
    if manifest_resolved.parent != temp_dir or not temp_dir.name.startswith(TEMP_DIR_PREFIX):
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 必须位于本轮专属临时目录内")
    marker_path = temp_dir / OWNER_MARKER_FILE
    if not marker_path.is_file() or marker_path.is_symlink():
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 对应临时目录缺少归属标记")
    try:
        marker_obj = json.loads(marker_path.read_text(encoding="utf-8"))
    except Exception:
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 对应临时目录归属标记损坏") from None
    if (
        not isinstance(marker_obj, dict)
        or marker_obj.get("owner") != "diet_food_audit"
        or marker_obj.get("run_id") != expected_run_id.strip()
        or marker_obj.get("snapshot_sha") != expected_snapshot_sha.strip()
    ):
        raise AuditError("INVALID_PHOTO_MANIFEST", "photo manifest 对应临时目录归属或本轮身份不匹配")

    allowed_by_path: dict[Path, dict[str, Any]] = {}
    for entry in manifest.get("photos") or []:
        if not isinstance(entry, dict):
            continue
        lp = Path(str(entry.get("local_path") or "")).resolve()
        allowed_by_path[lp] = entry

    validated: list[Path] = []
    for raw_img in images:
        p = Path(raw_img)
        if p.is_symlink():
            raise AuditError("UNVERIFIED_IMAGE", "拒绝传入符号链接图片")
        resolved = p.resolve()
        _ensure_in_temp_root(resolved)
        if not resolved.is_relative_to(temp_dir):
            raise AuditError("UNVERIFIED_IMAGE", "图片不在本轮受控临时目录内，已拒绝传给 Codex")
        entry = allowed_by_path.get(resolved)
        if entry is None:
            raise AuditError("UNVERIFIED_IMAGE", "图片未在本轮已校验 photo manifest 中登记，已拒绝传给 Codex")
        kind = entry.get("kind")
        if kind == "body":
            raise AuditError("BODY_IMAGE_FORBIDDEN", "体脂截图禁止传给 Codex")
        if not isinstance(kind, str) or kind not in ALLOWED_PHOTO_KINDS:
            raise AuditError("INVALID_IMAGE_KIND", f"图片类别缺失或不在允许列表内: {kind!r}")
        if not resolved.is_file():
            raise AuditError("UNVERIFIED_IMAGE", "登记的临时图片不存在")
        expected_sha = entry.get("sha256")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise AuditError("INVALID_PHOTO_MANIFEST", "manifest 中图片哈希字段非法")
        actual_sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise AuditError("IMAGE_TAMPERED", "临时图片内容校验与 manifest 哈希不一致，已拒绝传给 Codex")
        validated.append(resolved)
    return validated


def _classify_codex_failure(
    proc_returncode: int,
    result: dict[str, Any],
    final_text: str,
    expected_foods: list[str],
) -> tuple[bool, str, list[str]]:
    if result.get("timed_out"):
        return False, "timeout", []
    errors = result.get("errors") or []
    err_blob = " ".join(str(e.get("message", "")) for e in errors).lower()
    if any(e.get("type") == "turn.failed" for e in errors):
        if any(k in err_blob for k in ("401", "unauthorized", "invalid_api_key", "auth")):
            return False, "auth_failed", []
        return False, "turn_failed", []
    if proc_returncode != 0 or not result.get("ok") or result.get("exit_code") != 0:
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
    bridge = DEFAULT_BRIDGE_PATH.resolve()
    if not bridge.is_file():
        raise AuditError("BRIDGE_NOT_FOUND", f"未找到受信任的共享 codex_bridge.py: {bridge}")
    out_parent = Path(args.output_dir).resolve()
    _ensure_outside_repo(out_parent)
    out_parent.mkdir(parents=True, exist_ok=True)
    prompt_file = Path(args.prompt_file).resolve()
    _ensure_outside_repo(prompt_file)
    if not prompt_file.is_file():
        raise AuditError("PROMPT_NOT_FOUND", f"未找到 prompt 文件: {prompt_file}")

    images_arg = list(args.image or [])
    snapshot_json_arg = getattr(args, "snapshot_json", "") or ""
    if images_arg and not snapshot_json_arg:
        raise AuditError("MISSING_SNAPSHOT_JSON", "run-codex 传图时必须提供本轮 --snapshot-json 以交叉核验独立运行身份")
    validated_images = _validate_images_against_manifest(
        images_arg,
        getattr(args, "photo_manifest", "") or "",
        snapshot_json_path=snapshot_json_arg,
        expected_run_id=getattr(args, "run_id", "") or "",
        expected_snapshot_sha=getattr(args, "snapshot_sha", "") or "",
    )

    # Normalize prompt to UTF-8 without BOM and unconditionally enforce exact full read-only/blind guard
    prompt_text = prompt_file.read_text(encoding="utf-8-sig")
    if not args.session_id and ANY_AUDIT_TOKEN_RE.search(prompt_text):
        raise AuditError("BLIND_PROMPT_LEAK", "首轮盲审提示词中检测到审核状态关键字，已阻断防锚定泄露")
    if MANDATORY_CODEX_GUARD not in prompt_text:
        lines = prompt_text.splitlines()
        if lines and lines[0].startswith("【工作区】"):
            prompt_text = "\n".join([lines[0], "", MANDATORY_CODEX_GUARD, *lines[1:]])
        else:
            prompt_text = f"{MANDATORY_CODEX_GUARD}\n\n{prompt_text}"

    # Create a brand-new exclusive per-invocation subdir so pre-existing files in --output-dir are NEVER deleted
    call_run_id = secrets.token_hex(12)
    run_out_dir = Path(tempfile.mkdtemp(prefix=CODEX_RUN_DIR_PREFIX, dir=str(out_parent))).resolve()
    run_prompt_file = run_out_dir / "prompt.md"
    run_prompt_file.write_text(prompt_text, encoding="utf-8")
    result_path = run_out_dir / "result.json"
    final_path = run_out_dir / "final.md"

    cmd = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(bridge),
        "--workspace",
        str(REPO_ROOT.resolve()),
        "--prompt-file",
        str(run_prompt_file),
        "--output-dir",
        str(run_out_dir),
        "--run-id",
        call_run_id,
        "--sandbox",
        "read-only",
        "--timeout",
        str(args.timeout),
        "--skip-git-repo-check",
    ]
    if args.session_id:
        cmd.extend(["--session-id", args.session_id])
    for img_path in validated_images:
        cmd.extend(["--image", str(img_path)])

    # Outer bounded wall-clock guard (bridge timeout + 30s grace) with Win32 Job Object tree kill
    outer_timeout = float(args.timeout) + 30.0
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    win_job = _Win32JobObject() if os.name == "nt" else None
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
        if win_job is not None:
            win_job.assign(proc)
        try:
            _, stderr = proc.communicate(timeout=outer_timeout)
            rc = int(proc.returncode if proc.returncode is not None else 1)
        except subprocess.TimeoutExpired:
            term_ok, detail = _terminate_tree(proc, win_job, timeout=5.0)
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            _safe_unlink(final_path)
            return {
                "ok": False,
                "status": "timeout",
                "call_run_id": call_run_id,
                "run_output_dir": str(run_out_dir),
                "session_id": args.session_id or "",
                "timed_out": True,
                "cleanup_ok": term_ok,
                "error_summary": [f"外层 Bridge 超时（>{outer_timeout:g}s），进程树回收: {detail}"],
            }
    finally:
        if win_job is not None:
            win_job.close()

    if not result_path.is_file():
        return {
            "ok": False,
            "status": "bridge_no_result",
            "call_run_id": call_run_id,
            "run_output_dir": str(run_out_dir),
            "exit_code": rc,
            "stderr": (stderr or "").strip()[:500],
        }
    try:
        bridge_res = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "ok": False,
            "status": "bridge_invalid_result",
            "call_run_id": call_run_id,
            "run_output_dir": str(run_out_dir),
            "exit_code": rc,
            "error_summary": ["Bridge result.json 无法解析"],
        }
    if bridge_res.get("run_id") != call_run_id or Path(str(bridge_res.get("output_dir") or "")).resolve() != run_out_dir:
        return {
            "ok": False,
            "status": "bridge_identity_mismatch",
            "call_run_id": call_run_id,
            "run_output_dir": str(run_out_dir),
            "exit_code": rc,
            "error_summary": ["Bridge 返回结果的 run_id 或 output_dir 与本次独占调用不匹配"],
        }
    final_text = final_path.read_text(encoding="utf-8", errors="replace") if final_path.is_file() else ""
    expected_foods = list(args.expect_food or [])
    valid, status, missing = _classify_codex_failure(rc, bridge_res, final_text, expected_foods)
    return {
        "ok": valid,
        "status": status,
        "call_run_id": call_run_id,
        "run_output_dir": str(run_out_dir),
        "session_id": bridge_res.get("session_id", ""),
        "timed_out": bool(bridge_res.get("timed_out")),
        "duration_ms": bridge_res.get("duration_ms"),
        "final_path": str(final_path),
        "missing_foods": missing,
        "final_markdown": final_text if valid else "",
        "error_summary": [e.get("message", "") for e in (bridge_res.get("errors") or [])[:5]],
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
        action = str(dec.get("action") or "update").strip().lower()
        if action not in ("update", "mark_only", "clear_audit_tag"):
            outcomes.append({"name": name, "status": "invalid_decision", "reason": f"不支持的 action: {action!r}"})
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

        # Build target strictly from expected_original so concurrent edits to untouched columns can't trigger false idempotency!
        target = {col: str(expected_orig.get(col, "")) for col in MY_FOODS_HEADERS}
        raw_updates = dec.get("updates")
        updates = {} if raw_updates is None else raw_updates
        if not isinstance(updates, dict):
            outcomes.append({"name": name, "status": "invalid_decision", "reason": "updates 必须是对象"})
            continue

        # B9: Strictly restrict business-field mutations to action == "update" ONLY
        if action in ("mark_only", "clear_audit_tag") and updates:
            outcomes.append(
                {
                    "name": name,
                    "status": "invalid_decision",
                    "reason": f"action={action!r} 禁止携带 updates 业务字段修改，请使用 action='update'",
                }
            )
            continue

        if action == "update":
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

        orig_parsed = parse_audit_tag(target.get("notes", ""), today=ref_today)
        base_business = (
            strip_audit_tags(updates["business_notes"])
            if (action == "update" and "business_notes" in updates and updates["business_notes"] is not None)
            else orig_parsed["business_notes"]
        )

        if action == "clear_audit_tag":
            target["notes"] = strip_audit_tags(base_business)
        else:
            agy_date = dec.get("agy_date")
            codex_date = dec.get("codex_date")
            if not agy_date:
                outcomes.append({"name": name, "status": "invalid_decision", "reason": "缺少 agy_date"})
                continue
            target["notes"] = format_notes_with_audit_tag(
                base_business, str(agy_date), str(codex_date) if codex_date else None, today=ref_today
            )

        # True idempotency: current row matches the full expected target row across ALL 10 columns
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
        outcomes.append({"name": name, "status": "applied", "action": action, "updated_row": target})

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

    # Pin the exact origin/main SHA obtained from this fetch — NEVER trust a moving local HEAD!
    remote_proc = _run_git_readonly(["rev-parse", "origin/main"], timeout=5.0, cwd=cwd)
    remote_sha = (remote_proc.stdout or "").strip() if remote_proc.returncode == 0 else ""
    if not re.fullmatch(r"[0-9a-f]{40}", remote_sha):
        raise AuditError("GIT_REMOTE_INVALID", "无法解析 fetch 后的 origin/main 提交 SHA")

    lr_proc = _run_git_readonly(["rev-list", "--left-right", "--count", f"HEAD...{remote_sha}"], timeout=5.0, cwd=cwd)
    if lr_proc.returncode != 0:
        raise AuditError("GIT_RELATION_FAILED", "无法判定本地与 origin/main 的提交关系")
    ahead, behind = (int(x) for x in lr_proc.stdout.strip().split())
    if ahead > 0:
        raise AuditError(
            "LOCAL_AHEAD_COMMITS",
            f"检测到本地 main 领先 origin/main 共 {ahead} 个未推送提交，已中止落库以防连带推送无关提交",
        )
    if behind > 0:
        ff_proc = subprocess.run(
            ["git", "merge", "--ff-only", remote_sha],
            cwd=str(cwd or REPO_ROOT),
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
        if ff_proc.returncode != 0:
            raise AuditError("GIT_PULL_FAILED", "快进同步 origin/main 失败，请手动检查仓库状态")

    # Re-verify branch, clean worktree, AND exact HEAD == pinned remote_sha (blocks concurrent local commits!)
    branch_after = _run_git_readonly(["symbolic-ref", "--short", "HEAD"], timeout=5.0, cwd=cwd)
    if branch_after.returncode != 0 or (branch_after.stdout or "").strip() != "main":
        raise AuditError("CONCURRENT_WORKTREE_MODIFIED", "同步期间检测到分支变更，已中止落库")
    status_after = _run_git_readonly(["status", "--porcelain"], timeout=5.0, cwd=cwd)
    if status_after.returncode != 0 or (status_after.stdout or "").strip():
        raise AuditError("CONCURRENT_WORKTREE_MODIFIED", "同步远端期间检测到工作区并发改动，已中止落库以防覆盖")
    head_proc = _run_git_readonly(["rev-parse", "HEAD"], timeout=5.0, cwd=cwd)
    head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""
    if head_proc.returncode != 0 or head_sha != remote_sha:
        raise AuditError(
            "CONCURRENT_WORKTREE_MODIFIED",
            "同步后检测到本地 HEAD 已偏离远端基准 origin/main（可能有并发本地提交），已中止落库以防连带推送",
        )
    return remote_sha


def _run_git_plumbing(
    args: list[str],
    *,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout: float = 15.0,
) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env_extra or {})}
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or REPO_ROOT),
            env=env,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AuditError("GIT_TIMEOUT", f"git 操作超时: {' '.join(args[:2])}") from None
    except OSError as exc:
        raise AuditError("GIT_EXEC_ERROR", f"无法执行 git: {exc}") from None
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()[:240]
        raise AuditError("GIT_COMMIT_FAILED", f"git {' '.join(args[:2])} 失败: {err}")
    return proc.stdout


def _build_isolated_csv_commit(
    base_sha: str,
    expected_norm: str,
    commit_msg: str,
    *,
    cwd: Path | None = None,
) -> str:
    """Create a commit modifying ONLY `data/my_foods.csv` using an isolated temp Git index (zero worktree mutation)."""
    new_blob = _run_git_plumbing(
        ["hash-object", "-w", "--stdin"],
        cwd=cwd,
        input_bytes=expected_norm.encode("utf-8"),
    ).decode("utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", new_blob):
        raise AuditError("GIT_COMMIT_FAILED", "生成的 blob SHA 格式异常")

    with tempfile.TemporaryDirectory(prefix="diet_git_idx_") as idx_dir:
        temp_index = str(Path(idx_dir) / "index")
        iso_env = {"GIT_INDEX_FILE": temp_index}
        _run_git_plumbing(["read-tree", base_sha], cwd=cwd, env_extra=iso_env)
        _run_git_plumbing(
            ["update-index", "--add", "--cacheinfo", f"100644,{new_blob},data/my_foods.csv"],
            cwd=cwd,
            env_extra=iso_env,
        )
        new_tree = _run_git_plumbing(["write-tree"], cwd=cwd, env_extra=iso_env).decode("utf-8").strip()

    if not re.fullmatch(r"[0-9a-f]{40}", new_tree):
        raise AuditError("GIT_COMMIT_FAILED", "生成的 tree SHA 格式异常")

    diff_proc = _run_git_readonly(["diff-tree", "--no-commit-id", "--name-only", "-r", base_sha, new_tree], timeout=5.0, cwd=cwd)
    if diff_proc.returncode != 0:
        raise AuditError("GIT_COMMIT_FAILED", "无法核验孤立提交树变更范围")
    changed_files = [f.strip().replace("\\", "/") for f in diff_proc.stdout.splitlines() if f.strip()]
    blob_proc = _run_git_readonly(["show", f"{new_tree}:data/my_foods.csv"], timeout=5.0, cwd=cwd)
    if blob_proc.returncode != 0:
        raise AuditError("GIT_COMMIT_FAILED", "无法回读孤立提交树中的 data/my_foods.csv")
    committed_blob = blob_proc.stdout.replace("\r\n", "\n")
    if changed_files != ["data/my_foods.csv"] or committed_blob != expected_norm:
        raise AuditError("UNEXPECTED_COMMIT_SCOPE", f"孤立提交内容核验未通过（files={changed_files}），已中止推送")

    commit_sha = _run_git_plumbing(
        ["commit-tree", new_tree, "-p", base_sha, "-m", commit_msg],
        cwd=cwd,
    ).decode("utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise AuditError("GIT_COMMIT_FAILED", "生成的 commit SHA 格式异常")
    parent_proc = _run_git_readonly(["rev-parse", f"{commit_sha}^"], timeout=5.0, cwd=cwd)
    if parent_proc.returncode != 0 or parent_proc.stdout.strip() != base_sha:
        raise AuditError("UNEXPECTED_COMMIT_SCOPE", "孤立提交父节点校验未通过，已中止推送")
    return commit_sha


def _sync_local_main_ff_if_clean(base_sha: str, commit_sha: str, *, cwd: Path | None = None) -> bool:
    """Safely fast-forward local main after remote push succeeds; fetches first, re-checks state, never raises."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    repo_dir = str(cwd or REPO_ROOT)
    try:
        fetch_proc = subprocess.run(
            ["git", "fetch", "origin", "main"],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            timeout=20.0,
            check=False,
        )
        if fetch_proc.returncode != 0:
            return False
        branch_proc = _run_git_readonly(["symbolic-ref", "--short", "HEAD"], timeout=5.0, cwd=cwd)
        status_proc = _run_git_readonly(["status", "--porcelain"], timeout=5.0, cwd=cwd)
        head_proc = _run_git_readonly(["rev-parse", "HEAD"], timeout=5.0, cwd=cwd)
        if (
            branch_proc.returncode != 0
            or (branch_proc.stdout or "").strip() != "main"
            or status_proc.returncode != 0
            or (status_proc.stdout or "").strip()
            or head_proc.returncode != 0
            or (head_proc.stdout or "").strip() != base_sha
        ):
            return False
        ff = subprocess.run(
            ["git", "merge", "--ff-only", commit_sha],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            check=False,
        )
        return ff.returncode == 0
    except (AuditError, subprocess.TimeoutExpired, OSError):
        return False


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
    use_isolated_push = bool(push and not skip_git_checks)
    max_attempts = 2 if use_isolated_push else 1
    last_push_err = ""

    for attempt in range(max_attempts):
        base_sha = ""
        if not skip_git_checks:
            base_sha = _verify_clean_synced_main_for_apply(cwd=cwd)

        if use_isolated_push:
            # B1: Read strictly from immutable pinned `base_sha` commit blob, never from mutable shared disk!
            show_proc = _run_git_readonly(["show", f"{base_sha}:data/my_foods.csv"], timeout=10.0, cwd=cwd)
            if show_proc.returncode != 0:
                raise AuditError("GIT_BASE_CSV_FAILED", f"无法从基准提交 {base_sha[:7]} 读取 data/my_foods.csv")
            csv_text = show_proc.stdout
            # Guard against concurrent disk edit to data/my_foods.csv during fetch
            if target_csv.exists():
                disk_norm = target_csv.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
                if disk_norm != csv_text.replace("\r\n", "\n"):
                    raise AuditError(
                        "CONCURRENT_WORKTREE_MODIFIED",
                        "检测到本地 data/my_foods.csv 与基准提交不一致（可能存在并发修改），已中止落库",
                    )
        else:
            initial_bytes = target_csv.read_bytes() if target_csv.exists() else b""
            csv_text = initial_bytes.decode("utf-8-sig") if initial_bytes else ""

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

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=MY_FOODS_HEADERS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for row in new_rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in MY_FOODS_HEADERS})
        expected_norm = buf.getvalue()

        if not use_isolated_push:
            if not skip_git_checks:
                current_bytes_before_write = target_csv.read_bytes() if target_csv.exists() else b""
                if current_bytes_before_write != initial_bytes:
                    raise AuditError(
                        "CONCURRENT_WORKTREE_MODIFIED",
                        "写入前检测到 data/my_foods.csv 已被其他会话并发修改，已中止落库以防覆盖",
                    )
            write_csv_rows(target_csv, MY_FOODS_HEADERS, new_rows)
            return {
                "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                "base_sha": base_sha,
                "written": True,
                "pushed": False,
                "outcomes": outcomes,
            }

        # Isolated Git index + commit-tree: NEVER mutates shared worktree, index, or HEAD before push succeeds!
        applied_names = [o["name"] for o in outcomes if o["status"] == "applied"]
        msg = commit_message.strip() or f"chore(foods): apply confirmed nutrition audit ({len(applied_names)} items)"
        commit_sha = _build_isolated_csv_commit(base_sha, expected_norm, msg, cwd=cwd)

        repo_dir = str(cwd or REPO_ROOT)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            push_proc = subprocess.run(
                ["git", "push", "origin", f"{commit_sha}:refs/heads/main"],
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
                check=False,
            )
        except subprocess.TimeoutExpired:
            try:
                remote_now = resolve_remote_main_sha(timeout=15.0, cwd=cwd)
            except AuditError:
                remote_now = ""
            if remote_now == commit_sha:
                synced_local = _sync_local_main_ff_if_clean(base_sha, commit_sha, cwd=cwd)
                return {
                    "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                    "base_sha": base_sha,
                    "commit_sha": commit_sha,
                    "written": True,
                    "pushed": True,
                    "verified_after_push_timeout": True,
                    "local_sync_deferred": not synced_local,
                    "retried_after_push_conflict": attempt > 0,
                    "outcomes": outcomes,
                }
            timeout_msg = (
                "git push 超时且远端仍为旧提交（本地工作区与 HEAD 未被改动，无残留本地领先提交）"
                if remote_now
                else "git push 超时且远端暂不可达（本地工作区与 HEAD 未被改动；若远端已接收，下次同步会自动快进并幂等跳过）"
            )
            raise AuditError("GIT_PUSH_TIMEOUT", timeout_msg) from None

        if push_proc.returncode == 0:
            synced_local = _sync_local_main_ff_if_clean(base_sha, commit_sha, cwd=cwd)
            return {
                "ok": all(o["status"] in ("applied", "idempotent_skipped") for o in outcomes),
                "base_sha": base_sha,
                "commit_sha": commit_sha,
                "written": True,
                "pushed": True,
                "local_sync_deferred": not synced_local,
                "retried_after_push_conflict": attempt > 0,
                "outcomes": outcomes,
            }

        last_push_err = (push_proc.stderr or push_proc.stdout or "").strip()
        # Local worktree & HEAD were NEVER mutated -> zero reset --hard needed; retry cleanly on next attempt!

    raise AuditError("GIT_PUSH_FAILED", f"推送 origin/main 失败（本地工作区与 HEAD 未被改动）: {last_push_err[:300]}")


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
    p_snap.add_argument("--out", default="", help="仅当待审 > 0 时将快照 JSON 写入仓库外路径")

    p_photo = sub.add_parser("fetch-photos", help="非阻塞只读拉取 Google Drive 私有参考图（严格校验三级私有性）")
    p_photo.add_argument("--snapshot-json", default="", help="snapshot 输出 JSON 路径（省略则读 stdin）")
    p_photo.add_argument("--out-dir", default="", help="仓库外临时父目录（脚本将在其中新建独占子目录）")
    p_photo.add_argument("--root-name", default=DEFAULT_ROOT_NAME)
    p_photo.add_argument("--root-id", default=os.environ.get("DIET_DRIVE_ROOT_ID", ""))
    p_photo.add_argument("--timeout", type=float, default=DEFAULT_CALL_TIMEOUT_SEC)
    p_photo.add_argument("--budget", type=float, default=DEFAULT_PHOTO_BUDGET_SEC)
    p_photo.add_argument("--max-photos", type=int, default=DEFAULT_MAX_PHOTOS_PER_RUN)
    p_photo.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_PHOTO_BYTES)
    p_photo.add_argument("--include-pre-archive", action="store_true")

    p_codex = sub.add_parser("run-codex", help="以强制 read-only 沙箱、受信任 Bridge 与本轮 snapshot/manifest 交叉绑定调用 Codex")
    p_codex.add_argument("--prompt-file", required=True)
    p_codex.add_argument("--output-dir", required=True)
    p_codex.add_argument("--session-id", default="")
    p_codex.add_argument("--snapshot-json", default="", help="本轮 snapshot 生成的 snapshot.json 路径（传图时必填，用于独立运行身份交叉核验）")
    p_codex.add_argument("--photo-manifest", default="", help="fetch-photos 生成的 manifest 路径（传图时必填）")
    p_codex.add_argument("--run-id", default="", help="可选显式本轮 run_id（须与 snapshot.json 一致）")
    p_codex.add_argument("--snapshot-sha", default="", help="可选显式 40 位 snapshot_sha（须与 snapshot.json 一致）")
    p_codex.add_argument("--image", action="append", default=[])
    p_codex.add_argument("--timeout", type=float, default=360.0)
    p_codex.add_argument("--expect-food", action="append", default=[])

    p_clean = sub.add_parser("cleanup", help="校验本轮 run_id 后清理系统临时根目录内的专属目录并脱敏报告残留")
    p_clean.add_argument("--dir", required=True)
    p_clean.add_argument("--run-id", required=True, help="本轮 run_id（必填，严格核验目录归属）")

    p_apply = sub.add_parser("apply", help="仅在用户明确确认后按乐观锁落库（支持 update / mark_only / clear_audit_tag）并可选推送")
    p_apply.add_argument("--confirm-json", required=True, help="确认决议 JSON 字符串或文件路径")
    p_apply.add_argument("--push", action="store_true", help="路径限定提交并推送 data/my_foods.csv 至 origin/main")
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
            out = cleanup_temp_dir(Path(args.dir), expected_run_id=args.run_id)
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
