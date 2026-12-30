"""Archive meal, nutrition-label, and body-metric photos to private Google Drive.

Images are validated strictly by magic bytes (never trusting upload placeholder suffixes),
staged strictly in the system temporary directory (never inside the Git repo), checked
against verified-private monthly folders via full-folder listing, deduplicated by SHA-256,
and uploaded under ``DietAgent/YYYY-MM/YYYY-MM-DD_HHMM_<kind>_<hash16><ext>``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from common import REPO_ROOT, now_beijing, parse_flexible_date, valid_number, validate_time

FOLDER_MIME = "application/vnd.google-apps.folder"
GDRIVE_BIN = "gdrive"
DEFAULT_ROOT_NAME = "DietAgent"
DEFAULT_CALL_TIMEOUT_SEC = 10.0
DEFAULT_BATCH_BUDGET_SEC = 15.0

VALID_KINDS = ("breakfast", "lunch", "dinner", "snack", "label", "body")

ARCHIVE_NAME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}_\d{4}_(?:breakfast|lunch|dinner|snack|label|body)"
    r"_([0-9a-f]{8}|[0-9a-f]{16})\.(?:jpg|png|webp|gif|bmp|heic|heif|avif)$"
)

TRANSIENT_READONLY_PATTERNS = (
    "context deadline exceeded",
    "temporarily unavailable",
)

ABORT_BATCH_CODES = frozenset({"CLI_NOT_FOUND", "AUTH_FAILED", "RATE_LIMITED", "BUDGET_EXCEEDED"})


class ArchiveError(RuntimeError):
    """Sanitized error with a controlled code and safe Chinese summary (no Drive IDs/URLs)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def detect_image_format(data: bytes) -> tuple[str, str]:
    """Detect real image extension and MIME strictly from magic bytes (no suffix fallback)."""
    if not data:
        raise ArchiveError("EMPTY_FILE", "图片文件为空")
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if data.startswith(b"BM"):
        return ".bmp", "image/bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        box_len = int.from_bytes(data[:4], "big")
        end = min(len(data), max(16, box_len), 128)
        brands = {data[8:12]}
        for offset in range(16, end - 3, 4):
            brands.add(data[offset : offset + 4])
        if brands & {b"heic", b"heix", b"hevc", b"hevx"}:
            return ".heic", "image/heic"
        if brands & {b"avif", b"avis"}:
            return ".avif", "image/avif"
        if brands & {b"heif", b"mif1", b"msf1"}:
            return ".heif", "image/heif"
    raise ArchiveError("UNSUPPORTED_FORMAT", "无法按文件头魔数识别为受支持的图片格式")


def _classify_error_text(raw_text: str, *, exit_code: int | None = None) -> ArchiveError:
    raw = raw_text.lower()
    if "ratelimitexceeded" in raw or "rate_limit_exceeded" in raw or "quota exceeded" in raw:
        return ArchiveError("RATE_LIMITED", "Google Drive API 触发限流，已跳过剩余归档")
    if (
        "context deadline exceeded" in raw
        or "deadline_exceeded" in raw
        or "temporarily unavailable" in raw
        or "timed out" in raw
        or "timeout" in raw
    ):
        return ArchiveError("TIMEOUT", "Google Drive 服务响应超时")
    if (
        "needs authentication" in raw
        or "no credentials" in raw
        or "unauthenticated" in raw
        or "unauthorized" in raw
        or "getting a token" in raw
        or "invalid_grant" in raw
        or "error 401" in raw
    ):
        return ArchiveError("AUTH_FAILED", "Google Drive 未授权或认证令牌暂不可用")
    if (
        "violates the current security policy" in raw
        or "permission denied" in raw
        or "forbidden" in raw
        or "error 403" in raw
    ):
        return ArchiveError("PERMISSION_DENIED", "Google Drive 权限受限，无法执行当前操作")
    if "unknown flag" in raw or "unknown command" in raw:
        return ArchiveError("CLI_USAGE_ERROR", "gdrive CLI 参数或子命令不兼容")
    if exit_code is not None:
        return ArchiveError("GDRIVE_ERROR", f"gdrive 执行失败（退出码 {exit_code}）")
    return ArchiveError("GDRIVE_ERROR", "gdrive 返回错误载荷")


def _classify_cli_failure(proc: subprocess.CompletedProcess[str]) -> ArchiveError:
    return _classify_error_text(f"{proc.stderr or ''}\n{proc.stdout or ''}", exit_code=proc.returncode)


def _classify_json_error(error_value: Any) -> ArchiveError:
    if isinstance(error_value, str):
        text = error_value
    else:
        try:
            text = json.dumps(error_value, ensure_ascii=False)
        except TypeError:
            text = str(error_value)
    return _classify_error_text(text, exit_code=None)


def _effective_timeout(per_call_timeout: float, deadline: float | None) -> float:
    if deadline is None:
        return per_call_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise ArchiveError("BUDGET_EXCEEDED", "本批归档已达时间预算上限，已跳过剩余项")
    return min(per_call_timeout, remaining)


def run_gdrive(
    args: list[str],
    *,
    timeout: float = DEFAULT_CALL_TIMEOUT_SEC,
    deadline: float | None = None,
    expect_json: bool = True,
) -> Any:
    """Run bare `gdrive` CLI (resolved via PATH so Windows .cmd shims work). Retries readonly calls once on transient errors; never retries mutate."""
    gdrive_bin = shutil.which(GDRIVE_BIN)
    if not gdrive_bin:
        raise ArchiveError("CLI_NOT_FOUND", "未找到 gdrive CLI（请先在云端/本地启用并授权 Google Drive 插件）")

    is_readonly = bool(args) and args[0] == "readonly"
    attempts = 2 if is_readonly else 1
    last_err: ArchiveError | None = None

    for attempt in range(attempts):
        call_timeout = _effective_timeout(timeout, deadline)
        try:
            proc = subprocess.run(
                [gdrive_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=call_timeout,
            )
        except subprocess.TimeoutExpired:
            last_err = ArchiveError("TIMEOUT", f"gdrive {' '.join(args[:2])} 超时")
            if attempt + 1 < attempts and (deadline is None or deadline - time.monotonic() > 0.2):
                continue
            raise last_err from None
        except OSError:
            raise ArchiveError("CLI_EXEC_ERROR", "无法启动 gdrive CLI") from None

        if proc.returncode == 0:
            raw = (proc.stdout or "").strip()
            if not expect_json:
                if not raw:
                    return None
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    return raw
                if isinstance(parsed, dict) and parsed.get("error"):
                    raise _classify_json_error(parsed["error"])
                return parsed
            if not raw:
                raise ArchiveError("INVALID_RESPONSE", "gdrive 查询返回空响应")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                raise ArchiveError("INVALID_RESPONSE", "gdrive 查询返回了非 JSON 输出") from None
            if parsed is None:
                raise ArchiveError("INVALID_RESPONSE", "gdrive 查询返回空值（null）")
            if isinstance(parsed, dict) and parsed.get("error"):
                raise _classify_json_error(parsed["error"])
            return parsed

        raw_err = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
        last_err = _classify_cli_failure(proc)
        if (
            attempt + 1 < attempts
            and last_err.code not in {"RATE_LIMITED", "PERMISSION_DENIED", "CLI_USAGE_ERROR"}
            and any(p in raw_err for p in TRANSIENT_READONLY_PATTERNS)
            and (deadline is None or deadline - time.monotonic() > 0.2)
        ):
            continue
        raise last_err

    raise last_err or ArchiveError("GDRIVE_ERROR", "gdrive 执行失败")


def _validate_file_list(payload: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise ArchiveError("INVALID_RESPONSE", f"{label}响应格式异常（预期数组）")
    validated: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            raise ArchiveError("INVALID_RESPONSE", f"{label}响应包含非对象条目")
        fid = row.get("id")
        name = row.get("name")
        mime = row.get("mimeType")
        if not (isinstance(fid, str) and fid.strip() and isinstance(name, str) and name and isinstance(mime, str) and mime):
            raise ArchiveError("INVALID_RESPONSE", f"{label}响应缺少必要元数据字段")
        validated.append(row)
    return validated


def _search_exact_folders(
    parent_id: str,
    name: str,
    *,
    timeout: float,
    deadline: float | None,
) -> list[dict[str, Any]]:
    payload = run_gdrive(
        [
            "readonly",
            "search",
            "--parent-id",
            parent_id,
            "--name-exact",
            name,
            "--type",
            "folder",
            "--max",
            "5",
            "--json",
        ],
        timeout=timeout,
        deadline=deadline,
        expect_json=True,
    )
    rows = _validate_file_list(payload, "目录查询")
    return [
        row
        for row in rows
        if row["name"] == name and row["mimeType"] == FOLDER_MIME and row.get("trashed") is not True
    ]


def verify_private_drive_item(
    item_id: str,
    *,
    expect_folder: bool,
    expected_name: str | None = None,
    expected_parent: str | None = None,
    allowed_mime_prefixes: tuple[str, ...] = (),
    timeout: float,
    deadline: float | None,
) -> dict[str, Any]:
    """Fail-closed privacy & integrity verification shared by Drive folders and candidate files.

    Note: live `gdrive readonly info --json` omits `shared`/`trashed` when false (Go omitempty).
    When present, both fields must be strictly boolean `False`; ownership + single-owner
    permissions provide fail-closed protection against any sharing even when `shared` is omitted.
    """
    invalid_code = "INVALID_FOLDER" if expect_folder else "INVALID_FILE"
    trashed_code = "FOLDER_TRASHED" if expect_folder else "FILE_TRASHED"
    not_private_code = "FOLDER_NOT_PRIVATE" if expect_folder else "FILE_NOT_PRIVATE"
    label = "目录" if expect_folder else "文件"

    info = run_gdrive(
        ["readonly", "info", item_id, "--json"],
        timeout=timeout,
        deadline=deadline,
        expect_json=True,
    )
    if not isinstance(info, dict) or info.get("id") != item_id:
        raise ArchiveError(invalid_code, f"目标{label}元数据校验失败")

    mime = info.get("mimeType")
    if not isinstance(mime, str) or not mime:
        raise ArchiveError(invalid_code, f"目标 Drive {label}缺少有效 MIME 类型")
    if expect_folder:
        if mime != FOLDER_MIME:
            raise ArchiveError(invalid_code, "目标 Drive 对象不是文件夹")
    else:
        if mime == FOLDER_MIME or mime.startswith("application/vnd.google-apps."):
            raise ArchiveError(invalid_code, "目标 Drive 对象不是受支持的原始图片文件")
        if allowed_mime_prefixes and not any(mime.startswith(p) for p in allowed_mime_prefixes):
            raise ArchiveError(invalid_code, "目标 Drive 文件类型不在允许范围内")

    if "trashed" in info and info["trashed"] is not False:
        raise ArchiveError(trashed_code, f"目标 Drive {label}位于回收站或状态异常，已中止操作")
    if "shared" in info and info["shared"] is not False:
        raise ArchiveError(not_private_code, f"目标 Drive {label}已共享或共享状态异常，已中止操作以保护隐私")
    if expected_name is not None and info.get("name") != expected_name:
        raise ArchiveError(invalid_code, f"目标 Drive {label}名称不匹配")
    if expected_parent is not None:
        parents = info.get("parents")
        if not isinstance(parents, list) or expected_parent not in parents:
            raise ArchiveError(invalid_code, f"目标 Drive {label}不属于预期父目录，已中止操作")

    owners = info.get("owners")
    if not isinstance(owners, list) or len(owners) != 1 or not isinstance(owners[0], dict) or owners[0].get("me") is not True:
        raise ArchiveError(not_private_code, f"无法确认目标 Drive {label}仅为本人单一独占，已中止操作")
    owner_perm_id = owners[0].get("permissionId")
    if not isinstance(owner_perm_id, str) or not owner_perm_id.strip():
        raise ArchiveError(not_private_code, f"目标 Drive {label}缺少所有者权限标识，已中止操作以保护隐私")
    owner_perm_id = owner_perm_id.strip()

    perms = info.get("permissions")
    if not isinstance(perms, list) or not perms:
        perms = run_gdrive(
            ["readonly", "permissions", item_id, "--json"],
            timeout=timeout,
            deadline=deadline,
            expect_json=True,
        )
    if not isinstance(perms, list) or len(perms) != 1:
        raise ArchiveError(not_private_code, f"目标 Drive {label}权限非本人单一所有，已中止操作以保护隐私")

    perm = perms[0]
    if not isinstance(perm, dict) or perm.get("type") != "user" or perm.get("role") != "owner":
        raise ArchiveError(not_private_code, f"目标 Drive {label}存在非本人访问权限，已中止操作以保护隐私")
    perm_id = perm.get("id")
    if not isinstance(perm_id, str) or perm_id.strip() != owner_perm_id:
        raise ArchiveError(not_private_code, f"目标 Drive {label}权限标识与本人不一致，已中止操作以保护隐私")
    return info


def verify_private_folder(
    folder_id: str,
    *,
    expected_name: str | None = None,
    expected_parent: str | None = None,
    timeout: float,
    deadline: float | None,
) -> None:
    """Fail-closed privacy & integrity verification for target Drive folders."""
    verify_private_drive_item(
        folder_id,
        expect_folder=True,
        expected_name=expected_name,
        expected_parent=expected_parent,
        timeout=timeout,
        deadline=deadline,
    )


def _extract_id_if_present(payload: Any) -> str | None:
    if isinstance(payload, dict):
        if isinstance(payload.get("id"), str) and payload["id"].strip():
            return payload["id"].strip()
        for nested in ("file", "folder", "data"):
            child = payload.get(nested)
            if isinstance(child, dict) and isinstance(child.get("id"), str) and child["id"].strip():
                return child["id"].strip()
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        fid = payload[0].get("id")
        if isinstance(fid, str) and fid.strip():
            return fid.strip()
    return None


def _create_folder_and_verify(
    name: str,
    parent_id: str,
    label: str,
    *,
    timeout: float,
    deadline: float | None,
) -> str:
    cmd = ["mutate", "mkdir", name]
    if parent_id != "root":
        cmd.extend(["--parent", parent_id])
    cmd.append("--json")
    created = run_gdrive(cmd, timeout=timeout, deadline=deadline, expect_json=False)
    created_id = _extract_id_if_present(created)

    # Always re-query after mkdir to detect concurrent duplicate folder creation
    matches = _search_exact_folders(parent_id, name, timeout=timeout, deadline=deadline)
    if len(matches) > 1:
        raise ArchiveError("DUPLICATE_FOLDER", f"创建{label}后检测到 {len(matches)} 个同名目录，已中止归档防分裂")
    if len(matches) == 0:
        raise ArchiveError("FOLDER_CREATE_UNVERIFIED", f"创建{label}后未能复查确认目录存在，已中止归档")
    resolved_id = matches[0]["id"]
    if created_id and resolved_id != created_id:
        raise ArchiveError("DUPLICATE_FOLDER", f"创建{label}后的复查 ID 不一致，已中止归档防分裂")

    verify_private_folder(
        resolved_id,
        expected_name=name,
        expected_parent=None if parent_id == "root" else parent_id,
        timeout=timeout,
        deadline=deadline,
    )
    return resolved_id


def resolve_root_folder(
    root_name: str,
    root_id: str,
    *,
    timeout: float,
    deadline: float | None,
) -> str:
    if root_id:
        verify_private_folder(root_id, expected_name=root_name, timeout=timeout, deadline=deadline)
        return root_id
    matches = _search_exact_folders("root", root_name, timeout=timeout, deadline=deadline)
    if len(matches) == 1:
        fid = matches[0]["id"]
        verify_private_folder(fid, expected_name=root_name, timeout=timeout, deadline=deadline)
        return fid
    if len(matches) > 1:
        raise ArchiveError(
            "DUPLICATE_FOLDER",
            f"Drive 根目录存在 {len(matches)} 个同名文件夹 {root_name!r}，已中止归档防分裂；请保留一个或设置 DIET_DRIVE_ROOT_ID",
        )
    return _create_folder_and_verify(root_name, "root", f"根目录 {root_name}", timeout=timeout, deadline=deadline)


def resolve_month_folder(
    root_id: str,
    ym: str,
    cache: dict[str, str],
    *,
    timeout: float,
    deadline: float | None,
) -> str:
    if ym in cache:
        return cache[ym]
    matches = _search_exact_folders(root_id, ym, timeout=timeout, deadline=deadline)
    if len(matches) == 1:
        fid = matches[0]["id"]
        verify_private_folder(fid, expected_name=ym, expected_parent=root_id, timeout=timeout, deadline=deadline)
        cache[ym] = fid
        return fid
    if len(matches) > 1:
        raise ArchiveError("DUPLICATE_FOLDER", f"Drive 中存在 {len(matches)} 个同名月份文件夹 {ym!r}，已中止该月归档防分裂")
    fid = _create_folder_and_verify(ym, root_id, f"月份目录 {ym}", timeout=timeout, deadline=deadline)
    cache[ym] = fid
    return fid


def list_month_archived_hashes(
    month_id: str,
    *,
    timeout: float,
    deadline: float | None,
) -> dict[str, str]:
    """List the full monthly folder via `readonly ls` and index valid archived image hashes."""
    payload = run_gdrive(
        ["readonly", "ls", month_id, "--json"],
        timeout=timeout,
        deadline=deadline,
        expect_json=True,
    )
    rows = _validate_file_list(payload, "月份文件列表")
    index: dict[str, str] = {}
    for row in rows:
        if row.get("trashed") is True:
            continue
        mime = row["mimeType"]
        if mime == FOLDER_MIME or not mime.startswith("image/"):
            continue
        name = row["name"]
        m = ARCHIVE_NAME_RE.fullmatch(name)
        if m:
            index.setdefault(m.group(1), name)
    return index


def _ensure_outside_repo(path: Path) -> None:
    resolved = path.resolve()
    repo = REPO_ROOT.resolve()
    if resolved == repo or resolved.is_relative_to(repo):
        raise ArchiveError("STAGING_IN_REPO", "临时暂存目录不能位于 Git 仓库目录内")


def upload_bytes(
    data: bytes,
    target_name: str,
    month_id: str,
    mime_type: str,
    *,
    timeout: float,
    deadline: float | None,
) -> None:
    tmpdir: str | None = None
    try:
        try:
            tmpdir = tempfile.mkdtemp(prefix="diet_archive_")
            tmp_path = Path(tmpdir)
            _ensure_outside_repo(tmp_path)
            staged = tmp_path / target_name
            staged.write_bytes(data)
        except ArchiveError:
            raise
        except OSError:
            raise ArchiveError("STAGING_FAILED", "创建或写入系统临时暂存文件失败") from None

        run_gdrive(
            [
                "mutate",
                "upload",
                str(staged),
                "--parent",
                month_id,
                "--mime-type",
                mime_type,
                "--json",
            ],
            timeout=timeout,
            deadline=deadline,
            expect_json=False,
        )
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _prepare_item(
    spec: dict[str, Any],
    default_day: str,
    default_time: str,
) -> tuple[dict[str, Any], bytes | None]:
    raw_path = str(spec.get("path") or "").strip()
    raw_kind = str(spec.get("kind") or "").strip().lower()
    result: dict[str, Any] = {
        "source_path": raw_path,
        "kind": raw_kind,
        "date": default_day,
        "time": default_time,
    }
    try:
        if not raw_path:
            raise ArchiveError("INVALID_INPUT", "缺少图片本地路径 path")
        if raw_kind not in VALID_KINDS:
            raise ArchiveError("INVALID_INPUT", f"无效图片类别 kind={raw_kind!r}，必须是 {', '.join(VALID_KINDS)} 之一")
        day = parse_flexible_date(spec.get("date") or default_day)
        time_str = validate_time(str(spec.get("time") or default_time))
        result["date"] = day
        result["time"] = time_str

        src = Path(raw_path)
        if not src.exists() or not src.is_file():
            raise ArchiveError("FILE_NOT_FOUND", "图片文件不存在或不可读")
        data = src.read_bytes()
        ext, mime_type = detect_image_format(data)
        full_sha256 = hashlib.sha256(data).hexdigest()
        hash16 = full_sha256[:16]
        hhmm = time_str.replace(":", "")
        target_name = f"{day}_{hhmm}_{raw_kind}_{hash16}{ext}"
        result.update(
            {
                "ym": day[:7],
                "full_sha256": full_sha256,
                "hash16": hash16,
                "hash8": full_sha256[:8],
                "target_name": target_name,
                "detected_mime": mime_type,
                "bytes": len(data),
            }
        )
        return result, data
    except ArchiveError as exc:
        result["status"] = "failed"
        result["error_code"] = exc.code
        result["error"] = exc.message
        return result, None
    except Exception as exc:
        result["status"] = "failed"
        result["error_code"] = "INVALID_INPUT"
        result["error"] = str(exc)
        return result, None


def _fail_record(rec: dict[str, Any], exc: ArchiveError) -> None:
    rec["status"] = "failed"
    rec["error_code"] = exc.code
    rec["error"] = exc.message


def archive_items(
    specs: list[dict[str, Any]],
    *,
    root_name: str = DEFAULT_ROOT_NAME,
    root_id: str = "",
    default_date: str | None = None,
    default_time: str | None = None,
    timeout: float = DEFAULT_CALL_TIMEOUT_SEC,
    budget: float = DEFAULT_BATCH_BUDGET_SEC,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not specs:
        raise ValueError("至少需要提供 1 张待归档图片")
    clean_root = root_name.strip()
    if not clean_root or "/" in clean_root or "\\" in clean_root:
        raise ValueError("root_name 必须是非空单级目录名")
    valid_number(timeout, "timeout", positive=True)
    valid_number(budget, "budget", positive=True)

    deadline = None if dry_run else time.monotonic() + budget
    now_bj = now_beijing()
    fallback_day = parse_flexible_date(default_date) if default_date else now_bj.strftime("%Y-%m-%d")
    fallback_time = validate_time(default_time) if default_time else now_bj.strftime("%H:%M")

    prepared: list[tuple[dict[str, Any], bytes | None]] = []
    for spec in specs:
        if deadline is not None and deadline - time.monotonic() <= 0.05:
            rec = {
                "source_path": str(spec.get("path") or "").strip(),
                "kind": str(spec.get("kind") or "").strip().lower(),
                "date": fallback_day,
                "time": fallback_time,
            }
            _fail_record(rec, ArchiveError("BUDGET_EXCEEDED", "本批归档已达时间预算上限，已跳过剩余项"))
            prepared.append((rec, None))
            continue
        prepared.append(_prepare_item(spec, fallback_day, fallback_time))

    valid_indices = [idx for idx, (_, data) in enumerate(prepared) if data is not None]

    if dry_run:
        for idx in valid_indices:
            rec, _ = prepared[idx]
            rec["status"] = "dry_run"
            rec["drive_path"] = f"{clean_root}/{rec['ym']}/{rec['target_name']}"
    elif valid_indices:
        resolved_root_id: str | None = None
        root_err: ArchiveError | None = None
        try:
            resolved_root_id = resolve_root_folder(clean_root, root_id.strip(), timeout=timeout, deadline=deadline)
        except ArchiveError as exc:
            root_err = exc

        if root_err is not None or not resolved_root_id:
            err = root_err or ArchiveError("INVALID_FOLDER", "无法定位 Drive 根目录")
            for idx in valid_indices:
                _fail_record(prepared[idx][0], err)
        else:
            month_cache: dict[str, str] = {}
            month_hashes_cache: dict[str, dict[str, str]] = {}
            month_errors: dict[str, ArchiveError] = {}
            batch_seen_by_month: dict[str, dict[str, str]] = {}
            unknown_by_month: dict[str, set[str]] = {}
            batch_abort_err: ArchiveError | None = None

            for idx in valid_indices:
                rec, data = prepared[idx]
                assert data is not None
                if batch_abort_err is not None:
                    _fail_record(rec, batch_abort_err)
                    continue

                ym = rec["ym"]
                full_sha256 = rec["full_sha256"]
                hash16 = rec["hash16"]
                hash8 = rec["hash8"]
                target_name = rec["target_name"]

                if ym in month_errors:
                    _fail_record(rec, month_errors[ym])
                    continue

                try:
                    month_id = resolve_month_folder(
                        resolved_root_id, ym, month_cache, timeout=timeout, deadline=deadline
                    )
                    if ym not in month_hashes_cache:
                        month_hashes_cache[ym] = list_month_archived_hashes(
                            month_id, timeout=timeout, deadline=deadline
                        )
                except ArchiveError as exc:
                    if exc.code in ABORT_BATCH_CODES:
                        batch_abort_err = exc
                        _fail_record(rec, exc)
                    else:
                        month_errors[ym] = exc
                        _fail_record(rec, exc)
                    continue

                month_seen = batch_seen_by_month.setdefault(ym, {})
                if full_sha256 in month_seen:
                    rec["status"] = "duplicate_skipped"
                    rec["drive_path"] = f"{clean_root}/{ym}/{month_seen[full_sha256]}"
                    continue

                month_unknown = unknown_by_month.setdefault(ym, set())
                if full_sha256 in month_unknown:
                    rec["status"] = "unknown"
                    rec["error_code"] = "DUPLICATE_OF_UNKNOWN_UPLOAD"
                    rec["error"] = "同批相同原图前次上传状态未知，已跳过以防重复上传"
                    continue

                month_index = month_hashes_cache[ym]
                existing_name = month_index.get(hash16) or month_index.get(hash8)
                if existing_name:
                    month_seen[full_sha256] = existing_name
                    rec["status"] = "duplicate_skipped"
                    rec["drive_path"] = f"{clean_root}/{ym}/{existing_name}"
                    continue

                try:
                    upload_bytes(data, target_name, month_id, rec["detected_mime"], timeout=timeout, deadline=deadline)
                    month_seen[full_sha256] = target_name
                    month_index[hash16] = target_name
                    rec["status"] = "uploaded"
                    rec["drive_path"] = f"{clean_root}/{ym}/{target_name}"
                except ArchiveError as exc:
                    if exc.code == "TIMEOUT":
                        month_unknown.add(full_sha256)
                        rec["status"] = "unknown"
                        rec["error_code"] = "UPLOAD_TIMEOUT_UNKNOWN"
                        rec["error"] = "上传超时，远端状态未知；已中止重试以防重复上传，请稍后只读核验"
                    else:
                        if exc.code in ABORT_BATCH_CODES:
                            batch_abort_err = exc
                        _fail_record(rec, exc)

    results = []
    for rec, _ in prepared:
        item_out = {
            "source_path": rec["source_path"],
            "kind": rec["kind"],
            "date": rec["date"],
            "time": rec["time"],
            "status": rec["status"],
        }
        if "drive_path" in rec:
            item_out["drive_path"] = rec["drive_path"]
        if "detected_mime" in rec:
            item_out["detected_mime"] = rec["detected_mime"]
        if "bytes" in rec:
            item_out["bytes"] = rec["bytes"]
        if "error_code" in rec:
            item_out["error_code"] = rec["error_code"]
        if "error" in rec:
            item_out["error"] = rec["error"]
        results.append(item_out)

    summary = {
        "total": len(results),
        "uploaded": sum(1 for r in results if r["status"] == "uploaded"),
        "duplicate_skipped": sum(1 for r in results if r["status"] == "duplicate_skipped"),
        "dry_run": sum(1 for r in results if r["status"] == "dry_run"),
        "unknown": sum(1 for r in results if r["status"] == "unknown"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }
    return {
        "ok": summary["failed"] == 0 and summary["unknown"] == 0,
        "root_folder": clean_root,
        "summary": summary,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="将餐食、营养成分表或体脂截图归档到私人 Google Drive（DietAgent/YYYY-MM/）"
    )
    parser.add_argument("paths", nargs="*", help="待归档的本地图片路径（与 --items-json 二选一）")
    parser.add_argument("--items-json", help="混合批量 JSON 数组，每项含 path、kind，可选 date/time")
    parser.add_argument("--kind", default="", choices=["", *VALID_KINDS], help="单类批量时的图片类别")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认北京时间今天）")
    parser.add_argument("--time", default="", help="时间 HH:MM（默认北京时间现在）")
    parser.add_argument("--root-name", default=DEFAULT_ROOT_NAME, help="Drive 根目录名（默认 DietAgent）")
    parser.add_argument(
        "--root-id",
        default=os.environ.get("DIET_DRIVE_ROOT_ID", ""),
        help="可选 Drive 根目录 ID（默认读环境变量 DIET_DRIVE_ROOT_ID）",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_CALL_TIMEOUT_SEC, help="单次 gdrive 调用超时秒数")
    parser.add_argument("--budget", type=float, default=DEFAULT_BATCH_BUDGET_SEC, help="整批归档总时间预算秒数")
    parser.add_argument("--dry-run", action="store_true", help="仅校验魔数与命名，不调用 gdrive")
    args = parser.parse_args()

    try:
        if args.items_json and args.paths:
            raise ValueError("不能同时传入位置路径参数和 --items-json")
        if args.items_json:
            raw_specs = json.loads(args.items_json)
            if not isinstance(raw_specs, list) or not all(isinstance(x, dict) for x in raw_specs):
                raise ValueError("--items-json 必须是对象数组")
            specs = raw_specs
        elif args.paths:
            if not args.kind:
                raise ValueError("传入位置路径时必须指定 --kind")
            specs = [{"path": p, "kind": args.kind} for p in args.paths]
        else:
            raise ValueError("请提供图片路径或 --items-json")

        out = archive_items(
            specs,
            root_name=args.root_name,
            root_id=args.root_id,
            default_date=args.date or None,
            default_time=args.time or None,
            timeout=args.timeout,
            budget=args.budget,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not out["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
