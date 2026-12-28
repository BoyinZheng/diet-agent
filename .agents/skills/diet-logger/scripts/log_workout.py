"""Log workout sessions into data/workouts.csv and compute Method B dynamic calorie/carb bonus."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from common import (
    WORKOUT_HEADERS,
    WORKOUTS_PATH,
    estimate_workout_energy,
    infer_intensity_from_rpe,
    load_profile,
    now_beijing,
    parse_flexible_date,
    read_csv_rows,
    write_csv_rows,
)
from log_meal import get_day_summary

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


def _has_existing_strength_bonus(rows: list[dict[str, str]], day: str) -> bool:
    for r in rows:
        if r.get("date", "").strip() != day:
            continue
        wt = r.get("workout_type", "").strip().lower()
        if wt != "cardio":
            try:
                burn = int(round(float(r.get("estimated_burn_kcal") or 0)))
                bonus = int(round(float(r.get("calorie_bonus_kcal") or 0)))
                if bonus > burn:
                    return True
            except ValueError:
                pass
    return False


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
) -> tuple[dict[str, Any], dict[str, int]]:
    profile = load_profile()
    rows = read_csv_rows(WORKOUTS_PATH)
    if replace_date:
        rows = [r for r in rows if r.get("date", "").strip() != day]

    resolved_intensity = infer_intensity_from_rpe(rpe, intensity)
    has_strength_bonus = _has_existing_strength_bonus(rows, day)
    energy = estimate_workout_energy(
        profile=profile,
        workout_type=workout_type,
        intensity=resolved_intensity,
        total_sets=total_sets,
        duration_min=duration_min,
        has_existing_strength_bonus_today=has_strength_bonus,
    )

    row = {
        "date": day,
        "time": time_str,
        "workout_type": workout_type.strip().lower(),
        "intensity": resolved_intensity,
        "target_muscles": target_muscles.strip(),
        "exercises": exercises.strip(),
        "total_sets": str(int(total_sets)),
        "duration_min": str(energy["duration_min"]),
        "estimated_rpe": f"{rpe:.1f}" if rpe is not None else "",
        "estimated_burn_kcal": str(energy["estimated_burn_kcal"]),
        "calorie_bonus_kcal": str(energy["calorie_bonus_kcal"]),
        "note": note.strip(),
    }
    rows.append(row)
    rows.sort(key=lambda r: (r.get("date", ""), r.get("time", "")))
    write_csv_rows(WORKOUTS_PATH, WORKOUT_HEADERS, rows)
    return row, energy


def delete_workout_row(row_index_1based: int) -> dict[str, Any]:
    rows = read_csv_rows(WORKOUTS_PATH)
    idx = row_index_1based - 1
    if not (0 <= idx < len(rows)):
        raise ValueError(f"行号 {row_index_1based} 不存在（当前共 {len(rows)} 行）")
    removed = rows.pop(idx)
    write_csv_rows(WORKOUTS_PATH, WORKOUT_HEADERS, rows)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="记录训练并按方法B自动计算当日动态碳水/热量加成")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认今天北京时间）")
    parser.add_argument("--time", default="", help="时间 HH:MM（默认当前北京时间）")
    parser.add_argument("--type", dest="workout_type", default="", choices=[""] + WORKOUT_TYPES, help="训练类型")
    parser.add_argument("--intensity", default="", choices=["", "light", "moderate", "hard"], help="强度档位")
    parser.add_argument("--muscles", default="", help="目标肌群，如 背部/二头/肩后束")
    parser.add_argument("--exercises", default="", help="动作与组次明细")
    parser.add_argument("--sets", type=int, default=0, help="有效总组数")
    parser.add_argument("--duration", type=int, default=None, help="训练时长（分钟，可选）")
    parser.add_argument("--rpe", type=float, default=None, help="主观强度 RPE (1-10)")
    parser.add_argument("--note", default="", help="备注")
    parser.add_argument("--replace-date", action="store_true", help="覆盖该日期已有训练记录")
    parser.add_argument("--show-date", default="", help="仅查看该日期训练与动态目标汇总")
    parser.add_argument("--delete-row", type=int, default=None, help="按 workouts.csv 1-based 行号删除记录")
    args = parser.parse_args()

    now_bj = now_beijing()
    day = parse_flexible_date(args.show_date or args.date)
    time_str = args.time.strip() or now_bj.strftime("%H:%M")

    out: dict[str, Any] = {"ok": True}
    try:
        if args.delete_row is not None:
            out["workout_deleted"] = delete_workout_row(args.delete_row)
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
            )
            out["workout_added"] = row
            out["energy_breakdown"] = energy
        elif not args.show_date:
            raise ValueError("请提供 --type（新增训练）、--show-date 或 --delete-row")

        out["summary"] = get_day_summary(day)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
