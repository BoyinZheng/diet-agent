"""Archive meal, nutrition-label, and body-metric photos to private Google Drive.

Images are staged strictly in the system temporary directory (never inside the Git repo),
sniffed by magic bytes for real format/MIME, deduplicated per month via SHA-256 prefix,
and stored flat by month under ``DietAgent/YYYY-MM/YYYY-MM-DD_HHMM_<kind>_<hash8><ext>``.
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
from pathlib import Path
from typing import Any

from common import REPO_ROOT, now_beijing, parse_flexible_date, valid_number, validate_time

FOLDER_MIME = "application/vnd.google-apps.folder"
GDRIVE_BIN = "gdrive"
DEFAULT_ROOT_NAME = "DietAgent"
DEFAULT_TIMEOUT_SEC = 25.0

VALID_KINDS = ("breakfast", "lunch", "dinner", "snack", "label", "body")

SUFFIX_MIME_MAP: dict[str, tuple[str, str]] = {
    ".jpg": (".jpg", "image/jpeg"),
    ".jpeg": (".jpg", "image/jpeg"),
    ".png": (".png", "image/png"),
    ".webp": (".webp", "image/webp"),
    ".gif": (".gif", "image/gif"),
    ".bmp": (".bmp", "image/bmp"),
    ".heic": (".heic", "image/heic"),
    ".heif": (".heif", "image/heif"),
    ".avif": (".avif", "image/avif"),
}

TRANSIENT_READONLY_PATTERNS = (
    "context deadline exceeded",
    "temporarily unavailable",
)


def detect_image_format(data: bytes, fallback_suffix: str = "") -> tuple[str, str]:
    """Detect real image extension and MIME type from magic bytes before trusting suffix."""
    if not data:
        raise ValueError("图片文件为空")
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

    suffix = fallback_suffix.strip().lower()
    if suffix in SUFFIX_MIME_MAP:
        return SUFFIX_MIME_MAP[suffix]
    raise ValueError(f"无法识别图片格式（后缀: {fallback_suffix or '无'}）")


def _extract_error(proc: subprocess.CompletedProcess[str]) -> str:
    msg = (proc.stderr or proc.stdout or "").strip()
    if not msg:
        return f"gdrive 退出码 {proc.returncode}"
    first_line = msg.splitlines()[0].strip()
    if "rateLimitExceeded" in msg or "RATE_LIMIT_EXCEEDED" in msg:
        return "Google Drive API 触发限流（rateLimitExceeded）"
    return first_line[:240]


def run_gdrive(
    args: list[str],
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    expect_json: bool = True,
) -> Any:
    """Run bare `gdrive` CLI. Retries readonly calls once on transient error."""
    if not shutil.which(GDRIVE_BIN):
        raise RuntimeError("未找到 gdrive CLI（请先在云端/本地启用并授权 Google Drive 插件）")

    is_readonly = bool(args) and args[0] == "readonly"
    attempts = 2 if is_readonly else 1
    last_error = ""

    for attempt in range(attempts):
        try:
            proc = subprocess.run(
                [GDRIVE_BIN, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            last_error = f"gdrive {' '.join(args[:2])} 超时（>{timeout:g}s）"
            if attempt + 1 < attempts:
                continue
            raise RuntimeError(last_error) from None
        except OSError as exc:
            raise RuntimeError(f"无法启动 gdrive CLI: {exc}") from None

        if proc.returncode == 0:
            raw = (proc.stdout or "").strip()
            if not expect_json:
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return raw
            if not raw:
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"gdrive 返回了非 JSON 输出: {exc}") from None

        err_text = (proc.stderr or proc.stdout or "").lower()
        last_error = _extract_error(proc)
        if attempt + 1 < attempts and any(p in err_text for p in TRANSIENT_READONLY_PATTERNS):
            continue
        raise RuntimeError(last_error)

    raise RuntimeError(last_error or "gdrive 执行失败")


def _extract_id_if_present(payload: Any) -> str | None:
    if isinstance(payload, dict):
        if payload.get("id"):
            return str(payload["id"])
        for nested in ("file", "folder", "data"):
            child = payload.get(nested)
            if isinstance(child, dict) and child.get("id"):
                return str(child["id"])
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict) and payload[0].get("id"):
        return str(payload[0]["id"])
    return None


def _create_folder_and_resolve_id(name: str, parent_id: str, label: str, *, timeout: float) -> str:
    cmd = ["mutate", "mkdir", name]
    if parent_id != "root":
        cmd.extend(["--parent", parent_id])
    cmd.append("--json")
    created = run_gdrive(cmd, timeout=timeout, expect_json=False)
    created_id = _extract_id_if_present(created)
    if created_id:
        return created_id
    matches = _search_exact_folders(parent_id, name, timeout=timeout)
    if len(matches) == 1:
        return str(matches[0]["id"])
    if len(matches) > 1:
        raise RuntimeError(f"创建{label}后检测到 {len(matches)} 个同名目录，已中止归档防分裂")
    raise RuntimeError(f"gdrive 创建{label}成功但未能检索到目录 ID")


def _search_exact_folders(parent_id: str, name: str, *, timeout: float) -> list[dict[str, Any]]:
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
    )
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise RuntimeError("gdrive search 返回格式异常（预期数组）")
    return [
        row
        for row in payload
        if isinstance(row, dict)
        and row.get("name") == name
        and row.get("mimeType") == FOLDER_MIME
        and row.get("id")
    ]


def resolve_root_folder(root_name: str, root_id: str, *, timeout: float) -> str:
    if root_id:
        return root_id
    matches = _search_exact_folders("root", root_name, timeout=timeout)
    if len(matches) == 1:
        return str(matches[0]["id"])
    if len(matches) > 1:
        raise RuntimeError(
            f"Drive 根目录存在 {len(matches)} 个同名文件夹 {root_name!r}，已中止归档防分裂；请合并保留一个或设置环境变量 DIET_DRIVE_ROOT_ID"
        )
    return _create_folder_and_resolve_id(root_name, "root", f"根目录 {root_name}", timeout=timeout)


def resolve_month_folder(
    root_id: str,
    ym: str,
    cache: dict[str, str],
    *,
    timeout: float,
) -> str:
    if ym in cache:
        return cache[ym]
    matches = _search_exact_folders(root_id, ym, timeout=timeout)
    if len(matches) == 1:
        cache[ym] = str(matches[0]["id"])
        return cache[ym]
    if len(matches) > 1:
        raise RuntimeError(f"Drive 中存在 {len(matches)} 个同名月份文件夹 {ym!r}，已中止该月归档防分裂")
    folder_id = _create_folder_and_resolve_id(ym, root_id, f"月份目录 {ym}", timeout=timeout)
    cache[ym] = folder_id
    return folder_id


def find_existing_hash(month_id: str, hash8: str, *, timeout: float) -> str | None:
    payload = run_gdrive(
        [
            "readonly",
            "search",
            "--parent-id",
            month_id,
            "--name-contains",
            hash8,
            "--max",
            "10",
            "--json",
        ],
        timeout=timeout,
    )
    if not isinstance(payload, list):
        return None
    pattern = re.compile(rf"_{re.escape(hash8)}\.[^.]+$")
    for row in payload:
        if not isinstance(row, dict) or row.get("mimeType") == FOLDER_MIME:
            continue
        name = str(row.get("name") or "")
        if pattern.search(name):
            return name
    return None


def _ensure_outside_repo(path: Path) -> None:
    resolved = path.resolve()
    repo = REPO_ROOT.resolve()
    if resolved == repo or resolved.is_relative_to(repo):
        raise RuntimeError("临时暂存目录不能位于 Git 仓库目录内")


def upload_bytes(data: bytes, target_name: str, month_id: str, mime_type: str, *, timeout: float) -> None:
    with tempfile.TemporaryDirectory(prefix="diet_archive_") as tmpdir:
        tmp_path = Path(tmpdir)
        _ensure_outside_repo(tmp_path)
        staged = tmp_path / target_name
        staged.write_bytes(data)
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
            expect_json=False,
        )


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
            raise ValueError("缺少图片本地路径 path")
        if raw_kind not in VALID_KINDS:
            raise ValueError(f"无效图片类别 kind={raw_kind!r}，必须是 {', '.join(VALID_KINDS)} 之一")
        day = parse_flexible_date(spec.get("date") or default_day)
        time_str = validate_time(str(spec.get("time") or default_time))
        result["date"] = day
        result["time"] = time_str

        src = Path(raw_path)
        if not src.exists() or not src.is_file():
            raise ValueError("图片文件不存在或不可读")
        data = src.read_bytes()
        ext, mime_type = detect_image_format(data, src.suffix)
        hash8 = hashlib.sha256(data).hexdigest()[:8]
        hhmm = time_str.replace(":", "")
        target_name = f"{day}_{hhmm}_{raw_kind}_{hash8}{ext}"
        result.update(
            {
                "ym": day[:7],
                "hash8": hash8,
                "target_name": target_name,
                "detected_mime": mime_type,
                "bytes": len(data),
            }
        )
        return result, data
    except Exception as exc:
        result["status"] = "failed"
        result["error"] = str(exc)
        return result, None


def archive_items(
    specs: list[dict[str, Any]],
    *,
    root_name: str = DEFAULT_ROOT_NAME,
    root_id: str = "",
    default_date: str | None = None,
    default_time: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not specs:
        raise ValueError("至少需要提供 1 张待归档图片")
    clean_root = root_name.strip()
    if not clean_root or "/" in clean_root or "\\" in clean_root:
        raise ValueError("root_name 必须是非空单级目录名")
    valid_number(timeout, "timeout", positive=True)

    now_bj = now_beijing()
    fallback_day = parse_flexible_date(default_date) if default_date else now_bj.strftime("%Y-%m-%d")
    fallback_time = validate_time(default_time) if default_time else now_bj.strftime("%H:%M")

    prepared: list[tuple[dict[str, Any], bytes | None]] = [
        _prepare_item(spec, fallback_day, fallback_time) for spec in specs
    ]

    valid_indices = [idx for idx, (_, data) in enumerate(prepared) if data is not None]

    if dry_run:
        for idx in valid_indices:
            rec, _ = prepared[idx]
            rec["status"] = "dry_run"
            rec["drive_path"] = f"{clean_root}/{rec['ym']}/{rec['target_name']}"
    elif valid_indices:
        resolved_root_id: str | None = None
        root_error: str | None = None
        try:
            resolved_root_id = resolve_root_folder(clean_root, root_id.strip(), timeout=timeout)
        except Exception as exc:
            root_error = str(exc)

        if root_error is not None or not resolved_root_id:
            for idx in valid_indices:
                rec, _ = prepared[idx]
                rec["status"] = "failed"
                rec["error"] = root_error or "无法定位 Drive 根目录"
        else:
            month_cache: dict[str, str] = {}
            month_errors: dict[str, str] = {}
            seen_by_month: dict[str, dict[str, str]] = {}

            for idx in valid_indices:
                rec, data = prepared[idx]
                assert data is not None
                ym = rec["ym"]
                hash8 = rec["hash8"]
                target_name = rec["target_name"]

                if ym in month_errors:
                    rec["status"] = "failed"
                    rec["error"] = month_errors[ym]
                    continue

                try:
                    month_id = resolve_month_folder(resolved_root_id, ym, month_cache, timeout=timeout)
                except Exception as exc:
                    month_errors[ym] = str(exc)
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    continue

                month_seen = seen_by_month.setdefault(ym, {})
                if hash8 in month_seen:
                    rec["status"] = "duplicate_skipped"
                    rec["drive_path"] = f"{clean_root}/{ym}/{month_seen[hash8]}"
                    continue

                try:
                    existing_name = find_existing_hash(month_id, hash8, timeout=timeout)
                    if existing_name:
                        month_seen[hash8] = existing_name
                        rec["status"] = "duplicate_skipped"
                        rec["drive_path"] = f"{clean_root}/{ym}/{existing_name}"
                        continue

                    upload_bytes(data, target_name, month_id, rec["detected_mime"], timeout=timeout)
                    month_seen[hash8] = target_name
                    rec["status"] = "uploaded"
                    rec["drive_path"] = f"{clean_root}/{ym}/{target_name}"
                except Exception as exc:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)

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
        if "error" in rec:
            item_out["error"] = rec["error"]
        results.append(item_out)

    summary = {
        "total": len(results),
        "uploaded": sum(1 for r in results if r["status"] == "uploaded"),
        "duplicate_skipped": sum(1 for r in results if r["status"] == "duplicate_skipped"),
        "dry_run": sum(1 for r in results if r["status"] == "dry_run"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }
    return {
        "ok": summary["failed"] == 0,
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
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="单次 gdrive 调用超时秒数")
    parser.add_argument("--dry-run", action="store_true", help="仅校验格式与命名，不调用 gdrive")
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
