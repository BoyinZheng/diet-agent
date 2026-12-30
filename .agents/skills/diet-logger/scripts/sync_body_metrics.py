"""Upsert single or batch body metrics (weight, body fat %, muscle mass) into data/body_metrics.csv.

Supports single-day CLI args as well as --records-json for batch importing
multiple days extracted from a 康乐达日记 screenshot.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any

from common import (
    BODY_METRICS_HEADERS,
    BODY_METRICS_PATH,
    compute_baseline_targets,
    load_profile,
    now_beijing,
    parse_flexible_date,
    parse_flexible_float,
    read_csv_rows,
    rollback_on_error,
    sanitize_csv_text,
    save_profile,
    write_csv_rows,
)


def normalize_body_fat(raw: str | float | None) -> float | None:
    val = parse_flexible_float(raw)
    if val is None:
        return None
    if not math.isfinite(val):
        raise ValueError("体脂率必须是有限数值")
    if 0.0 < val < 1.0:
        val *= 100.0
    if not (3.0 <= val <= 60.0):
        raise ValueError(f"体脂率 {val:.2f}% 超出合理范围 [3, 60]，已拒绝写入")
    return round(val, 2)


def normalize_weight(raw: str | float | None) -> float:
    val = parse_flexible_float(raw)
    if val is None:
        raise ValueError("缺少体重数值 (weight_kg)")
    if not math.isfinite(val):
        raise ValueError("体重必须是有限数值")
    if not (30.0 <= val <= 250.0):
        raise ValueError(f"体重 {val:.2f} kg 超出合理范围 [30, 250]，已拒绝写入")
    return round(val, 2)


def normalize_muscle_mass(
    raw: str | float | None,
    weight_kg: float,
    body_fat_pct: float | None = None,
) -> float | None:
    val = parse_flexible_float(raw)
    if val is None:
        return None
    if not math.isfinite(val):
        raise ValueError("肌肉量必须是有限数值")
    if not (15.0 <= val < weight_kg):
        raise ValueError(f"肌肉量 {val:.2f} kg 超出合理范围 [15, 体重 {weight_kg:.2f})，已拒绝写入")
    if body_fat_pct is not None:
        lbm = weight_kg * (1.0 - body_fat_pct / 100.0)
        if val > lbm + 0.5:
            raise ValueError(
                f"肌肉量 {val:.2f} kg 高于去脂体重 {lbm:.2f} kg（容差 0.5 kg），请核对体重/体脂/肌肉量"
            )
    return round(val, 2)


def sync_batch(records: list[dict[str, Any]], default_source: str = "tanita_screenshot") -> dict[str, Any]:
    if not records:
        raise ValueError("记录列表不能为空")

    recorded_at = now_beijing().isoformat(timespec="seconds")
    rows = read_csv_rows(BODY_METRICS_PATH)
    by_date: dict[str, dict[str, str]] = {r["date"]: r for r in rows if r.get("date")}

    inserted = 0
    updated = 0
    processed: list[dict[str, str]] = []

    seen = set()
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str) or not item["date"].strip():
            raise ValueError("批量导入每条记录必须明确提供 date")
        day = parse_flexible_date(item["date"])
        if day in seen:
            raise ValueError(f"批次日期 {day} 重复，请先去重，优先保留早晨空腹记录")
        seen.add(day)
        weight_kg = normalize_weight(item.get("weight_kg"))
        body_fat_pct = normalize_body_fat(item.get("body_fat_pct"))
        raw_muscle = item.get("muscle_mass_kg")
        source = sanitize_csv_text(item.get("source") or default_source)

        prev = by_date.get(day)
        prev_weight = parse_flexible_float(prev.get("weight_kg")) if prev and prev.get("weight_kg") else None
        same_weigh_in = prev_weight is not None and abs(weight_kg - prev_weight) <= 1.0
        if body_fat_pct is None and prev and prev.get("body_fat_pct"):
            body_fat_pct = float(prev["body_fat_pct"])

        muscle_mass_kg = normalize_muscle_mass(raw_muscle, weight_kg, body_fat_pct)
        if muscle_mass_kg is None and prev and prev.get("muscle_mass_kg") and same_weigh_in:
            try:
                muscle_mass_kg = normalize_muscle_mass(prev["muscle_mass_kg"], weight_kg, body_fat_pct)
            except ValueError:
                muscle_mass_kg = None

        if day in by_date:
            updated += 1
        else:
            inserted += 1

        row = {
            "date": day,
            "weight_kg": f"{weight_kg:.2f}",
            "body_fat_pct": f"{body_fat_pct:.2f}" if body_fat_pct is not None else "",
            "muscle_mass_kg": f"{muscle_mass_kg:.2f}" if muscle_mass_kg is not None else "",
            "source": source,
            "recorded_at": recorded_at,
        }
        by_date[day] = row
        processed.append(row)

    sorted_rows = [by_date[k] for k in sorted(by_date.keys())]

    # Auto-initialize Katch-McArdle baseline once using the latest chronological record
    profile_initialized = False
    profile = load_profile()
    if sorted_rows:
        latest = sorted_rows[-1]
        latest_w = float(latest["weight_kg"])
        latest_bf = float(latest["body_fat_pct"]) if latest.get("body_fat_pct") else None
        if not profile.get("targets", {}).get("initialized", False):
            profile["targets"] = compute_baseline_targets(
                profile, latest_w, latest_bf, baseline_date=latest["date"]
            )
            profile_initialized = True

    with rollback_on_error(BODY_METRICS_PATH):
        write_csv_rows(BODY_METRICS_PATH, BODY_METRICS_HEADERS, sorted_rows)
        if profile_initialized:
            save_profile(profile)

    return {
        "ok": True,
        "inserted": inserted,
        "updated": updated,
        "total_body_records": len(sorted_rows),
        "processed": processed,
        "latest_record": sorted_rows[-1] if sorted_rows else None,
        "profile_baseline_initialized": profile_initialized,
        "targets": profile.get("targets"),
    }


def recalc_baseline_from_latest() -> dict[str, Any]:
    rows = read_csv_rows(BODY_METRICS_PATH)
    valid = [r for r in rows if r.get("date") and r.get("weight_kg")]
    if not valid:
        raise ValueError("data/body_metrics.csv 中尚无有效体重记录")
    valid.sort(key=lambda r: r["date"])
    latest = valid[-1]
    latest_w = float(latest["weight_kg"])
    latest_bf = float(latest["body_fat_pct"]) if latest.get("body_fat_pct") else None
    profile = load_profile()
    profile["targets"] = compute_baseline_targets(
        profile, latest_w, latest_bf, baseline_date=latest["date"]
    )
    save_profile(profile)
    return {
        "ok": True,
        "action": "recalculated_baseline",
        "latest_record": latest,
        "targets": profile["targets"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="写入单条或批量体重、体脂率与肌肉量到 data/body_metrics.csv")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--records-json", help="JSON 数组，每项含 date/weight_kg，可选 body_fat_pct/muscle_mass_kg")
    parser.add_argument("--date", default="", help="单条日期 YYYY-MM-DD（默认今天北京时间）")
    mode.add_argument("--weight", default="", help="单条体重 (kg)")
    parser.add_argument("--body-fat", default="", help="单条体脂率（支持 16.5 或 0.165）")
    parser.add_argument("--muscle-mass", default="", help="单条肌肉量 (kg)")
    parser.add_argument("--source", default="tanita_screenshot", help="数据来源标识")
    parser.add_argument(
        "--recalc-baseline",
        action="store_true",
        help="按最新称重数据重算 config/profile.json 基线（须经用户明确确认后使用）",
    )
    args = parser.parse_args()

    try:
        if args.records_json is not None:
            items = json.loads(args.records_json)
            if not isinstance(items, list):
                raise ValueError("--records-json 必须是 JSON 数组")
            result = sync_batch(items, default_source=args.source)
            if args.recalc_baseline:
                recalc = recalc_baseline_from_latest()
                result["baseline_recalculated"] = True
                result["targets"] = recalc["targets"]
        elif args.weight:
            result = sync_batch(
                [
                    {
                        "date": parse_flexible_date(args.date),
                        "weight_kg": args.weight,
                        "body_fat_pct": args.body_fat,
                        "muscle_mass_kg": args.muscle_mass,
                        "source": args.source,
                    }
                ],
                default_source=args.source,
            )
            if args.recalc_baseline:
                recalc = recalc_baseline_from_latest()
                result["baseline_recalculated"] = True
                result["targets"] = recalc["targets"]
        elif args.recalc_baseline:
            result = recalc_baseline_from_latest()
        else:
            raise ValueError("请提供 --records-json、--weight 或 --recalc-baseline")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
