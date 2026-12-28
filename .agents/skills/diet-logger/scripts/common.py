"""Shared paths, timezone helpers, nutrition formulas (Method B), and CSV utilities."""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BEIJING_TZ = timezone(timedelta(hours=8))

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
REPO_ROOT = SKILL_DIR.parents[2]

CONFIG_PATH = REPO_ROOT / "config" / "profile.json"
MY_FOODS_PATH = REPO_ROOT / "data" / "my_foods.csv"
CFCD_DB_PATH = SKILL_DIR / "data" / "china_food_db.csv"
BODY_METRICS_PATH = REPO_ROOT / "data" / "body_metrics.csv"
SUPPLEMENTS_PATH = REPO_ROOT / "data" / "supplements.csv"
WORKOUTS_PATH = REPO_ROOT / "data" / "workouts.csv"
MEALS_DIR = REPO_ROOT / "data" / "meals"

MEAL_HEADERS = [
    "date",
    "time",
    "meal_type",
    "food_name",
    "grams",
    "calories_kcal",
    "protein_g",
    "fat_g",
    "carbs_g",
    "fiber_g",
    "source_tier",
    "note",
]

MY_FOODS_HEADERS = [
    "name",
    "aliases",
    "default_serving_g",
    "calories_kcal",
    "protein_g",
    "fat_g",
    "carbs_g",
    "fiber_g",
    "source",
    "notes",
]

BODY_METRICS_HEADERS = [
    "date",
    "weight_kg",
    "body_fat_pct",
    "source",
    "recorded_at",
]

SUPPLEMENTS_HEADERS = [
    "date",
    "creatine_g",
    "note",
]

WORKOUT_HEADERS = [
    "date",
    "time",
    "workout_type",
    "intensity",
    "target_muscles",
    "exercises",
    "total_sets",
    "duration_min",
    "estimated_rpe",
    "estimated_burn_kcal",
    "calorie_bonus_kcal",
    "note",
]

# Method B workout multipliers
WORKOUT_GROUP_FACTORS: dict[str, float] = {
    "legs": 1.20,
    "lower": 1.20,
    "full_body": 1.20,
    "push": 1.00,
    "pull": 1.00,
    "upper": 1.00,
    "arms_shoulders": 0.75,
    "core": 0.70,
    "other": 0.85,
}

WORKOUT_INTENSITY_FACTORS: dict[str, float] = {
    "light": 0.85,
    "moderate": 1.00,
    "hard": 1.20,
}

CARDIO_NET_METS: dict[str, float] = {
    "light": 3.0,
    "moderate": 6.0,
    "hard": 8.5,
}


def now_beijing() -> datetime:
    return datetime.now(BEIJING_TZ)


def today_beijing_str() -> str:
    return now_beijing().strftime("%Y-%m-%d")


def parse_flexible_date(raw: str | None) -> str:
    """Parse common date strings (ISO, slash, Chinese format) into YYYY-MM-DD."""
    if not raw or not raw.strip():
        return today_beijing_str()
    text = raw.strip()
    m = re.search(r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return date(y, mo, d).isoformat()
    raise ValueError(f"无法解析日期格式: {raw!r}，请使用 YYYY-MM-DD")


def parse_flexible_float(raw: Any) -> float | None:
    """Parse numeric string tolerating units, whitespace, and comma decimals."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    text = text.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        raise ValueError(f"无法从 {raw!r} 解析数值")
    return float(m.group(0))


def load_profile() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_profile(profile: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(profile, f, ensure_ascii=False, indent=2)
        f.write("\n")


def calc_age(birth_date_str: str, ref_date: date | None = None) -> int:
    ref = ref_date or now_beijing().date()
    bd = date.fromisoformat(birth_date_str)
    years = ref.year - bd.year
    if (ref.month, ref.day) < (bd.month, bd.day):
        years -= 1
    return years


def round_to_10(val: float) -> int:
    return int(round(val / 10.0) * 10)


def infer_intensity_from_rpe(rpe: float | None, explicit: str = "") -> str:
    val = explicit.strip().lower()
    if val in ("light", "moderate", "hard"):
        return val
    if rpe is None:
        return "moderate"
    if rpe <= 6.5:
        return "light"
    if rpe >= 8.5:
        return "hard"
    return "moderate"


def get_latest_weight_kg(profile: dict[str, Any] | None = None) -> float:
    body_rows = read_csv_rows(BODY_METRICS_PATH)
    valid = [r for r in body_rows if r.get("date") and r.get("weight_kg")]
    if valid:
        valid.sort(key=lambda r: r["date"])
        try:
            return float(valid[-1]["weight_kg"])
        except ValueError:
            pass
    if profile:
        bw = profile.get("targets", {}).get("baseline_weight_kg")
        if bw:
            return float(bw)
    return 70.0


def compute_baseline_targets(
    profile: dict[str, Any],
    weight_kg: float,
    body_fat_pct: float | None = None,
    baseline_date: str | None = None,
) -> dict[str, Any]:
    """Compute base daily targets.

    In method_b_dynamic mode (default):
      - Base target represents a Rest Day: rest_tdee = BMR * rest_activity_multiplier (1.40)
      - Bulk rest day adds rest_day_surplus_kcal (+200 kcal)
      - Training days dynamically add workout burn + training_extra_surplus_kcal (+100 kcal) in carbs.
    In legacy flat mode:
      - Uses activity_multiplier (1.55) + lean_bulk_surplus_kcal (+250 kcal).
    """
    user = profile["user"]
    goal = profile["goal"]

    age = calc_age(user["birth_date"])
    height_cm = float(user["height_cm"])
    sex = user.get("sex", "male").lower()
    target_mode = goal.get("target_mode", "method_b_dynamic").lower()
    phase = goal.get("phase", "bulk").lower()

    if body_fat_pct is not None and 3.0 <= body_fat_pct <= 60.0:
        lbm = weight_kg * (1.0 - body_fat_pct / 100.0)
        bmr = 370.0 + 21.6 * lbm
        bmr_formula = f"Katch-McArdle (LBM={lbm:.1f}kg)"
    else:
        sex_offset = 5.0 if sex == "male" else -161.0
        bmr = 10.0 * weight_kg + 6.25 * height_cm - 5.0 * age + sex_offset
        bmr_formula = "Mifflin-St Jeor"

    if target_mode == "method_b_dynamic":
        rest_mult = float(goal.get("rest_activity_multiplier", 1.40))
        tdee = bmr * rest_mult
        if phase == "bulk":
            delta = float(goal.get("rest_day_surplus_kcal", 200))
            extra_train = float(goal.get("training_extra_surplus_kcal", 100))
        elif phase == "cut":
            delta = -float(goal.get("cut_deficit_kcal", 400))
            extra_train = 0.0
        else:
            delta = 0.0
            extra_train = 0.0
        formula_used = f"{bmr_formula} + 方法B(休息日基底 {rest_mult:.2f}×BMR{delta:+.0f}，训练日动态加碳水)"
        note = (
            f"按体态({weight_kg:.1f}kg"
            + (f"/{body_fat_pct:.1f}%" if body_fat_pct is not None else "")
            + f")计算方法B休息日基底（阶段: {phase}，休息日盈余/缺口: {delta:+.0f} kcal，力量训练日额外盈余: {extra_train:+.0f} kcal）"
        )
    else:
        activity_mult = float(goal.get("activity_multiplier", 1.55))
        tdee = bmr * activity_mult
        if phase == "bulk":
            delta = float(goal.get("lean_bulk_surplus_kcal", 250))
        elif phase == "cut":
            delta = -float(goal.get("cut_deficit_kcal", 400))
        else:
            delta = 0.0
        formula_used = bmr_formula
        note = f"由 {bmr_formula} 初始化（阶段: {phase}，盈余/缺口: {delta:+.0f} kcal）"

    target_kcal = round_to_10(tdee + delta)
    protein_g = round(weight_kg * float(goal.get("protein_g_per_kg", 1.8)))
    fat_g = round(weight_kg * float(goal.get("min_fat_g_per_kg", 0.8)))
    remaining_kcal = max(0.0, target_kcal - protein_g * 4.0 - fat_g * 9.0)
    carbs_g = round(remaining_kcal / 4.0)

    return {
        "initialized": True,
        "mode": target_mode,
        "calories_kcal": int(target_kcal),
        "protein_g": int(protein_g),
        "fat_g": int(fat_g),
        "carbs_g": int(carbs_g),
        "estimated_rest_tdee_kcal": int(round(tdee)),
        "estimated_tdee_kcal": int(round(tdee)),
        "bmr_kcal": int(round(bmr)),
        "formula": formula_used,
        "baseline_weight_kg": round(weight_kg, 2),
        "baseline_body_fat_pct": round(body_fat_pct, 2) if body_fat_pct is not None else None,
        "baseline_date": baseline_date or today_beijing_str(),
        "updated_at": today_beijing_str(),
        "note": note,
    }


def estimate_workout_energy(
    profile: dict[str, Any],
    workout_type: str,
    intensity: str,
    total_sets: int = 0,
    duration_min: int | None = None,
    has_existing_strength_bonus_today: bool = False,
    weight_kg: float | None = None,
) -> dict[str, int]:
    """Method B single-session burn & dynamic calorie bonus formula."""
    goal = profile.get("goal", {})
    phase = goal.get("phase", "bulk").lower()
    wt = workout_type.strip().lower() or "other"
    inten = intensity.strip().lower()
    if inten not in WORKOUT_INTENSITY_FACTORS:
        inten = "moderate"

    w_kg = weight_kg if weight_kg is not None else get_latest_weight_kg(profile)

    if wt == "cardio":
        dur = duration_min if (duration_min and duration_min > 0) else 30
        net_met = CARDIO_NET_METS[inten]
        raw_burn = net_met * w_kg * (dur / 60.0)
        burn_kcal = max(30, round_to_10(raw_burn))
        extra_surplus = 0
    else:
        kcal_per_set_70 = float(goal.get("kcal_per_set_70kg", 12.5))
        group_factor = WORKOUT_GROUP_FACTORS.get(wt, 0.90)
        inten_factor = WORKOUT_INTENSITY_FACTORS[inten]
        if total_sets > 0:
            raw_burn = total_sets * kcal_per_set_70 * (w_kg / 70.0) * group_factor * inten_factor
            dur = duration_min if (duration_min and duration_min > 0) else max(20, int(round(total_sets * 2.8)))
        else:
            dur = duration_min if (duration_min and duration_min > 0) else 45
            # Fallback to METs if total_sets not given
            net_met = {"light": 2.5, "moderate": 4.0, "hard": 5.0}[inten]
            raw_burn = net_met * w_kg * (dur / 60.0) * group_factor
        burn_kcal = max(50, round_to_10(raw_burn))
        if phase == "bulk" and not has_existing_strength_bonus_today:
            extra_surplus = int(round(float(goal.get("training_extra_surplus_kcal", 100))))
        else:
            extra_surplus = 0

    return {
        "duration_min": int(dur),
        "estimated_burn_kcal": int(burn_kcal),
        "extra_surplus_kcal": int(extra_surplus),
        "calorie_bonus_kcal": int(burn_kcal + extra_surplus),
    }


def get_day_workouts(day: str) -> list[dict[str, Any]]:
    rows = read_csv_rows(WORKOUTS_PATH)
    result: list[dict[str, Any]] = []
    for idx, r in enumerate(rows):
        if r.get("date", "").strip() == day:
            item = dict(r)
            item["_row_index"] = idx + 1
            result.append(item)
    return result


def get_effective_targets_for_date(day: str, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return base target, day workout bonus, and effective daily macro targets for a specific date."""
    prof = profile or load_profile()
    targets = prof.get("targets", {})
    goal = prof.get("goal", {})
    mode = targets.get("mode") or goal.get("target_mode", "method_b_dynamic")

    day_workouts = get_day_workouts(day)

    if not targets.get("initialized") or not targets.get("calories_kcal"):
        return {
            "initialized": False,
            "mode": mode,
            "day_type": "training" if day_workouts else "rest",
            "workouts": day_workouts,
            "base_targets": None,
            "workout_adjustment": None,
            "effective_targets": None,
        }

    base_kcal = int(targets["calories_kcal"])
    base_p = int(targets["protein_g"])
    base_f = int(targets["fat_g"])
    base_c = int(targets["carbs_g"])

    burn_total = 0
    bonus_total = 0
    total_sets = 0
    for w in day_workouts:
        try:
            burn_total += int(round(float(w.get("estimated_burn_kcal") or 0)))
        except ValueError:
            pass
        try:
            bonus_total += int(round(float(w.get("calorie_bonus_kcal") or 0)))
        except ValueError:
            pass
        try:
            total_sets += int(round(float(w.get("total_sets") or 0)))
        except ValueError:
            pass

    if mode != "method_b_dynamic":
        bonus_total = 0

    eff_kcal = base_kcal + bonus_total
    eff_p = base_p
    eff_f = base_f
    eff_c = int(round(max(0.0, eff_kcal - eff_p * 4.0 - eff_f * 9.0) / 4.0))
    bonus_carbs = eff_c - base_c

    return {
        "initialized": True,
        "mode": mode,
        "day_type": "training" if day_workouts else "rest",
        "workouts": day_workouts,
        "base_targets": {
            "calories_kcal": base_kcal,
            "protein_g": base_p,
            "fat_g": base_f,
            "carbs_g": base_c,
        },
        "workout_adjustment": {
            "workout_count": len(day_workouts),
            "total_sets": total_sets,
            "estimated_burn_kcal": burn_total,
            "extra_surplus_kcal": max(0, bonus_total - burn_total),
            "total_bonus_kcal": bonus_total,
            "bonus_carbs_g": bonus_carbs,
        },
        "effective_targets": {
            "calories_kcal": eff_kcal,
            "protein_g": eff_p,
            "fat_g": eff_f,
            "carbs_g": eff_c,
        },
    }


def meal_file_for_date(date_str: str) -> Path:
    ym = date_str[:7]
    return MEALS_DIR / f"{ym}.csv"


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv_rows(path: Path, headers: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in headers})
