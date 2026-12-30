"""Log workout sessions into data/workouts.csv and compute Method B dynamic calorie/carb bonus."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from common import (
    WORKOUT_HEADERS,
    WORKOUTS_PATH,
    compact_json,
    estimate_workout_energy,
    get_weight_as_of,
    infer_intensity_from_rpe,
    round_to_10,
    sanitize_csv_text,
    validate_time,
    workout_adjustment,
    load_profile,
    now_beijing,
    parse_flexible_date,
    read_csv_rows,
    write_csv_rows,
)
from log_meal import get_day_summary, render_progress_table

WORKOUT_TYPES = [
    "push",
    "pull",
    "legs",
    "upper",
    "lower",
    "full_body",
    "arms_shoulders",
    "core",
    "cardio",
    "other",
]


def normalize_day(rows: list[dict], day: str, profile: dict) -> None:
    sessions = [r for r in rows if r["date"] == day]
    # Allocate the rounded running total, preserving each original estimate for later edits.
    raw_total = 0.0
    allocated = 0
    for row in sessions:
        raw_total += float(row.get("raw_burn_kcal") or row["estimated_burn_kcal"])
        rounded = round_to_10(raw_total)
        row["estimated_burn_kcal"] = str(rounded - allocated)
        allocated = rounded
    adjustment = workout_adjustment(sessions, profile)
    extra = adjustment["extra_surplus_kcal"]
    for row in sessions:
        bonus = int(row["estimated_burn_kcal"]) if adjustment["total_bonus_kcal"] else 0
        if row["workout_type"] != "cardio":
            bonus += extra
            extra = 0
        row["calorie_bonus_kcal"] = str(bonus)


def append_workout(
    day: str,
    time_str: str,
    workout_type: str,
    target_muscles: str,
    exercises: str,
    total_sets: int,
    duration_min: int | None,
    rpe: float | None,
    intensity: str,
    note: str,
    replace_date: bool = False,
    allow_duplicate: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_time(time_str)
    if rpe is not None and not 1 <= rpe <= 10:
        raise ValueError("--rpe 必须在 1–10 之间")
    profile = load_profile()
    rows = read_csv_rows(WORKOUTS_PATH)
    if replace_date:
        rows = [r for r in rows if r["date"] != day]
    resolved_intensity = infer_intensity_from_rpe(rpe, intensity)
    energy = estimate_workout_energy(
        profile, workout_type, resolved_intensity, total_sets, duration_min,
        weight_kg=get_weight_as_of(day, profile),
    )
    row = {
        "date": day,
        "time": time_str,
        "workout_type": workout_type.strip().lower(),
        "intensity": resolved_intensity,
        "target_muscles": sanitize_csv_text(target_muscles),
        "exercises": sanitize_csv_text(exercises),
        "total_sets": str(int(total_sets)),
        "duration_min": str(energy["duration_min"]),
        "duration_source": energy["duration_source"],
        "raw_burn_kcal": str(energy["raw_burn_kcal"]),
        "estimated_rpe": f"{rpe:.1f}" if rpe is not None else "",
        "note": sanitize_csv_text(note),
    }
    fields = ("date", "time", "workout_type", "total_sets", "duration_min", "intensity")
    if not allow_duplicate and any(all(r.get(k) == row[k] for k in fields) for r in rows):
        raise ValueError("训练记录重复，确需追加请使用 --allow-duplicate")
    previous = workout_adjustment([r for r in rows if r["date"] == day], profile)
    rows.append(row)
    rows.sort(key=lambda r: (r.get("date", ""), r.get("time", "")))
    normalize_day(rows, day, profile)
    current = workout_adjustment([r for r in rows if r["date"] == day], profile)
    for key in ("extra_surplus_kcal", "total_bonus_kcal"):
        energy[key] = current[key] - previous[key]
    energy["calorie_bonus_kcal"] = energy.pop("total_bonus_kcal")
    write_csv_rows(WORKOUTS_PATH, WORKOUT_HEADERS, rows)
    return row, energy


def delete_workout_row(row_index_1based: int, day: str | None = None) -> dict[str, Any]:
    rows = read_csv_rows(WORKOUTS_PATH)
    idx = row_index_1based - 1
    if not (0 <= idx < len(rows)):
        raise ValueError(f"行号 {row_index_1based} 不存在（当前共 {len(rows)} 行）")
    day = day or now_beijing().date().isoformat()
    if rows[idx]["date"] != day:
        raise ValueError(f"该行实际日期为 {rows[idx]['date']}，请明确传入对应的 --date")
    removed = rows.pop(idx)
    normalize_day(rows, day, load_profile())
    write_csv_rows(WORKOUTS_PATH, WORKOUT_HEADERS, rows)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="记录训练并按方法B自动计算当日动态碳水/热量加成")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认今天北京时间）")
    parser.add_argument("--time", default="", help="时间 HH:MM（默认当前北京时间）")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--type", dest="workout_type", default="", choices=[""] + WORKOUT_TYPES, help="训练类型")
    parser.add_argument("--intensity", default="", choices=["", "light", "moderate", "hard"], help="强度档位")
    parser.add_argument("--muscles", default="", help="目标肌群，如 背部/二头/肩后束")
    parser.add_argument("--exercises", default="", help="动作与组次明细")
    parser.add_argument("--sets", type=int, default=0, help="有效总组数")
    parser.add_argument("--duration", type=int, default=None, help="训练时长（分钟，可选）")
    parser.add_argument("--rpe", type=float, default=None, help="主观强度 RPE (1-10)")
    parser.add_argument("--note", default="", help="备注")
    parser.add_argument("--replace-date", action="store_true", help="覆盖该日期已有训练记录")
    parser.add_argument("--allow-duplicate", action="store_true", help="确认重复追加训练")
    action.add_argument("--show-date", default="", help="仅查看该日期训练与动态目标汇总")
    action.add_argument("--delete-row", type=int, default=None, help="按 workouts.csv 1-based 行号删除记录")
    parser.add_argument("--include-entries", action="store_true", help="写操作时也在 summary 中返回当日全部饮食明细")
    args = parser.parse_args()

    out: dict[str, Any] = {"ok": True}
    try:
        now_bj = now_beijing()
        day = parse_flexible_date(args.show_date or args.date)
        time_str = validate_time(args.time or now_bj.strftime("%H:%M"))
        if args.replace_date and not args.workout_type:
            raise ValueError("--replace-date 必须配合 --type 使用")
        if args.delete_row is not None:
            out["workout_deleted"] = delete_workout_row(args.delete_row, day)
        elif args.workout_type:
            row, energy = append_workout(
                day=day,
                time_str=time_str,
                workout_type=args.workout_type,
                target_muscles=args.muscles,
                exercises=args.exercises,
                total_sets=args.sets,
                duration_min=args.duration,
                rpe=args.rpe,
                intensity=args.intensity,
                note=args.note,
                replace_date=args.replace_date,
                allow_duplicate=args.allow_duplicate,
            )
            out["workout_added"] = row
            out["energy_breakdown"] = energy
            out["warnings"] = energy["warnings"]
            out["duration_source"] = energy["duration_source"]
        elif not args.show_date:
            raise ValueError("请提供 --type（新增训练）、--show-date 或 --delete-row")

        summary = get_day_summary(day)
        if not args.show_date:
            out["markdown_blocks"] = {"progress_table": render_progress_table(summary)}
        if not args.show_date and not args.include_entries:
            summary.pop("entries", None)
        out["summary"] = summary
    except Exception as exc:
        print(compact_json({"ok": False, "error": str(exc)}), file=sys.stderr)
        sys.exit(1)

    print(compact_json(out))


if __name__ == "__main__":
    main()
