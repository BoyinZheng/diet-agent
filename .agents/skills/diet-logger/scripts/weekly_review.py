"""Baseline target calculator & 7-day rolling trend weekly review for lean bulking (Method B aware).

Read-only by default. Only modifies config/profile.json when --apply-suggested
is explicitly passed after user confirmation.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from common import (
    BODY_METRICS_PATH,
    MEALS_DIR,
    SUPPLEMENTS_PATH,
    WORKOUTS_PATH,
    compute_baseline_targets,
    load_profile,
    now_beijing,
    read_csv_rows,
    save_profile,
    today_beijing_str,
)


def _f(v: Any) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def load_all_daily_meals() -> dict[str, dict[str, float]]:
    daily: dict[str, dict[str, float]] = defaultdict(
        lambda: {"calories_kcal": 0.0, "protein_g": 0.0, "fat_g": 0.0, "carbs_g": 0.0}
    )
    if not MEALS_DIR.exists():
        return {}
    for p in sorted(MEALS_DIR.glob("*.csv")):
        for r in read_csv_rows(p):
            d = r.get("date", "").strip()
            if not d:
                continue
            daily[d]["calories_kcal"] += _f(r.get("calories_kcal")) or 0.0
            daily[d]["protein_g"] += _f(r.get("protein_g")) or 0.0
            daily[d]["fat_g"] += _f(r.get("fat_g")) or 0.0
            daily[d]["carbs_g"] += _f(r.get("carbs_g")) or 0.0
    return {
        k: {mk: round(mv, 1) for mk, mv in v.items()}
        for k, v in sorted(daily.items())
    }


def window_avg(records: list[tuple[date, float]], end_day: date, days: int) -> tuple[float | None, int]:
    start_day = end_day - timedelta(days=days - 1)
    vals = [v for d, v in records if start_day <= d <= end_day]
    if not vals:
        return None, 0
    return round(sum(vals) / len(vals), 2), len(vals)


def analyze(ref_date_str: str | None = None) -> dict[str, Any]:
    profile = load_profile()
    goal = profile["goal"]
    targets = profile.get("targets", {})
    target_mode = targets.get("mode") or goal.get("target_mode", "method_b_dynamic")

    body_rows = read_csv_rows(BODY_METRICS_PATH)
    weights: list[tuple[date, float]] = []
    fats: list[tuple[date, float]] = []
    for r in body_rows:
        d_str = r.get("date", "").strip()
        if not d_str:
            continue
        d = date.fromisoformat(d_str)
        w = _f(r.get("weight_kg"))
        bf = _f(r.get("body_fat_pct"))
        if w is not None:
            weights.append((d, w))
        if bf is not None:
            fats.append((d, bf))
    weights.sort(key=lambda x: x[0])
    fats.sort(key=lambda x: x[0])

    ref_day = date.fromisoformat(ref_date_str) if ref_date_str else (
        weights[-1][0] if weights else now_beijing().date()
    )

    latest_weight_date = weights[-1][0].isoformat() if weights else None
    latest_weight = weights[-1][1] if weights else None
    latest_bf = fats[-1][1] if fats else None
    weight_span_days = (weights[-1][0] - weights[0][0]).days + 1 if len(weights) >= 2 else len(weights)

    # 7-day rolling average weight: current 7d vs previous 7d
    curr_w7, curr_w7_n = window_avg(weights, ref_day, 7)
    prev_w7, prev_w7_n = window_avg(weights, ref_day - timedelta(days=7), 7)

    # 14-day body fat trend: current 14d vs previous 14d
    curr_bf14, curr_bf14_n = window_avg(fats, ref_day, 14)
    prev_bf14, prev_bf14_n = window_avg(fats, ref_day - timedelta(days=14), 14)

    # Recent 7-day average diet intake
    daily_meals = load_all_daily_meals()
    start_7d = ref_day - timedelta(days=6)
    recent_meals = [
        v for d_str, v in daily_meals.items()
        if start_7d <= date.fromisoformat(d_str) <= ref_day and v["calories_kcal"] > 0
    ]
    avg_intake_7d = None
    if recent_meals:
        n = len(recent_meals)
        avg_intake_7d = {
            "logged_days": n,
            "calories_kcal": round(sum(x["calories_kcal"] for x in recent_meals) / n, 1),
            "protein_g": round(sum(x["protein_g"] for x in recent_meals) / n, 1),
            "fat_g": round(sum(x["fat_g"] for x in recent_meals) / n, 1),
            "carbs_g": round(sum(x["carbs_g"] for x in recent_meals) / n, 1),
        }

    # Recent 7-day workouts summary
    workout_rows = read_csv_rows(WORKOUTS_PATH)
    recent_workouts = [
        r for r in workout_rows
        if r.get("date") and start_7d <= date.fromisoformat(r["date"].strip()) <= ref_day
    ]
    workout_dates = sorted({r["date"].strip() for r in recent_workouts})
    workouts_7d = {
        "session_count": len(recent_workouts),
        "training_days": len(workout_dates),
        "total_sets": sum(int(round(_f(r.get("total_sets")) or 0)) for r in recent_workouts),
        "total_estimated_burn_kcal": sum(int(round(_f(r.get("estimated_burn_kcal")) or 0)) for r in recent_workouts),
        "total_bonus_kcal": sum(int(round(_f(r.get("calorie_bonus_kcal")) or 0)) for r in recent_workouts),
    }

    # Creatine adherence in last 7 days
    sup_rows = read_csv_rows(SUPPLEMENTS_PATH)
    creatine_target = float(goal.get("creatine_daily_target_g", 5))
    creatine_days = sum(
        1 for r in sup_rows
        if r.get("date")
        and start_7d <= date.fromisoformat(r["date"]) <= ref_day
        and (_f(r.get("creatine_g")) or 0.0) >= creatine_target
    )

    # Baseline proposal (from latest weigh-in)
    baseline_proposal = None
    if latest_weight is not None:
        baseline_proposal = compute_baseline_targets(
            profile, latest_weight, latest_bf, baseline_date=latest_weight_date
        )

    # Weekly adjustment diagnosis
    phase = goal.get("phase", "bulk").lower()
    min_gain = float(goal.get("weekly_gain_pct_min", 0.2))
    max_gain = float(goal.get("weekly_gain_pct_max", 0.35))

    weekly_change_kg = None
    weekly_change_pct = None
    bf_change_pct_pt = None
    estimated_real_tdee = None
    recommendation: dict[str, Any] = {
        "status": "insufficient_data",
        "delta_kcal": 0,
        "suggested_targets": None,
        "reason": "",
    }

    if latest_weight is None:
        recommendation["reason"] = "尚无体脂秤数据，请先通过康乐达日记同步至少一次体重/体脂率。"
    elif not targets.get("initialized"):
        recommendation["status"] = "needs_baseline_init"
        recommendation["suggested_targets"] = baseline_proposal
        recommendation["reason"] = "已有体脂秤数据，可按 Katch-McArdle + 方法B 初始化干净增肌休息日基底目标。"
    elif weight_span_days < 14 or curr_w7 is None or prev_w7 is None or curr_w7_n < 3 or prev_w7_n < 3:
        recommendation["status"] = "collecting_baseline_14d"
        recommendation["reason"] = (
            f"当前有效体重跨度 {weight_span_days} 天（近7天 {curr_w7_n} 条、前7天 {prev_w7_n} 条），"
            "未满 14 天趋势门槛，继续保持当前基底目标，不因单次体脂秤波动频繁调参。"
        )
    else:
        weekly_change_kg = round(curr_w7 - prev_w7, 2)
        weekly_change_pct = round((weekly_change_kg / prev_w7) * 100.0, 2)
        if curr_bf14 is not None and prev_bf14 is not None and curr_bf14_n >= 2 and prev_bf14_n >= 2:
            bf_change_pct_pt = round(curr_bf14 - prev_bf14, 2)
        if avg_intake_7d and avg_intake_7d["logged_days"] >= 4:
            # ~7700 kcal per kg body mass change -> daily energy balance = weekly_change_kg * 7700 / 7 = * 1100
            estimated_real_tdee = int(round(avg_intake_7d["calories_kcal"] - weekly_change_kg * 1100.0))

        cur_kcal = int(targets["calories_kcal"])
        cur_p = int(targets["protein_g"])

        # Re-anchor protein/fat gently to current 7d weight
        new_p = max(cur_p, round(curr_w7 * float(goal.get("protein_g_per_kg", 1.8))))
        new_f = round(curr_w7 * float(goal.get("min_fat_g_per_kg", 0.8)))

        base_label = "休息日基底热量（同步带动训练日）" if target_mode == "method_b_dynamic" else "日热量"

        if phase == "bulk":
            if weekly_change_pct < 0.1:
                delta = 150
                status = "too_slow"
                reason = (
                    f"7日均重周变化 {weekly_change_kg:+.2f}kg ({weekly_change_pct:+.2f}%)，"
                    f"低于增肌下限 (+{min_gain}%)；建议{base_label} +{delta} kcal（优先补碳水）。"
                )
            elif weekly_change_pct > 0.5 or (weekly_change_pct > max_gain and (bf_change_pct_pt or 0.0) >= 0.4):
                delta = -150
                status = "too_fast"
                bf_note = f"，且14日体脂趋势 {bf_change_pct_pt:+.2f}%" if bf_change_pct_pt is not None else ""
                reason = (
                    f"7日均重周变化 {weekly_change_kg:+.2f}kg ({weekly_change_pct:+.2f}%) 偏快{bf_note}，"
                    f"为防止脏增肌建议{base_label} {delta} kcal（优先控中餐油脂）。"
                )
            else:
                delta = 0
                status = "on_track"
                reason = (
                    f"7日均重周变化 {weekly_change_kg:+.2f}kg ({weekly_change_pct:+.2f}%)，"
                    f"处于干净增肌理想区间 (+{min_gain}% ~ +{max_gain}%)，建议维持当前目标。"
                )
        else:
            delta = 0
            status = "on_track"
            reason = f"7日均重周变化 {weekly_change_kg:+.2f}kg ({weekly_change_pct:+.2f}%)，请结合当前阶段评估。"

        new_kcal = round((cur_kcal + delta) / 10.0) * 10
        new_c = round(max(0.0, new_kcal - new_p * 4.0 - new_f * 9.0) / 4.0)
        suggested = dict(targets)
        suggested.update(
            {
                "mode": target_mode,
                "calories_kcal": int(new_kcal),
                "protein_g": int(new_p),
                "fat_g": int(new_f),
                "carbs_g": int(new_c),
                "estimated_tdee_kcal": estimated_real_tdee or targets.get("estimated_tdee_kcal"),
                "baseline_weight_kg": round(curr_w7, 2),
                "baseline_body_fat_pct": round(curr_bf14, 2) if curr_bf14 is not None else targets.get("baseline_body_fat_pct"),
                "baseline_date": ref_day.isoformat(),
                "updated_at": today_beijing_str(),
                "note": f"周复盘微调 ({delta:+d} kcal): {status}",
            }
        )
        recommendation = {
            "status": status,
            "delta_kcal": delta,
            "suggested_targets": suggested if delta != 0 else None,
            "reason": reason,
        }

    return {
        "ok": True,
        "ref_date": ref_day.isoformat(),
        "phase": phase,
        "target_mode": target_mode,
        "current_targets": targets,
        "body_trend": {
            "total_records": len(weights),
            "span_days": weight_span_days,
            "latest_date": latest_weight_date,
            "latest_weight_kg": latest_weight,
            "latest_body_fat_pct": latest_bf,
            "current_7d_avg_weight_kg": curr_w7,
            "previous_7d_avg_weight_kg": prev_w7,
            "weekly_change_kg": weekly_change_kg,
            "weekly_change_pct": weekly_change_pct,
            "current_14d_avg_body_fat_pct": curr_bf14,
            "previous_14d_avg_body_fat_pct": prev_bf14,
            "body_fat_14d_change_pct_pt": bf_change_pct_pt,
            "estimated_real_tdee_kcal": estimated_real_tdee,
        },
        "diet_7d_avg": avg_intake_7d,
        "workouts_7d": workouts_7d,
        "creatine_7d_done_days": creatine_days,
        "recommendation": recommendation,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="增肌基准计算与 7 日体重/体脂趋势周复盘")
    parser.add_argument("--ref-date", default="", help="复盘基准日期 YYYY-MM-DD（默认最新体重日或今天）")
    parser.add_argument(
        "--apply-suggested",
        action="store_true",
        help="将本次脚本计算出的建议目标写入 config/profile.json（须经用户确认后执行）",
    )
    args = parser.parse_args()

    report = analyze(args.ref_date.strip() or None)
    if args.apply_suggested:
        suggested = report["recommendation"].get("suggested_targets")
        if not suggested:
            report["applied"] = False
            report["apply_message"] = "当前无待应用的目标变更。"
        else:
            profile = load_profile()
            profile["targets"] = suggested
            save_profile(profile)
            report["applied"] = True
            report["apply_message"] = "已按用户确认更新 config/profile.json。"

    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
