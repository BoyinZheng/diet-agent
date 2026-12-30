"""Log meals & creatine check-ins, edit rows, and compute exact daily totals/gaps."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from common import (
    MEAL_HEADERS,
    SUPPLEMENTS_HEADERS,
    SUPPLEMENTS_PATH,
    compact_json,
    get_effective_targets_for_date,
    load_profile,
    meal_file_for_date,
    now_beijing,
    parse_flexible_date,
    read_csv_rows,
    rollback_on_error,
    sanitize_csv_text,
    valid_number,
    validate_time,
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


MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
MEAL_LABELS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐"}
SOURCES = ("tier1_personal", "tier2_cfcd", "tier3_web", "tier3_web_ref", "tier3_web_official", "estimated")
PER_100 = ("kcal_100g", "protein_100g", "fat_100g", "carbs_100g", "fiber_100g")
TOTALS = ("calories_kcal", "protein_g", "fat_g", "carbs_g", "fiber_g")
REDUNDANT_NAME_TAG_RE = re.compile(r"[（(](?:熟重|熟可食部|熟重折算|熟折算|熟米饭|去骨熟重|去壳熟肉|代表值)[）)]")


def _clean_display_name(name: str) -> str:
    cleaned = REDUNDANT_NAME_TAG_RE.sub("", name).strip()
    return cleaned or name


def _format_gap(remaining: float) -> str:
    if remaining < 0:
        return f"超 {abs(remaining):.1f}"
    if remaining == 0:
        return "已达标"
    return f"{remaining:.1f}"


def render_progress_table(summary: dict[str, Any]) -> str:
    totals = summary["daily_totals"]
    progress = summary.get("target_progress")
    adj = summary.get("workout_adjustment") or {}
    if summary.get("day_type") == "training" and adj.get("total_bonus_kcal", 0) > 0:
        heading = f"### 📊 今日进度（训练日 +{adj['total_bonus_kcal']} kcal）"
    elif summary.get("day_type") == "training":
        heading = "### 📊 今日进度（训练日）"
    else:
        heading = "### 📊 今日进度（休息日基底）"

    c_logged = float(summary.get("creatine_logged_g") or 0.0)
    c_target = float(summary.get("creatine_target_g") or 5.0)
    if c_logged >= c_target:
        c_gap = "已达标"
    elif c_logged > 0:
        c_gap = f"{c_target - c_logged:.1f}"
    else:
        c_gap = "未打卡"

    lines = [heading, "| 指标 | 今日累计 | 缺口 |", "| :--- | ---: | ---: |"]
    specs = [
        ("热量 kcal", "calories_kcal"),
        ("蛋白 g", "protein_g"),
        ("脂肪 g", "fat_g"),
        ("碳水 g", "carbs_g"),
        ("纤维 g", "fiber_g"),
    ]
    for label, key in specs:
        val = float(totals.get(key) or 0.0)
        if progress and f"target_{key}" in progress:
            tgt = progress[f"target_{key}"]
            rem = float(progress[f"remaining_{key}"])
            lines.append(f"| {label} | {val:.1f} / {tgt} | {_format_gap(rem)} |")
        else:
            lines.append(f"| {label} | {val:.1f} | 未初始化 |")
    lines.append(f"| 肌酸 g | {c_logged:.1f} / {c_target:.1f} | {c_gap} |")
    return "\n".join(lines)


def render_meal_markdown(
    meal_type: str,
    added: list[dict[str, str]] | None,
    subtotal: dict[str, float] | None,
    summary: dict[str, Any],
) -> dict[str, str]:
    blocks: dict[str, str] = {"progress_table": render_progress_table(summary)}
    if added and subtotal:
        label = MEAL_LABELS.get(meal_type, meal_type)
        blocks["meal_header"] = (
            f"### 🍱 本餐总览（{label}）\n"
            f"> **{subtotal['calories_kcal']:.1f} kcal**\n>\n"
            f"> 蛋 {subtotal['protein_g']:.1f}g · 脂 {subtotal['fat_g']:.1f}g · "
            f"碳 {subtotal['carbs_g']:.1f}g · 纤 {subtotal['fiber_g']:.1f}g"
        )
        sorted_items = sorted(added, key=lambda r: float(r["calories_kcal"]), reverse=True)
        item_lines = [f"<details>\n<summary>🥢 查看本餐拆解（{len(sorted_items)} 项）</summary>\n"]
        for r in sorted_items:
            grams = float(r["grams"])
            grams_str = f"{grams:.0f}g" if grams.is_integer() else f"{grams:.1f}g"
            disp = _clean_display_name(r["food_name"])
            item_lines.append(
                f"- **{disp}** {grams_str} · **{float(r['calories_kcal']):.1f} kcal**\n"
                f"  - 蛋 {float(r['protein_g']):.1f}g · 脂 {float(r['fat_g']):.1f}g · "
                f"碳 {float(r['carbs_g']):.1f}g · 纤 {float(r['fiber_g']):.1f}g"
            )
        item_lines.append("\n</details>")
        blocks["breakdown_details"] = "\n".join(item_lines)
    return blocks


def prepare_creatine(day: str, grams: float, note: str, *, replace: bool, allow_duplicate: bool):
    grams = valid_number(grams, "肌酸克数", positive=not replace)
    by_date = {r["date"]: r for r in read_csv_rows(SUPPLEMENTS_PATH) if r.get("date")}
    prev = by_date.get(day, {})
    existing = _f(prev.get("creatine_g"))
    target = float(load_profile()["goal"].get("creatine_daily_target_g", 5))
    if not replace and not allow_duplicate and existing >= target and grams == target:
        raise ValueError("肌酸已达目标且再次追加标准剂量，请使用 --set-creatine 修正总量或 --allow-duplicate 确认追加")
    total = grams if replace else valid_number(existing + grams, "肌酸总量")
    row = {"date": day, "creatine_g": f"{total:.1f}",
           "note": sanitize_csv_text(note) or sanitize_csv_text(prev.get("note", ""))}
    by_date[day] = row
    return row, [by_date[d] for d in sorted(by_date)]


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

    eff_info = get_effective_targets_for_date(day, profile, consumed_fiber_g=totals["fiber_g"])
    eff_targets = eff_info.get("effective_targets")

    progress = None
    if eff_targets:
        progress = {}
        for key in TOTALS:
            progress[f"target_{key}"] = eff_targets[key]
            progress[f"remaining_{key}"] = round(eff_targets[key] - totals[key], 1)

    return {
        "date": day,
        "meal_file": str(mpath.relative_to(mpath.parents[2])).replace("\\", "/"),
        "target_mode": eff_info["mode"],
        "target_effective_from": eff_info["target_effective_from"],
        "is_before_target_effective_date": eff_info["is_before_target_effective_date"],
        "target_warning": eff_info.get("target_warning"),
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


def meal_row(day: str, time_str: str, meal_type: str, item: dict) -> dict[str, str]:
    if not isinstance(item, dict) or not isinstance(item.get("food_name"), str):
        raise ValueError("每条餐食都需要 food_name")
    name = sanitize_csv_text(item["food_name"])
    if not name:
        raise ValueError("food_name 不能为空")
    grams = valid_number(item.get("grams"), "grams", positive=True)
    source = item.get("source_tier") or item.get("tier")
    if source not in SOURCES:
        raise ValueError(f"source_tier 必须是 {', '.join(SOURCES)} 之一")
    kind = item.get("meal_type") or meal_type
    if kind not in MEAL_TYPES:
        raise ValueError(f"无效餐次 {kind}")
    keys = PER_100[:-1] if any(k in item for k in PER_100[:-1]) else TOTALS[:-1]
    missing = [k for k in keys if k not in item]
    if missing:
        raise ValueError(f"{name} 缺少营养值 {', '.join(missing)}")
    other_group = TOTALS[:-1] if keys == PER_100[:-1] else PER_100[:-1]
    if any(k in item for k in other_group):
        raise ValueError("请使用同一组每 100g 营养值或整份营养值")
    per_100 = keys == PER_100[:-1]
    ratio = grams / 100 if per_100 else 1.0
    row = {
        "date": day, "time": time_str, "meal_type": kind, "food_name": name,
        "grams": f"{grams:.1f}", "source_tier": source, "note": sanitize_csv_text(item.get("note")),
    }
    if float(row["grams"]) == 0:
        raise ValueError("克重保留一位小数后必须大于 0")
    for key, field in zip(keys, TOTALS[:-1]):
        amount = valid_number(item[key], key) * ratio
        row[field] = f"{valid_number(amount, field):.1f}"
    if "fiber_100g" in item and "fiber_g" in item:
        raise ValueError("膳食纤维请只提供 fiber_100g 或 fiber_g 其中一项")
    if "fiber_100g" in item:
        fiber = valid_number(item["fiber_100g"], "fiber_100g") * grams / 100
    else:
        fiber = valid_number(item.get("fiber_g", 0), "fiber_g")
    row["fiber_g"] = f"{valid_number(fiber, 'fiber_g'):.1f}"
    return row


def append_items(rows: list[dict], day: str, time_str: str, meal_type: str,
                 items: list[dict], allow_duplicate: bool = False) -> list[dict]:
    if not isinstance(items, list) or not items:
        raise ValueError("--items-json 必须是非空 JSON 数组")
    added = []
    fields = ("date", "time", "meal_type", "food_name")
    for item in items:
        row = meal_row(day, time_str, meal_type, item)
        if not allow_duplicate and any(
            all(r[k] == row[k] for k in fields) and float(r["grams"]) == float(row["grams"])
            for r in rows if r["date"] == day
        ):
            raise ValueError(f"{row['food_name']} 记录重复，确需追加请使用 --allow-duplicate")
        rows.append(row)
        added.append(row)
    return added


def edit_row(rows: list[dict], day: str, number: int, grams: float | None, note: str) -> dict:
    if not 1 <= number <= len(rows):
        raise ValueError(f"行号 {number} 不存在（当前共 {len(rows)} 行）")
    row = rows[number - 1]
    if row["date"] != day:
        raise ValueError(f"该行实际日期为 {row['date']}，请明确传入对应的 --date")
    if grams is None:
        return rows.pop(number - 1)
    grams = valid_number(grams, "--grams", positive=True)
    scale = grams / valid_number(row["grams"], "原克重", positive=True)
    row["grams"] = f"{grams:.1f}"
    if float(row["grams"]) == 0:
        raise ValueError("克重保留一位小数后必须大于 0")
    for key in TOTALS:
        row[key] = f"{valid_number(_f(row.get(key)) * scale, key):.1f}"
    row["note"] = sanitize_csv_text(note) if note else sanitize_csv_text(row.get("note", ""))
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="记录饮食与肌酸并计算当日精确汇总")
    parser.add_argument("--date", default="", help="日期 YYYY-MM-DD（默认今天北京时间）")
    parser.add_argument("--time", default="", help="时间 HH:MM（默认当前北京时间）")
    parser.add_argument("--meal-type", default="", choices=["", *MEAL_TYPES])
    meal = parser.add_mutually_exclusive_group()
    meal.add_argument("--items-json", help="JSON 数组，每项含 food_name/grams/kcal_100g 等")
    creatine = parser.add_mutually_exclusive_group()
    creatine.add_argument("--set-creatine", type=float, help="修正当日肌酸总克数，可为 0")
    parser.add_argument("--allow-duplicate", action="store_true", help="确认重复追加")
    creatine.add_argument("--creatine", type=float, default=None, help="打卡肌酸克数，如 5")
    parser.add_argument("--note", default="", help="肌酸或修正备注")
    meal.add_argument("--show-date", help="仅查看某日记录和汇总")
    meal.add_argument("--update-row", type=int, default=None, help="按月表 1-based 行号按比例修正克重")
    parser.add_argument("--grams", type=float, default=None, help="配合 --update-row 使用的新克重")
    meal.add_argument("--delete-row", type=int, default=None, help="按月表 1-based 行号删除记录")
    parser.add_argument("--include-entries", action="store_true", help="写操作时也在 summary 中返回当日全部历史明细")
    args = parser.parse_args()

    out: dict[str, Any] = {"ok": True}
    try:
        now_bj = now_beijing()
        day = parse_flexible_date(args.show_date or args.date)
        time_str = validate_time(args.time or now_bj.strftime("%H:%M"))
        meal_type = args.meal_type or infer_meal_type(int(time_str[:2]))
        replace = args.set_creatine is not None
        dose = args.set_creatine if replace else args.creatine
        if args.show_date is not None and dose is not None:
            raise ValueError("--show-date 仅供查看，不能同时打卡肌酸")
        if (args.update_row is None) != (args.grams is None):
            raise ValueError("--update-row 与 --grams 必须配合使用")
        path = meal_file_for_date(day)
        rows = read_csv_rows(path)
        if args.items_json is not None:
            added = append_items(rows, day, time_str, meal_type, json.loads(args.items_json), args.allow_duplicate)
            out["meal_added"] = added
            out["meal_subtotal"] = {k: round(sum(float(r[k]) for r in added), 1) for k in TOTALS}
        if args.update_row is not None:
            out["row_updated"] = edit_row(rows, day, args.update_row, args.grams, args.note)
        if args.delete_row is not None:
            out["row_deleted"] = edit_row(rows, day, args.delete_row, None, "")
        changed = any(v is not None for v in (args.items_json, args.update_row, args.delete_row))
        if dose is not None:
            out["creatine_updated"], supplements = prepare_creatine(
                day, dose, args.note, replace=replace, allow_duplicate=args.allow_duplicate,
            )
        if changed:
            with rollback_on_error(path):
                write_csv_rows(path, MEAL_HEADERS, rows)
                if dose is not None:
                    write_csv_rows(SUPPLEMENTS_PATH, SUPPLEMENTS_HEADERS, supplements)
        elif dose is not None:
            write_csv_rows(SUPPLEMENTS_PATH, SUPPLEMENTS_HEADERS, supplements)
        summary = get_day_summary(day)
        if args.show_date is None:
            out["markdown_blocks"] = render_meal_markdown(
                meal_type, out.get("meal_added"), out.get("meal_subtotal"), summary
            )
        if args.show_date is None and not args.include_entries:
            summary.pop("entries", None)
        out["summary"] = summary
    except Exception as exc:
        print(compact_json({"ok": False, "error": str(exc)}), file=sys.stderr)
        sys.exit(1)

    print(compact_json(out))


if __name__ == "__main__":
    main()
