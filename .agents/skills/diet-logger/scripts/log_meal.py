"""Log meals & creatine check-ins, edit rows, and compute exact daily totals/gaps."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from common import (
    MEAL_HEADERS,
    SUPPLEMENTS_HEADERS,
    SUPPLEMENTS_PATH,
    get_effective_targets_for_date,
    load_profile,
    meal_file_for_date,
    now_beijing,
    parse_flexible_date,
    read_csv_rows,
    write_csv_rows,
)


def _f(val: Any) -> float:
    if val in (None, ""):
        return 0.0
    return float(val)


def infer_meal_type(hour: int) -> str:
    if 5 <= hour < 10:
        return "breakfast"
    if 10 <= hour < 15:
        return "lunch"
    if 17 <= hour < 21:
        return "dinner"
    return "snack"


def log_creatine(day: str, grams: float, note: str = "") -> dict[str, Any]:
    rows = read_csv_rows(SUPPLEMENTS_PATH)
    by_date = {r["date"]: r for r in rows if r.get("date")}
    existing = _f(by_date[day].get("creatine_g")) if day in by_date else 0.0
    total = round(existing + grams, 2)
    merged_note = note.strip() or (by_date[day].get("note", "") if day in by_date else "")
    by_date[day] = {"date": day, "creatine_g": f"{total:.1f}", "note": merged_note}
    sorted_rows = [by_date[k] for k in sorted(by_date.keys())]
    write_csv_rows(SUPPLEMENTS_PATH, SUPPLEMENTS_HEADERS, sorted_rows)
    return by_date[day]


def get_day_summary(day: str) -> dict[str, Any]:
    mpath = meal_file_for_date(day)
    all_rows = read_csv_rows(mpath)
    day_rows = []
    for idx, r in enumerate(all_rows):
        if r.get("date") == day:
            item = dict(r)
            item["_row_index"] = idx + 1  # 1-based data row index within monthly CSV
            day_rows.append(item)

    totals = {
        "calories_kcal": round(sum(_f(r.get("calories_kcal")) for r in day_rows), 1),
        "protein_g": round(sum(_f(r.get("protein_g")) for r in day_rows), 1),
        "fat_g": round(sum(_f(r.get("fat_g")) for r in day_rows), 1),
        "carbs_g": round(sum(_f(r.get("carbs_g")) for r in day_rows), 1),
        "fiber_g": round(sum(_f(r.get("fiber_g")) for r in day_rows), 1),
    }

    sup_rows = read_csv_rows(SUPPLEMENTS_PATH)
    creatine_g = 0.0
    for r in sup_rows:
        if r.get("date") == day:
            creatine_g = _f(r.get("creatine_g"))
            break

    profile = load_profile()
    creatine_target = _f(profile.get("goal", {}).get("creatine_daily_target_g", 5))

    now_bj = now_beijing()
    evening_creatine_reminder = (
        day == now_bj.strftime("%Y-%m-%d")
        and now_bj.hour >= 18
        and creatine_g < creatine_target
    )

    eff_info = get_effective_targets_for_date(day, profile)
    eff_targets = eff_info.get("effective_targets")

    progress = None
    if eff_info["initialized"] and eff_targets:
        progress = {
            "target_calories_kcal": eff_targets["calories_kcal"],
            "remaining_calories_kcal": round(eff_targets["calories_kcal"] - totals["calories_kcal"], 1),
            "target_protein_g": eff_targets["protein_g"],
            "remaining_protein_g": round(eff_targets["protein_g"] - totals["protein_g"], 1),
            "target_fat_g": eff_targets["fat_g"],
            "remaining_fat_g": round(eff_targets["fat_g"] - totals["fat_g"], 1),
            "target_carbs_g": eff_targets["carbs_g"],
            "remaining_carbs_g": round(eff_targets["carbs_g"] - totals["carbs_g"], 1),
        }

    return {
        "date": day,
        "meal_file": str(mpath.relative_to(mpath.parents[2])).replace("\\", "/"),
        "target_mode": eff_info["mode"],
        "day_type": eff_info["day_type"],
        "workouts": eff_info["workouts"],
        "base_targets": eff_info["base_targets"],
        "workout_adjustment": eff_info["workout_adjustment"],
        "entry_count": len(day_rows),
        "entries": day_rows,
        "daily_totals": totals,
        "target_progress": progress,
        "targets_initialized": eff_info["initialized"],
        "creatine_logged_g": creatine_g,
        "creatine_target_g": creatine_target,
        "creatine_done": creatine_g >= creatine_target,
        "evening_creatine_reminder": evening_creatine_reminder,
    }


def append_items(
    day: str,
    time_str: str,
    meal_type: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    mpath = meal_file_for_date(day)
    rows = read_csv_rows(mpath)
    added: list[dict[str, Any]] = []

    for item in items:
        grams = _f(item.get("grams"))
        if grams <= 0:
            raise ValueError(f"食物 {item.get('food_name')} 的克重必须 > 0")
        ratio = grams / 100.0
        if "calories_kcal" in item and "kcal_100g" not in item:
            kcal = round(_f(item["calories_kcal"]), 1)
            protein = round(_f(item.get("protein_g")), 1)
            fat = round(_f(item.get("fat_g")), 1)
            carbs = round(_f(item.get("carbs_g")), 1)
            fiber = round(_f(item.get("fiber_g")), 1)
        else:
            kcal = round(_f(item.get("kcal_100g")) * ratio, 1)
            protein = round(_f(item.get("protein_100g")) * ratio, 1)
            fat = round(_f(item.get("fat_100g")) * ratio, 1)
            carbs = round(_f(item.get("carbs_100g")) * ratio, 1)
            fiber = round(_f(item.get("fiber_100g")) * ratio, 1)

        row = {
            "date": day,
            "time": time_str,
            "meal_type": item.get("meal_type") or meal_type,
            "food_name": str(item["food_name"]).strip(),
            "grams": f"{grams:.1f}",
            "calories_kcal": f"{kcal:.1f}",
            "protein_g": f"{protein:.1f}",
            "fat_g": f"{fat:.1f}",
            "carbs_g": f"{carbs:.1f}",
            "fiber_g": f"{fiber:.1f}",
            "source_tier": str(item.get("source_tier", "tier2_cfcd")).strip(),
            "note": str(item.get("note", "")).strip(),
        }
        rows.append(row)
        added.append(row)

    write_csv_rows(mpath, MEAL_HEADERS, rows)
    return added


def update_row(day: str, row_index_1based: int, new_grams: float, note: str | None) -> dict[str, Any]:
    mpath = meal_file_for_date(day)
    rows = read_csv_rows(mpath)
    idx = row_index_1based - 1
    if not (0 <= idx < len(rows)):
        raise ValueError(f"行号 {row_index_1based} 不存在（当前共 {len(rows)} 行）")
    r = rows[idx]
    old_grams = _f(r.get("grams"))
    if old_grams <= 0 or new_grams <= 0:
        raise ValueError("原克重和新克重必须 > 0")
    scale = new_grams / old_grams
    r["grams"] = f"{new_grams:.1f}"
    for k in ("calories_kcal", "protein_g", "fat_g", "carbs_g", "fiber_g"):
        r[k] = f"{round(_f(r.get(k)) * scale, 1):.1f}"
    if note is not None:
        r["note"] = note.strip()
    write_csv_rows(mpath, MEAL_HEADERS, rows)
    return r


def delete_row(day: str, row_index_1based: int) -> dict[str, Any]:
    mpath = meal_file_for_date(day)
    rows = read_csv_rows(mpath)
    idx = row_index_1based - 1
    if not (0 <= idx < len(rows)):
        raise ValueError(f"行号 {row_index_1based} 不存在（当前共 {len(rows)} 行）")
    removed = rows.pop(idx)
    write_csv_rows(mpath, MEAL_HEADERS, rows)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="记录饮食与肌酸并计算当日精确汇总")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认今天北京时间）")
    parser.add_argument("--time", default="", help="时间 HH:MM（默认当前北京时间）")
    parser.add_argument("--meal-type", default="", choices=["", "breakfast", "lunch", "dinner", "snack"])
    parser.add_argument("--items-json", default="", help="JSON 数组，每项含 food_name/grams/kcal_100g 等")
    parser.add_argument("--creatine", type=float, default=None, help="打卡肌酸克数，如 5")
    parser.add_argument("--note", default="", help="肌酸或修正备注")
    parser.add_argument("--show-date", default="", help="仅查看某日记录和汇总")
    parser.add_argument("--update-row", type=int, default=None, help="按月表 1-based 行号按比例修正克重")
    parser.add_argument("--grams", type=float, default=None, help="配合 --update-row 使用的新克重")
    parser.add_argument("--delete-row", type=int, default=None, help="按月表 1-based 行号删除记录")
    args = parser.parse_args()

    now_bj = now_beijing()
    day = parse_flexible_date(args.show_date or args.date)
    time_str = args.time.strip() or now_bj.strftime("%H:%M")
    meal_type = args.meal_type or infer_meal_type(now_bj.hour)

    out: dict[str, Any] = {"ok": True}
    try:
        if args.items_json:
            items = json.loads(args.items_json)
            if not isinstance(items, list) or not items:
                raise ValueError("--items-json 必须是非空 JSON 数组")
            added = append_items(day, time_str, meal_type, items)
            out["meal_added"] = added
            out["meal_subtotal"] = {
                "calories_kcal": round(sum(_f(r["calories_kcal"]) for r in added), 1),
                "protein_g": round(sum(_f(r["protein_g"]) for r in added), 1),
                "fat_g": round(sum(_f(r["fat_g"]) for r in added), 1),
                "carbs_g": round(sum(_f(r["carbs_g"]) for r in added), 1),
                "fiber_g": round(sum(_f(r["fiber_g"]) for r in added), 1),
            }

        if args.creatine is not None:
            if args.creatine <= 0:
                raise ValueError("--creatine 必须 > 0")
            out["creatine_updated"] = log_creatine(day, args.creatine, args.note)

        if args.update_row is not None:
            if args.grams is None:
                raise ValueError("--update-row 需要配合 --grams")
            out["row_updated"] = update_row(day, args.update_row, args.grams, args.note or None)

        if args.delete_row is not None:
            out["row_deleted"] = delete_row(day, args.delete_row)

        out["summary"] = get_day_summary(day)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
