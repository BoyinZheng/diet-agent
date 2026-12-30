from __future__ import annotations

import contextlib
import copy
import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/diet-logger/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_media
import common
import sync_body_metrics
import weekly_review

DAY = "2026-12-30"


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))))


class MuscleMassAndReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.template = json.loads((ROOT / "config/profile.json").read_text(encoding="utf-8"))

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.meals_dir = self.root / "data/meals"
        self.meals_dir.mkdir(parents=True)
        self.config = self.root / "config/profile.json"
        self.config.parent.mkdir(parents=True)
        self.profile = copy.deepcopy(self.template)
        self.profile["targets"]["baseline_date"] = "2026-11-01"
        self.profile["targets"].pop("last_review_applied_ref_date", None)
        self.config.write_text(json.dumps(self.profile), encoding="utf-8")

        self.body = self.root / "data/body_metrics.csv"
        self.sup = self.root / "data/supplements.csv"
        self.workouts = self.root / "data/workouts.csv"
        self.meals = self.meals_dir / "2026-12.csv"
        for path, headers in (
            (self.body, common.BODY_METRICS_HEADERS),
            (self.sup, common.SUPPLEMENTS_HEADERS),
            (self.workouts, common.WORKOUT_HEADERS),
            (self.meals, common.MEAL_HEADERS),
        ):
            common.write_csv_rows(path, headers, [])

        self._orig = (
            common.CONFIG_PATH,
            common.BODY_METRICS_PATH,
            common.SUPPLEMENTS_PATH,
            common.WORKOUTS_PATH,
            common.MEALS_DIR,
            sync_body_metrics.BODY_METRICS_PATH,
            sync_body_metrics.load_profile,
            sync_body_metrics.save_profile,
            sync_body_metrics.now_beijing,
            weekly_review.BODY_METRICS_PATH,
            weekly_review.SUPPLEMENTS_PATH,
            weekly_review.WORKOUTS_PATH,
            weekly_review.MEALS_DIR,
            weekly_review.load_profile,
            weekly_review.save_profile,
            weekly_review.today_beijing_str,
        )
        self.addCleanup(self._restore)

        common.CONFIG_PATH = self.config
        common.BODY_METRICS_PATH = self.body
        common.SUPPLEMENTS_PATH = self.sup
        common.WORKOUTS_PATH = self.workouts
        common.MEALS_DIR = self.meals_dir
        sync_body_metrics.BODY_METRICS_PATH = self.body
        sync_body_metrics.load_profile = common.load_profile
        sync_body_metrics.save_profile = common.save_profile
        fixed = datetime(2026, 12, 30, 12, 0, tzinfo=common.BEIJING_TZ)
        sync_body_metrics.now_beijing = lambda fixed=fixed: fixed
        weekly_review.BODY_METRICS_PATH = self.body
        weekly_review.SUPPLEMENTS_PATH = self.sup
        weekly_review.WORKOUTS_PATH = self.workouts
        weekly_review.MEALS_DIR = self.meals_dir
        weekly_review.load_profile = common.load_profile
        weekly_review.save_profile = common.save_profile
        weekly_review.today_beijing_str = lambda: DAY

    def _restore(self) -> None:
        (
            common.CONFIG_PATH,
            common.BODY_METRICS_PATH,
            common.SUPPLEMENTS_PATH,
            common.WORKOUTS_PATH,
            common.MEALS_DIR,
            sync_body_metrics.BODY_METRICS_PATH,
            sync_body_metrics.load_profile,
            sync_body_metrics.save_profile,
            sync_body_metrics.now_beijing,
            weekly_review.BODY_METRICS_PATH,
            weekly_review.SUPPLEMENTS_PATH,
            weekly_review.WORKOUTS_PATH,
            weekly_review.MEALS_DIR,
            weekly_review.load_profile,
            weekly_review.save_profile,
            weekly_review.today_beijing_str,
        ) = self._orig

    @staticmethod
    def invoke(module, args: list[str]) -> tuple[int, str, str]:
        prior = sys.argv
        out = io.StringIO()
        err = io.StringIO()
        sys.argv = [module.__name__, *args]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    module.main()
                except SystemExit as exc:
                    return int(exc.code), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()
        finally:
            sys.argv = prior

    def test_sync_muscle_mass_legacy_upgrade_preserve_and_validation(self) -> None:
        # Legacy 5-column CSV without muscle_mass_kg
        legacy_headers = ["date", "weight_kg", "body_fat_pct", "source", "recorded_at"]
        common.write_csv_rows(
            self.body,
            legacy_headers,
            [
                {
                    "date": "2026-12-28",
                    "weight_kg": "70.10",
                    "body_fat_pct": "17.40",
                    "source": "tanita_screenshot",
                    "recorded_at": "2026-12-28T00:13:08+08:00",
                }
            ],
        )

        # Single-day CLI write with --muscle-mass
        code, out, err = self.invoke(
            sync_body_metrics,
            ["--date", DAY, "--weight", "71.2", "--body-fat", "16.2", "--muscle-mass", "56.6"],
        )
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertEqual(res["latest_record"]["muscle_mass_kg"], "56.60")

        rows = read_csv(self.body)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["muscle_mass_kg"], "")
        self.assertEqual(rows[1]["muscle_mass_kg"], "56.60")

        # Same-day summary import without muscle_mass_kg preserves existing 56.60
        sync_body_metrics.sync_batch([{"date": DAY, "weight_kg": 71.2, "body_fat_pct": 16.2}])
        self.assertEqual(read_csv(self.body)[1]["muscle_mass_kg"], "56.60")

        # Same-day substantially different weight without muscle_mass_kg does NOT splice stale muscle_mass_kg
        sync_body_metrics.sync_batch([{"date": DAY, "weight_kg": 69.5, "body_fat_pct": 16.2}])
        self.assertEqual(read_csv(self.body)[1]["muscle_mass_kg"], "")

        # Out-of-range / physically impossible values rejected
        for bad_muscle in (14.9, 71.2, 60.5, float("nan")):
            with self.assertRaises(ValueError):
                sync_body_metrics.sync_batch(
                    [{"date": DAY, "weight_kg": 71.2, "body_fat_pct": 16.2, "muscle_mass_kg": bad_muscle}]
                )

    def test_weekly_review_muscle_7d_and_28d_trends(self) -> None:
        # Legacy rows with no muscle_mass_kg still work cleanly
        common.write_csv_rows(
            self.body,
            common.BODY_METRICS_HEADERS,
            [
                {
                    "date": "2026-12-28",
                    "weight_kg": "70.10",
                    "body_fat_pct": "17.40",
                    "muscle_mass_kg": "",
                    "source": "test",
                    "recorded_at": "",
                }
            ],
        )
        legacy_report = weekly_review.analyze("2026-12-28")
        self.assertEqual(legacy_report["body_trend"]["muscle_mass_records"], 0)
        self.assertIsNone(legacy_report["body_trend"]["latest_muscle_mass_kg"])
        self.assertEqual(legacy_report["body_trend"]["muscle_trend_28d"]["status"], "collecting")

        # 28-day lean gaining series with a single noisy outlier day (Theil-Sen resists outlier)
        start = date.fromisoformat(DAY) - timedelta(days=27)
        lean_rows = []
        for offset in (0, 3, 6, 9, 12, 15, 18, 21, 24, 27):
            d = (start + timedelta(days=offset)).isoformat()
            w = 70.0 + 0.03 * offset
            mm = 56.0 + 0.02 * offset
            bf = 16.5 - 0.01 * offset
            if offset == 12:
                # Single-day water/meal outlier
                mm = 53.0
            lean_rows.append(
                {
                    "date": d,
                    "weight_kg": f"{w:.2f}",
                    "body_fat_pct": f"{bf:.2f}",
                    "muscle_mass_kg": f"{mm:.2f}",
                    "source": "test",
                    "recorded_at": "",
                }
            )
        # Future row must be ignored when reviewing DAY
        lean_rows.append(
            {
                "date": "2026-12-31",
                "weight_kg": "75.00",
                "body_fat_pct": "25.00",
                "muscle_mass_kg": "50.00",
                "source": "test",
                "recorded_at": "",
            }
        )
        common.write_csv_rows(self.body, common.BODY_METRICS_HEADERS, lean_rows)
        report = weekly_review.analyze(DAY)
        bt = report["body_trend"]
        self.assertEqual(bt["latest_muscle_mass_date"], DAY)
        self.assertAlmostEqual(bt["latest_muscle_mass_kg"], 56.54, places=2)
        self.assertGreater(bt["muscle_mass_7d_change_kg"], 0)
        self.assertEqual(bt["muscle_trend_28d"]["status"], "gaining_lean")
        self.assertGreater(bt["muscle_trend_28d"]["weekly_change_kg"], 0.1)
        self.assertIn("muscle_context", report["recommendation"])

        # Declining muscle series -> muscle_declining
        decline_rows = []
        for offset in (0, 3, 6, 9, 12, 15, 18, 21, 24, 27):
            d = (start + timedelta(days=offset)).isoformat()
            w = 70.0 - 0.02 * offset
            mm = 56.5 - 0.02 * offset
            decline_rows.append(
                {
                    "date": d,
                    "weight_kg": f"{w:.2f}",
                    "body_fat_pct": "16.50",
                    "muscle_mass_kg": f"{mm:.2f}",
                    "source": "test",
                    "recorded_at": "",
                }
            )
        common.write_csv_rows(self.body, common.BODY_METRICS_HEADERS, decline_rows)
        dec_report = weekly_review.analyze(DAY)
        self.assertEqual(dec_report["body_trend"]["muscle_trend_28d"]["status"], "muscle_declining")
        self.assertLess(dec_report["body_trend"]["muscle_trend_28d"]["weekly_change_kg"], -0.1)

        # Fat-heavy gain series: weight +0.28 kg/week, muscle flat, fat rising
        fat_rows = []
        for offset in (0, 3, 6, 9, 12, 15, 18, 21, 24, 27):
            d = (start + timedelta(days=offset)).isoformat()
            w = 70.0 + 0.04 * offset
            bf = 16.0 + 0.045 * offset
            mm = 56.0
            fat_rows.append(
                {
                    "date": d,
                    "weight_kg": f"{w:.2f}",
                    "body_fat_pct": f"{bf:.2f}",
                    "muscle_mass_kg": f"{mm:.2f}",
                    "source": "test",
                    "recorded_at": "",
                }
            )
        common.write_csv_rows(self.body, common.BODY_METRICS_HEADERS, fat_rows)
        fat_report = weekly_review.analyze(DAY)
        self.assertEqual(fat_report["body_trend"]["muscle_trend_28d"]["status"], "fat_heavy_gain")
        self.assertGreater(fat_report["body_trend"]["muscle_trend_28d"]["fat_mass_weekly_change_kg"], 0.2)

    def test_weekly_review_splits_training_and_rest_day_macros(self) -> None:
        common.write_csv_rows(
            self.body,
            common.BODY_METRICS_HEADERS,
            [
                {
                    "date": "2026-12-28",
                    "weight_kg": "70.10",
                    "body_fat_pct": "17.40",
                    "muscle_mass_kg": "56.10",
                    "source": "test",
                    "recorded_at": "",
                }
            ],
        )
        common.write_csv_rows(
            self.workouts,
            common.WORKOUT_HEADERS,
            [
                {
                    "date": "2026-12-28",
                    "time": "17:30",
                    "workout_type": "pull",
                    "intensity": "light",
                    "target_muscles": "背",
                    "exercises": "下拉",
                    "total_sets": "18",
                    "duration_min": "50",
                    "duration_source": "reported",
                    "estimated_rpe": "6.5",
                    "raw_burn_kcal": "190",
                    "estimated_burn_kcal": "190",
                    "calorie_bonus_kcal": "290",
                    "note": "",
                }
            ],
        )
        common.write_csv_rows(
            self.meals,
            common.MEAL_HEADERS,
            [
                {
                    "date": "2026-12-28",
                    "time": "10:00",
                    "meal_type": "breakfast",
                    "food_name": "早餐",
                    "grams": "100",
                    "calories_kcal": "1400",
                    "protein_g": "80",
                    "fat_g": "55",
                    "carbs_g": "150",
                    "fiber_g": "8",
                    "source_tier": "estimated",
                    "note": "",
                },
                {
                    "date": "2026-12-28",
                    "time": "18:00",
                    "meal_type": "dinner",
                    "food_name": "晚餐",
                    "grams": "100",
                    "calories_kcal": "1500",
                    "protein_g": "85",
                    "fat_g": "55",
                    "carbs_g": "160",
                    "fiber_g": "8",
                    "source_tier": "estimated",
                    "note": "",
                },
                {
                    "date": "2026-12-29",
                    "time": "10:00",
                    "meal_type": "breakfast",
                    "food_name": "早餐",
                    "grams": "100",
                    "calories_kcal": "1200",
                    "protein_g": "75",
                    "fat_g": "35",
                    "carbs_g": "150",
                    "fiber_g": "12",
                    "source_tier": "estimated",
                    "note": "",
                },
                {
                    "date": "2026-12-29",
                    "time": "18:00",
                    "meal_type": "dinner",
                    "food_name": "晚餐",
                    "grams": "100",
                    "calories_kcal": "1270",
                    "protein_g": "79",
                    "fat_g": "34",
                    "carbs_g": "158",
                    "fiber_g": "13",
                    "source_tier": "estimated",
                    "note": "",
                },
            ],
        )

        report = weekly_review.analyze(DAY)
        by_type = report["diet_7d_avg"]["by_day_type"]
        self.assertEqual(by_type["training"]["days"], 1)
        self.assertEqual(by_type["rest"]["days"], 1)
        # Training day target: 2470 + 290 = 2760 kcal, carbs = 381 g, fat = 69 g
        self.assertEqual(by_type["training"]["avg_target"]["calories_kcal"], 2760.0)
        self.assertEqual(by_type["training"]["avg_delta"]["fat_g"], 41.0)
        self.assertEqual(by_type["training"]["avg_delta"]["carbs_g"], -71.0)
        # Rest day matches target exactly
        self.assertEqual(by_type["rest"]["avg_delta"]["calories_kcal"], 0.0)
        self.assertEqual(by_type["rest"]["avg_delta"]["fiber_g"], 0.0)

    def test_archive_media_uses_resolved_gdrive_shim_path(self) -> None:
        shim = r"C:\shims\gdrive.CMD"
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '{"ok": true}', "")

        with patch.object(archive_media.shutil, "which", return_value=shim), \
             patch.object(archive_media.subprocess, "run", side_effect=fake_run):
            out = archive_media.run_gdrive(["readonly", "quota", "--json"])
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen_cmds, [[shim, "readonly", "quota", "--json"]])


if __name__ == "__main__":
    unittest.main()
