"""Shared paths, timezone helpers, nutrition formulas (Method B), and CSV utilities."""

from __future__ import annotations

import csv
import json
import math
import os
import re
import tempfile
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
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
    "muscle_mass_kg",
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
    "duration_source",
    "estimated_rpe",
    "raw_burn_kcal",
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
    """Parse common date strings (ISO, slash, Chinese format, today/yesterday) into YYYY-MM-DD."""
    if not raw or not raw.strip():
        return today_beijing_str()
    text = raw.strip()
    lower = text.lower()
    if lower in ("today", "今天"):
        return today_beijing_str()
    if lower in ("yesterday", "昨天"):
        return (now_beijing().date() - timedelta(days=1)).isoformat()
    m = re.fullmatch(r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})日?", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return date(y, mo, d).isoformat()
    raise ValueError(f"无法解析日期格式: {raw!r}，请使用 YYYY-MM-DD")


def compact_json(payload: Any) -> str:
    """Serialize JSON compactly to avoid tool-output truncation and context bloat."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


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


@contextmanager
def atomic_text(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent,
        prefix=f".{path.name}.", suffix=".tmp", delete=False,
    )
    try:
        with tmp:
            yield tmp
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def rollback_on_error(path: Path):
    """Restore the first file if a related second write fails."""
    original = path.read_bytes() if path.exists() else None
    try:
        yield
    except Exception:
        if original is None:
            path.unlink(missing_ok=True)
        elif not path.exists() or path.read_bytes() != original:
            with atomic_text(path) as stream:
                stream.write(original.decode("utf-8"))
        raise


def save_profile(profile: dict[str, Any]) -> None:
    with atomic_text(CONFIG_PATH) as f:
        json.dump(profile, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def sanitize_csv_text(text: Any) -> str:
    return re.sub(r"\r\n?|\n", " ", str(text if text is not None else "")).strip()


def validate_time(value: str) -> str:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("时间必须为 HH:MM（00:00–23:59）")
    return value


def valid_number(value: Any, name: str, *, positive: bool = False) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} 必须是有效数值") from None
    if isinstance(value, bool) or not math.isfinite(number) or number < 0 or (positive and not number):
        raise ValueError(f"{name} 必须是有限{'正数' if positive else '非负数'}")
    return number


def calc_age(user_or_birth: dict[str, Any] | str, ref_date: date | None = None) -> int:
    ref = ref_date or now_beijing().date()
    user = user_or_birth if isinstance(user_or_birth, dict) else {"birth_date": user_or_birth}
    if user.get("birth_date"):
        bd = date.fromisoformat(user["birth_date"])
        return ref.year - bd.year - ((ref.month, ref.day) < (bd.month, bd.day))
    if user.get("birth_year"):
        return ref.year - int(user["birth_year"])
    if user.get("age") is not None:
        return int(user["age"])
    raise ValueError("使用 Mifflin-St Jeor 需要出生年份或年龄")


def round_half_up(val: float) -> int:
    return int(Decimal(str(val)).to_integral_value(rounding=ROUND_HALF_UP))


def round_to_10(val: float) -> int:
    return 10 * round_half_up(val / 10.0)


def compute_macro_targets(target_kcal: int, weight_kg: float, goal: dict) -> dict[str, int]:
    protein = round_half_up(weight_kg * float(goal.get("protein_g_per_kg", 2.2)))
    fat = max(
        round_half_up(weight_kg * float(goal.get("min_fat_g_per_kg", 0.8))),
        round_half_up(target_kcal * float(goal.get("target_fat_pct", 0.25)) / 9),
    )
    carbs = round_half_up(max(0, target_kcal - protein * 4 - fat * 9) / 4)
    return {"protein_g": protein, "fat_g": fat, "carbs_g": carbs}


def compute_fiber_target_g(kcal: int, goal: dict) -> int:
    if goal.get("fiber_daily_target_g") is not None:
        return round_half_up(float(goal["fiber_daily_target_g"]))
    if goal.get("fiber_g_per_1000kcal") is not None:
        return round_half_up(kcal * float(goal["fiber_g_per_1000kcal"]) / 1000)
    return 25


def target_mode(profile: dict) -> str:
    mode = profile.get("targets", {}).get("mode") or profile.get("goal", {}).get("target_mode")
    return mode or "legacy_flat"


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


def get_weight_as_of(day: str, profile: dict | None = None) -> float:
    weights = []
    for row in read_csv_rows(BODY_METRICS_PATH):
        try:
            measured = date.fromisoformat(row.get("date") or "").isoformat()
            weight = float(row.get("weight_kg") or 0)
        except ValueError:
            continue
        if 30 <= weight <= 250:
            weights.append((measured, weight))
    if weights:
        weights.sort()
        return next((kg for d, kg in reversed(weights) if d <= day), weights[0][1])
    return float((profile or {}).get("targets", {}).get("baseline_weight_kg") or 70.0)


def get_latest_weight_kg(profile: dict | None = None) -> float:
    return get_weight_as_of(today_beijing_str(), profile)


def compute_baseline_targets(
    profile: dict[str, Any],
    weight_kg: float,
    body_fat_pct: float | None = None,
    baseline_date: str | None = None,
) -> dict[str, Any]:
    """Compute base daily targets.

    In method_b_dynamic mode:
      - Base target represents a Rest Day: rest_tdee = BMR * rest_activity_multiplier (1.40)
      - Bulk rest day adds rest_day_surplus_kcal (+200 kcal)
      - Training days dynamically add workout burn + training_extra_surplus_kcal (+100 kcal) in carbs.
    In legacy flat mode:
      - Uses activity_multiplier (1.55) + lean_bulk_surplus_kcal (+250 kcal).
    """
    user = profile["user"]
    goal = profile["goal"]

    mode = goal.get("target_mode") or target_mode(profile)
    phase = goal.get("phase", "bulk").lower()

    if body_fat_pct is not None and 3.0 <= body_fat_pct <= 60.0:
        lbm = weight_kg * (1.0 - body_fat_pct / 100.0)
        bmr = 370.0 + 21.6 * lbm
        bmr_formula = f"Katch-McArdle (LBM={lbm:.1f}kg)"
    else:
        age = calc_age(user, date.fromisoformat(baseline_date) if baseline_date else None)
        height_cm = float(user["height_cm"])
        sex = user.get("sex", "male").lower()
        sex_offset = 5.0 if sex == "male" else -161.0
        bmr = 10.0 * weight_kg + 6.25 * height_cm - 5.0 * age + sex_offset
        bmr_formula = "Mifflin-St Jeor"

    if mode == "method_b_dynamic":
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
    return {
        "initialized": True,
        "mode": mode,
        "calories_kcal": int(target_kcal),
        **compute_macro_targets(target_kcal, weight_kg, goal),
        "estimated_rest_tdee_kcal": round_half_up(tdee) if mode == "method_b_dynamic" else None,
        "estimated_tdee_kcal": round_half_up(tdee),
        "bmr_kcal": round_half_up(bmr),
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
    weight_kg: float | None = None,
) -> dict[str, Any]:
    """Estimate a single session. Eligibility for the surplus depends on the full day."""
    if total_sets < 0 or (duration_min is not None and duration_min <= 0):
        raise ValueError("组数不能为负，提供的时长必须大于 0")
    if workout_type == "cardio" and not duration_min:
        raise ValueError("有氧训练必须提供 --duration")
    if not total_sets and not duration_min:
        raise ValueError("力量训练至少提供 --sets 或 --duration")
    weight = weight_kg if weight_kg is not None else get_latest_weight_kg(profile)
    duration = duration_min or round_half_up(total_sets * 2.8)
    warnings = []
    if total_sets and duration_min and not 1 <= duration_min / total_sets <= 8:
        warnings.append("平均每组用时超出 1–8 分钟，请核对组数与时长")
    if workout_type == "cardio":
        raw = CARDIO_NET_METS[intensity] * weight * duration / 60
    else:
        group = WORKOUT_GROUP_FACTORS[workout_type]
        if total_sets:
            per_set = float(profile["goal"].get("kcal_per_set_70kg", 12.5))
            raw = total_sets * per_set * (weight / 70) * group * WORKOUT_INTENSITY_FACTORS[intensity]
        else:
            net_met = {"light": 2.5, "moderate": 4.0, "hard": 5.0}[intensity]
            raw = net_met * weight * duration / 60 * group
    return {
        "duration_min": duration,
        "duration_source": "reported" if duration_min else "estimated",
        "warnings": warnings,
        "raw_burn_kcal": round(raw, 8),
        "estimated_burn_kcal": round_to_10(raw),
    }


def workout_adjustment(rows: list[dict], profile: dict) -> dict[str, int]:
    goal = profile.get("goal", {})
    dynamic = target_mode(profile) == "method_b_dynamic"
    strength = [r for r in rows if r.get("workout_type") != "cardio"]
    sets = sum(int(r.get("total_sets") or 0) for r in strength)
    minutes = sum(int(r.get("duration_min") or 0) for r in strength)
    burn = round_to_10(sum(float(r.get("estimated_burn_kcal") or 0) for r in rows))
    extra = 0
    if dynamic and goal.get("phase", "bulk").lower() == "bulk" and (sets >= 6 or minutes >= 20):
        extra = round_half_up(float(goal.get("training_extra_surplus_kcal", 100)))
    return {
        "workout_count": len(rows),
        "total_sets": sets,
        "estimated_burn_kcal": burn,
        "extra_surplus_kcal": extra,
        "total_bonus_kcal": burn + extra if dynamic else 0,
    }


def get_day_workouts(day: str) -> list[dict[str, Any]]:
    return [dict(row, _row_index=i) for i, row in enumerate(read_csv_rows(WORKOUTS_PATH), 1)
            if row.get("date") == day]


def get_effective_targets_for_date(day: str, profile: dict | None = None, *,
                                   workouts: list[dict] | None = None,
                                   consumed_fiber_g: float | None = None) -> dict[str, Any]:
    prof = profile if profile is not None else load_profile()
    targets = prof.get("targets", {})
    goal = prof.get("goal", {})
    mode = target_mode(prof)
    rows = get_day_workouts(day) if workouts is None else workouts
    start = targets.get("baseline_date")
    adjustment = workout_adjustment(rows, prof)
    info = {
        "initialized": bool(targets.get("initialized") and targets.get("calories_kcal")),
        "mode": mode,
        "day_type": "training" if rows else "rest",
        "workouts": rows,
        "target_effective_from": start,
        "is_before_target_effective_date": bool(start and day < start),
        "base_targets": None,
        "workout_adjustment": adjustment,
        "effective_targets": None,
        "target_fiber_g": None,
        "remaining_fiber_g": None,
    }
    if not info["initialized"] or info["is_before_target_effective_date"]:
        return info
    if mode == "method_b_dynamic" and any(r.get("estimated_burn_kcal") in (None, "") for r in rows):
        info["target_warning"] = "训练记录缺少估算消耗，请核对旧版记录"
        return info
    base = {key: int(targets[key]) for key in ("calories_kcal", "protein_g", "fat_g", "carbs_g")}
    kcal = base["calories_kcal"] + adjustment["total_bonus_kcal"]
    carbs = base["carbs_g"]
    if mode == "method_b_dynamic":
        carbs = round_half_up(max(0, kcal - base["protein_g"] * 4 - base["fat_g"] * 9) / 4)
    adjustment["bonus_carbs_g"] = carbs - base["carbs_g"]
    fiber = compute_fiber_target_g(kcal, goal)
    info["base_targets"] = base
    if consumed_fiber_g is None:
        consumed_fiber_g = sum(float(r.get("fiber_g") or 0) for r in read_csv_rows(meal_file_for_date(day))
                               if r.get("date") == day)
    info["target_fiber_g"] = fiber
    info["remaining_fiber_g"] = round(fiber - consumed_fiber_g, 1)
    info["effective_targets"] = dict(base, calories_kcal=kcal, carbs_g=carbs, fiber_g=fiber)
    return info


def meal_file_for_date(date_str: str) -> Path:
    ym = date_str[:7]
    return MEALS_DIR / f"{ym}.csv"


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv_rows(path: Path, headers: list[str], rows: list[dict[str, Any]]) -> None:
    with atomic_text(path) as f:
        writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in headers})
