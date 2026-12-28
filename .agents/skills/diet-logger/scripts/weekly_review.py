"""Review observed trends. Only --apply-suggested writes a confirmed recommendation."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import date, timedelta
from statistics import fmean, linear_regression

from common import (
    BODY_METRICS_PATH, MEALS_DIR, SUPPLEMENTS_PATH, WORKOUTS_PATH,
    compute_baseline_targets, compute_macro_targets, get_effective_targets_for_date,
    load_profile, now_beijing, read_csv_rows, round_half_up, save_profile,
    target_mode, today_beijing_str, workout_adjustment,
)

NUTRIENTS = ("calories_kcal", "protein_g", "fat_g", "carbs_g", "fiber_g")


def optional_number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def window_avg(records, end_day: date, days: int):
    start = end_day - timedelta(days=days - 1)
    values = [v for d, v in records if start <= d <= end_day]
    return (round(fmean(values), 2) if values else None), len(values)


def weight_trend(weights, ref_day):
    # Split the actual observation span so 14 days of records can qualify immediately.
    start = ref_day - timedelta(days=20)
    points = [(d, kg) for d, kg in weights if start <= d <= ref_day]
    span = (points[-1][0] - points[0][0]).days + 1 if points else 0
    first_count = sum((d - points[0][0]).days < span / 2 for d, _ in points)
    trend = {
        "span_days": span, "window_records": len(points),
        "first_half_records": first_count, "second_half_records": len(points) - first_count,
        "weekly_change_kg": None, "weekly_change_pct": None,
    }
    if span >= 14 and min(first_count, len(points) - first_count) >= 3:
        offsets = [(d - points[0][0]).days for d, _ in points]
        slope, baseline = linear_regression(offsets, [kg for _, kg in points])
        trend["weekly_change_kg"] = round(slope * 7, 6)
        trend["weekly_change_pct"] = round(slope * 700 / baseline, 6)
    return trend


def diet_window(end_day: date, profile: dict, workouts: dict) -> dict:
    start = (end_day - timedelta(days=6)).isoformat()
    end = end_day.isoformat()
    meals = defaultdict(list)
    for path in sorted(MEALS_DIR.glob("*.csv")):
        if not start[:7] <= path.stem <= end[:7]:
            continue
        for row in read_csv_rows(path):
            day = row.get("date", "")
            if start <= day <= end and (optional_number(row.get("calories_kcal")) or 0) > 0:
                meals[day].append(row)

    complete = []
    excluded = []
    paired = []
    for day, rows in sorted(meals.items()):
        totals = {k: sum(optional_number(r.get(k)) or 0 for r in rows) for k in NUTRIENTS}
        info = get_effective_targets_for_date(day, profile, workouts=workouts.get(day, []),
                                              consumed_fiber_g=totals["fiber_g"])
        target = (info["effective_targets"] or {}).get("calories_kcal")
        types = {r["meal_type"] for r in rows if r.get("meal_type")}
        if len(types) < 2 and not (len(rows) >= 3 and target and totals["calories_kcal"] >= target / 2):
            excluded.append(day)
            continue
        complete.append(totals)
        if target:
            paired.append((totals["calories_kcal"], target, info["workout_adjustment"]["estimated_burn_kcal"]))

    report = {
        "start_date": start, "end_date": end,
        "logged_days": len(meals), "complete_logged_days": len(complete),
        "excluded_incomplete_days": len(excluded), "excluded_dates": excluded,
        "comparable_days": len(paired),
        "avg_effective_target_kcal": None, "avg_intake_kcal": None,
        "avg_adherence_delta_kcal": None, "avg_training_burn_kcal": None,
    }
    if complete:
        report.update({k: round(fmean(r[k] for r in complete), 1) for k in NUTRIENTS})
    if paired:
        report.update(
            avg_intake_kcal=round(fmean(x[0] for x in paired), 1),
            avg_effective_target_kcal=round(fmean(x[1] for x in paired), 1),
            avg_adherence_delta_kcal=round(fmean(x[0] - x[1] for x in paired), 1),
            avg_training_burn_kcal=round(fmean(x[2] for x in paired), 2),
        )
    return report


def classify_gain(pct: float, goal: dict) -> str:
    low = float(goal.get("weekly_gain_pct_min", 0.2))
    high = float(goal.get("weekly_gain_pct_max", 0.35))
    buffer = float(goal.get("gain_tolerance_pct", 0.10))
    if pct < round(low - buffer, 6):
        return "too_slow"
    if pct < low:
        return "slightly_slow"
    if pct <= high:
        return "on_track"
    if pct <= round(high + 0.15, 6):
        return "slightly_fast"
    return "too_fast"


def recommendation(status, reason, delta=0, suggested=None):
    return {"status": status, "reason": reason, "delta_kcal": delta, "suggested_targets": suggested}


def advise(profile, ref_day, weights, trend, diet, first_creatine):
    goal = profile["goal"]
    targets = profile.get("targets", {})
    if goal.get("phase", "bulk").lower() != "bulk":
        return recommendation("manual_review_required", "当前阶段请人工评估体重趋势及摄入目标。")
    if not weights:
        return recommendation("insufficient_data", "复盘日期前尚无有效体重记录。")
    if not targets.get("initialized"):
        measured, weight = weights[-1]
        proposed = compute_baseline_targets(profile, weight, trend["latest_record_body_fat_pct"], measured.isoformat())
        return recommendation("needs_baseline_init", "建议按最新一次称重初始化基底。", suggested=proposed)

    last = targets.get("last_review_applied_ref_date") or profile.get("last_review_applied_ref_date")
    if last:
        applied = date.fromisoformat(last)
        fresh = [d for d, _ in weights if d > applied]
        if (ref_day - applied).days < 7 or len(fresh) < 3:
            return recommendation("already_applied_recently", "距上次应用复盘不足 7 天或新增称重不足 3 次，暂不重复调参。")
    pct = trend["weekly_change_pct"]
    if pct is None:
        return recommendation("collecting_baseline_14d", "最近 21 天内需覆盖至少 14 天，前后半段各至少 3 次有效称重。")

    status = classify_gain(pct, goal)
    prefix = f"体重趋势 {pct:+.2f}%/周，"
    delta = 0
    if status in ("too_fast", "too_slow"):
        if status == "too_fast" and first_creatine and (ref_day - first_creatine).days <= 21:
            return recommendation("creatine_water_retention_watch", prefix + "首次肌酸记录距今不超过 21 天，可能受储水影响，继续观察。")
        if diet["comparable_days"] < 4:
            return recommendation("insufficient_diet_logs", prefix + "请先连续完整记录饮食，至少需要 4 个可与当前目标比较的完整日。")
        gap = diet["avg_adherence_delta_kcal"]
        if status == "too_slow" and gap <= -150:
            return recommendation("under_eating_target", prefix + f"日均低于目标 {-gap:.1f} kcal，先把当前目标吃够。")
        if status == "too_fast" and gap >= 150:
            return recommendation("over_eating_target", prefix + f"日均超出目标 {gap:.1f} kcal，先按当前目标执行。")
        delta = 150 if status == "too_slow" else -150
        label = "基底热量" if target_mode(profile) == "method_b_dynamic" else "日热量"
        reason = f"建议{'上调' if delta > 0 else '下调'}{label} 150 kcal。"
    else:
        reason = {
            "slightly_slow": "略低于目标下限，继续观察。",
            "on_track": "处于增肌理想区间，维持当前热量。",
            "slightly_fast": "略高于目标上限，继续观察。",
        }[status]

    weight = trend["current_7d_avg_weight_kg"] or weights[-1][1]
    kcal = int(targets["calories_kcal"]) + delta
    macros = compute_macro_targets(kcal, weight, goal)
    if not delta:
        if all(abs(macros[k] - targets[k]) < 3 for k in ("protein_g", "fat_g")):
            return recommendation(status, prefix + reason)
        status = "macro_reanchor_suggested"
        reason += "建议保持热量，按近期体重更新宏量分配。"
    proposed = dict(targets, **macros, calories_kcal=kcal, baseline_weight_kg=round(weight, 2),
                    baseline_date=ref_day.isoformat(), updated_at=today_beijing_str(),
                    note=f"周复盘按近期 {weight:.2f} kg 分配宏量，{reason}")
    return recommendation(status, prefix + reason, delta, proposed)


def analyze(ref_date_str: str | None = None, include_today: bool = False) -> dict:
    profile = load_profile()
    goal = profile["goal"]
    targets = profile.get("targets", {})
    today = date.fromisoformat(today_beijing_str())
    cutoff = date.fromisoformat(ref_date_str) if ref_date_str else today
    body = {}
    for row in read_csv_rows(BODY_METRICS_PATH):
        if not row.get("date") or row["date"] > cutoff.isoformat():
            continue
        weight = optional_number(row.get("weight_kg"))
        if weight is None or not 30 <= weight <= 250:
            continue
        bf = optional_number(row.get("body_fat_pct"))
        body[date.fromisoformat(row["date"])] = (weight, bf if bf and 3 <= bf <= 60 else None)
    weights = [(d, body[d][0]) for d in sorted(body)]
    fats = [(d, body[d][1]) for d, _ in weights if body[d][1] is not None]
    latest = weights[-1][0] if weights else None
    ref_day = cutoff if ref_date_str or not latest else latest
    end_day = min(ref_day, today if include_today else today - timedelta(days=1))
    first_day = (end_day - timedelta(days=6)).isoformat()
    workouts = defaultdict(list)
    for row in read_csv_rows(WORKOUTS_PATH):
        if first_day <= row.get("date", "") <= end_day.isoformat():
            workouts[row["date"]].append(row)
    sessions = [workout_adjustment(rows, profile) for rows in workouts.values()]
    workouts_7d = {
        "session_count": sum(x["workout_count"] for x in sessions), "training_days": len(sessions),
        "total_sets": sum(x["total_sets"] for x in sessions),
        "total_estimated_burn_kcal": sum(x["estimated_burn_kcal"] for x in sessions),
        "total_bonus_kcal": sum(x["total_bonus_kcal"] for x in sessions),
    }
    diet = diet_window(end_day, profile, workouts)
    supplements = {
        date.fromisoformat(r["date"]): optional_number(r.get("creatine_g")) or 0
        for r in read_csv_rows(SUPPLEMENTS_PATH) if r.get("date") and r["date"] <= ref_day.isoformat()
    }
    first_creatine = min((d for d, dose in supplements.items() if dose > 0), default=None)
    creatine_days = sum(1 for d, dose in supplements.items() if (ref_day - d).days < 7
                        and dose >= float(goal.get("creatine_daily_target_g", 5)))

    trend = weight_trend(weights, ref_day)
    curr_bf, n_current = window_avg(fats, ref_day, 14)
    prev_bf, n_previous = window_avg(fats, ref_day - timedelta(days=14), 14)
    bf_change = round(curr_bf - prev_bf, 2) if min(n_current, n_previous) >= 2 else None
    observed = observed_rest = None
    if trend["weekly_change_kg"] is not None and diet["comparable_days"] >= 4:
        estimate = diet["avg_intake_kcal"] - trend["weekly_change_kg"] * 7700 / 7
        observed = round_half_up(estimate)
        if target_mode(profile) == "method_b_dynamic":
            observed_rest = round_half_up(estimate - diet["avg_training_burn_kcal"])
    trend.update(
        total_records=len(weights), latest_date=latest.isoformat() if latest else None,
        latest_weight_kg=body[latest][0] if latest else None,
        latest_record_body_fat_pct=body[latest][1] if latest else None,
        latest_body_fat_pct=fats[-1][1] if fats else None,
        latest_body_fat_date=fats[-1][0].isoformat() if fats else None,
        current_7d_avg_weight_kg=window_avg(weights, ref_day, 7)[0],
        previous_7d_avg_weight_kg=window_avg(weights, ref_day - timedelta(days=7), 7)[0],
        current_14d_avg_body_fat_pct=curr_bf, previous_14d_avg_body_fat_pct=prev_bf,
        body_fat_14d_change_pct_pt=bf_change,
        estimated_rest_tdee_kcal=targets.get("estimated_rest_tdee_kcal"),
        estimated_observed_avg_tdee_kcal=observed,
        estimated_observed_rest_tdee_kcal=observed_rest,
        tdee_confidence_note="低置信度观察估计，按完整日摄入与体重回归趋势以 7700 kcal/kg 换算，受水分和漏记影响。休息日仅扣同期训练消耗。",
    )
    return {
        "ok": True, "ref_date": ref_day.isoformat(), "phase": goal.get("phase", "bulk"),
        "target_mode": target_mode(profile), "current_targets": targets, "body_trend": trend,
        "diet_7d_avg": diet, "workouts_7d": workouts_7d, "creatine_7d_done_days": creatine_days,
        "first_creatine_date": first_creatine.isoformat() if first_creatine else None,
        "recommendation": advise(profile, ref_day, weights, trend, diet, first_creatine),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="按近 21 日体重趋势与完整饮食日复盘")
    parser.add_argument("--ref-date", help="复盘基准日 YYYY-MM-DD，默认最近一次称重日")
    parser.add_argument("--include-today", action="store_true", help="饮食执行度统计包含北京当天")
    parser.add_argument("--apply-suggested", action="store_true", help="经用户确认后应用本次建议")
    args = parser.parse_args()
    report = analyze(args.ref_date, args.include_today)
    if args.apply_suggested:
        suggested = report["recommendation"]["suggested_targets"]
        report["applied"] = False
        report["apply_message"] = "当前无待应用的目标变更。"
        if suggested:
            profile = load_profile()
            if profile.get("targets", {}) != report["current_targets"]:
                raise ValueError("目标已更新，请重新复盘")
            profile["targets"] = dict(suggested, last_review_applied_ref_date=report["ref_date"],
                                      last_review_applied_at=now_beijing().isoformat(timespec="seconds"))
            save_profile(profile)
            report["applied"] = True
            report["apply_message"] = "已按用户确认更新目标。"
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
