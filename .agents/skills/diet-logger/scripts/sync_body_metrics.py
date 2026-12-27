"""Upsert body metrics (weight & body fat %) into data/body_metrics.csv.

Designed for GitHub Actions (triggered by iOS Shortcuts reading Apple Health
from 康乐达日记/TANITA) as well as manual CLI updates.
"""

from __future__ import annotations

import argparse
import json
import sys

from common import (
    BODY_METRICS_HEADERS,
    BODY_METRICS_PATH,
    compute_baseline_targets,
    load_profile,
    now_beijing,
    parse_flexible_date,
    parse_flexible_float,
    read_csv_rows,
    save_profile,
    write_csv_rows,
)


def normalize_body_fat(raw: str | float | None) -> float | None:
    val = parse_flexible_float(raw)
    if val is None:
        return None
    # Apple Health / Shortcuts often exports body fat percentage as a fraction (e.g. 0.165)
    if 0.0 < val < 1.0:
        val *= 100.0
    if not (3.0 <= val <= 60.0):
        raise ValueError(f"体脂率 {val:.2f}% 超出合理范围 [3, 60]，已拒绝写入")
    return round(val, 2)


def normalize_weight(raw: str | float | None) -> float:
    val = parse_flexible_float(raw)
    if val is None:
        raise ValueError("缺少体重数值 (weight_kg)")
    if not (30.0 <= val <= 250.0):
        raise ValueError(f"体重 {val:.2f} kg 超出合理范围 [30, 250]，已拒绝写入")
    return round(val, 2)


def sync_metrics(
    date_raw: str | None,
    weight_raw: str | float | None,
    body_fat_raw: str | float | None,
    source: str = "apple_health_tanita",
) -> dict:
    day = parse_flexible_date(date_raw)
    weight_kg = normalize_weight(weight_raw)
    body_fat_pct = normalize_body_fat(body_fat_raw)
    recorded_at = now_beijing().isoformat(timespec="seconds")

    rows = read_csv_rows(BODY_METRICS_PATH)
    by_date: dict[str, dict] = {}
    for r in rows:
        if r.get("date"):
            by_date[r["date"]] = r

    prev = by_date.get(day)
    # Preserve existing body_fat_pct on the same day if a weight-only update arrives
    if body_fat_pct is None and prev and prev.get("body_fat_pct"):
        body_fat_pct = float(prev["body_fat_pct"])

    action = "updated" if day in by_date else "inserted"
    by_date[day] = {
        "date": day,
        "weight_kg": f"{weight_kg:.2f}",
        "body_fat_pct": f"{body_fat_pct:.2f}" if body_fat_pct is not None else "",
        "source": (source or "apple_health_tanita").strip(),
        "recorded_at": recorded_at,
    }

    sorted_rows = [by_date[k] for k in sorted(by_date.keys())]
    write_csv_rows(BODY_METRICS_PATH, BODY_METRICS_HEADERS, sorted_rows)

    profile_initialized = False
    profile = load_profile()
    if not profile.get("targets", {}).get("initialized", False):
        profile["targets"] = compute_baseline_targets(profile, weight_kg, body_fat_pct)
        save_profile(profile)
        profile_initialized = True

    return {
        "ok": True,
        "action": action,
        "record": by_date[day],
        "profile_baseline_initialized": profile_initialized,
        "targets": profile.get("targets"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="同步体重与体脂率到 data/body_metrics.csv")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认北京时间今天）")
    parser.add_argument("--weight", required=True, help="体重 (kg)")
    parser.add_argument("--body-fat", default="", help="体脂率（支持 16.5 或 0.165）")
    parser.add_argument("--source", default="apple_health_tanita", help="数据来源")
    args = parser.parse_args()

    try:
        result = sync_metrics(args.date, args.weight, args.body_fat, args.source)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
