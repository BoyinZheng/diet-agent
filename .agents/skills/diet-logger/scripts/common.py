"""Shared paths, timezone helpers, nutrition formulas, and CSV utilities."""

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


def compute_baseline_targets(
    profile: dict[str, Any],
    weight_kg: float,
    body_fat_pct: float | None = None,
) -> dict[str, Any]:
    """Compute initial daily targets using Katch-McArdle (if body fat present) or Mifflin-St Jeor."""
    user = profile["user"]
    goal = profile["goal"]

    age = calc_age(user["birth_date"])
    height_cm = float(user["height_cm"])
    sex = user.get("sex", "male").lower()
    activity_mult = float(goal.get("activity_multiplier", 1.55))

    if body_fat_pct is not None and 3.0 <= body_fat_pct <= 60.0:
        lbm = weight_kg * (1.0 - body_fat_pct / 100.0)
        bmr = 370.0 + 21.6 * lbm
        formula_used = f"Katch-McArdle (LBM={lbm:.1f}kg)"
    else:
        sex_offset = 5.0 if sex == "male" else -161.0
        bmr = 10.0 * weight_kg + 6.25 * height_cm - 5.0 * age + sex_offset
        formula_used = "Mifflin-St Jeor"

    tdee = bmr * activity_mult
    phase = goal.get("phase", "bulk").lower()
    if phase == "bulk":
        delta = float(goal.get("lean_bulk_surplus_kcal", 250))
    elif phase == "cut":
        delta = -float(goal.get("cut_deficit_kcal", 400))
    else:
        delta = 0.0

    target_kcal = round((tdee + delta) / 10.0) * 10
    protein_g = round(weight_kg * float(goal.get("protein_g_per_kg", 1.8)))
    fat_g = round(weight_kg * float(goal.get("min_fat_g_per_kg", 0.8)))
    remaining_kcal = max(0.0, target_kcal - protein_g * 4.0 - fat_g * 9.0)
    carbs_g = round(remaining_kcal / 4.0)

    return {
        "initialized": True,
        "calories_kcal": int(target_kcal),
        "protein_g": int(protein_g),
        "fat_g": int(fat_g),
        "carbs_g": int(carbs_g),
        "estimated_tdee_kcal": int(round(tdee)),
        "bmr_kcal": int(round(bmr)),
        "formula": formula_used,
        "baseline_weight_kg": round(weight_kg, 2),
        "baseline_body_fat_pct": round(body_fat_pct, 2) if body_fat_pct is not None else None,
        "updated_at": today_beijing_str(),
        "note": f"由 {formula_used} 初始化（阶段: {phase}，盈余/缺口: {delta:+.0f} kcal）",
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
