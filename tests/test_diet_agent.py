from __future__ import annotations
import argparse, contextlib, copy, csv, io, json, os, shutil, subprocess, sys, tempfile, time, unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/diet-logger/scripts"
sys.path.insert(0, str(SCRIPTS))
import archive_media, audit_foods, common, log_meal, log_workout, lookup, publish, sync_body_metrics, weekly_review

DAY = "2026-12-28"


def read(path):
    return (
        list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
        if path.exists()
        else []
    )


class DietAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = json.loads(
            (ROOT / "config/profile.json").read_text(encoding="utf-8")
        )
        cls.foods = read(ROOT / "data/my_foods.csv")
        cls.database = read(ROOT / ".agents/skills/diet-logger/data/china_food_db.csv")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.meals_dir = self.root / "data/meals"
        self.meals_dir.mkdir(parents=True)
        self.config = self.root / "config/profile.json"
        self.config.parent.mkdir(parents=True)
        self.profile = copy.deepcopy(self.template)
        self.profile["targets"]["baseline_date"] = "2026-12-01"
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
            self.write(path, headers, [])
        common.CONFIG_PATH = self.config
        common.BODY_METRICS_PATH = self.body
        common.SUPPLEMENTS_PATH = self.sup
        common.WORKOUTS_PATH = self.workouts
        common.MEALS_DIR = self.meals_dir
        common.MY_FOODS_PATH = ROOT / "data/my_foods.csv"
        common.CFCD_DB_PATH = ROOT / ".agents/skills/diet-logger/data/china_food_db.csv"
        log_meal.SUPPLEMENTS_PATH = self.sup
        log_meal.load_profile = common.load_profile
        log_meal.meal_file_for_date = common.meal_file_for_date
        log_workout.WORKOUTS_PATH = self.workouts
        log_workout.load_profile = common.load_profile
        log_workout.get_day_summary = log_meal.get_day_summary
        sync_body_metrics.BODY_METRICS_PATH = self.body
        sync_body_metrics.load_profile = common.load_profile
        sync_body_metrics.save_profile = common.save_profile
        weekly_review.BODY_METRICS_PATH = self.body
        weekly_review.SUPPLEMENTS_PATH = self.sup
        weekly_review.WORKOUTS_PATH = self.workouts
        weekly_review.MEALS_DIR = self.meals_dir
        weekly_review.load_profile = common.load_profile
        weekly_review.save_profile = common.save_profile
        weekly_review.today_beijing_str = lambda: DAY
        fixed = datetime(2026, 12, 28, 18, 0, tzinfo=common.BEIJING_TZ)
        for module in (archive_media, common, log_meal, log_workout, sync_body_metrics, weekly_review):
            if hasattr(module, "now_beijing"):
                module.now_beijing = lambda fixed=fixed: fixed

    @staticmethod
    def write(path, headers, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        common.write_csv_rows(path, headers, data)

    def set_body(self, rows):
        self.write(self.body, common.BODY_METRICS_HEADERS, rows)

    def set_meals(self, rows):
        self.write(self.meals, common.MEAL_HEADERS, rows)

    def set_workouts(self, rows):
        self.write(self.workouts, common.WORKOUT_HEADERS, rows)

    @staticmethod
    def invoke(module, args):
        prior = sys.argv
        out = io.StringIO()
        err = io.StringIO()
        sys.argv = [module.__name__, *args]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    module.main()
                except SystemExit as exc:
                    return exc.code, out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()
        finally:
            sys.argv = prior

    def weight_rows(self, change=0, offsets=range(21), base=70, bf=None):
        start = date.fromisoformat(DAY) - timedelta(days=20)
        return [
            {
                "date": (start + timedelta(days=n)).isoformat(),
                "weight_kg": f"{base+change*n:.3f}",
                "body_fat_pct": "" if bf is None else str(bf),
                "source": "test",
                "recorded_at": "",
            }
            for n in offsets
        ]

    @staticmethod
    def meal_row(day, kind, kcal):
        return {
            "date": day,
            "time": "12:00",
            "meal_type": kind,
            "food_name": "Test meal",
            "grams": "100",
            "calories_kcal": str(kcal),
            "protein_g": "30",
            "fat_g": "20",
            "carbs_g": "40",
            "fiber_g": "8",
            "source_tier": "estimated",
            "note": "",
        }

    def full_days(self, kcal, days=range(4)):
        end = date.fromisoformat(DAY) - timedelta(days=1)
        rows = []
        for n in days:
            day = (end - timedelta(days=n)).isoformat()
            rows.extend(
                (
                    self.meal_row(day, "breakfast", kcal / 2),
                    self.meal_row(day, "lunch", kcal / 2),
                )
            )
        self.set_meals(rows)

    def test_macros_age_privacy_fiber_and_rounding(self):
        p = json.loads((ROOT / "config/profile.json").read_text(encoding="utf-8"))
        self.assertNotIn("birth_date", p["user"])
        self.assertEqual(p["user"]["birth_year"], 2005)
        self.assertEqual(common.calc_age(p["user"], date(2026, 12, 28)), 21)
        self.assertEqual(common.calc_age("2005-09-03", date(2026, 12, 28)), 21)
        no_age = copy.deepcopy(p)
        no_age["user"].pop("birth_year")
        self.assertEqual(
            common.compute_baseline_targets(no_age, 70.1, 17.4)["bmr_kcal"], 1621
        )
        with self.assertRaisesRegex(ValueError, "出生年份或年龄"):
            common.compute_baseline_targets(no_age, 70.1)
        self.assertEqual(
            common.compute_macro_targets(2470, 70.1, p["goal"]),
            {"protein_g": 154, "fat_g": 69, "carbs_g": 308},
        )
        self.assertEqual(
            common.get_effective_targets_for_date(
                DAY,
                p,
                workouts=[
                    {
                        "date": DAY,
                        "workout_type": "pull",
                        "total_sets": "18",
                        "duration_min": "50",
                        "estimated_burn_kcal": "190",
                    }
                ],
            )["effective_targets"]["carbs_g"],
            381,
        )
        self.assertEqual(common.compute_fiber_target_g(2470, p["goal"]), 25)
        self.assertEqual(common.compute_fiber_target_g(2760, p["goal"]), 25)
        self.assertEqual(
            common.compute_fiber_target_g(2760, {"fiber_g_per_1000kcal": 10}), 28
        )
        self.assertEqual((common.round_half_up(2.5), common.round_to_10(25)), (3, 30))

    def test_atomic_write_and_csv_text_sanitizing(self):
        self.assertEqual(
            common.sanitize_csv_text("  上拉\r\n划船\t备注  "), "上拉 划船\t备注"
        )
        path = self.root / "atomic.csv"
        path.write_text("old\n", encoding="utf-8")
        with patch.object(common.os, "replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                common.write_csv_rows(path, ["v"], [{"v": "new"}])
        self.assertEqual(path.read_text(encoding="utf-8"), "old\n")
        self.assertFalse(list(path.parent.glob(".atomic.csv.*.tmp")))

    def test_weight_as_of_legacy_fallback_and_effective_date(self):
        self.set_body(
            [
                {
                    "date": "2026-12-01",
                    "weight_kg": "68",
                    "body_fat_pct": "",
                    "source": "",
                    "recorded_at": "",
                },
                {
                    "date": DAY,
                    "weight_kg": "70.1",
                    "body_fat_pct": "17.4",
                    "source": "",
                    "recorded_at": "",
                },
            ]
        )
        self.assertEqual(common.get_weight_as_of("2026-12-10", self.profile), 68)
        self.assertEqual(common.get_weight_as_of("2026-11-01", self.profile), 68)
        old = copy.deepcopy(self.profile)
        old["goal"].pop("target_mode")
        old["targets"].pop("mode")
        workout = {
            "date": DAY,
            "workout_type": "pull",
            "total_sets": "18",
            "duration_min": "50",
            "estimated_burn_kcal": "190",
            "calorie_bonus_kcal": "290",
        }
        result = common.get_effective_targets_for_date(DAY, old, workouts=[workout])
        self.assertEqual(result["mode"], "legacy_flat")
        self.assertEqual(result["effective_targets"]["calories_kcal"], 2470)
        self.assertTrue(
            common.get_effective_targets_for_date("2026-11-30", self.profile)[
                "is_before_target_effective_date"
            ]
        )

    def test_workout_date_level_extra_survives_deletion(self):
        log_workout.append_workout(
            DAY, "17:00", "pull", "背部", "下拉", 18, 50, 6.5, "light", "训练"
        )
        log_workout.append_workout(
            DAY, "18:00", "pull", "背部", "划船", 18, 50, 6.5, "light", "训练"
        )
        info = common.get_effective_targets_for_date(DAY)
        self.assertEqual(info["workout_adjustment"]["estimated_burn_kcal"], 380)
        self.assertEqual(info["workout_adjustment"]["extra_surplus_kcal"], 100)
        self.assertEqual(info["effective_targets"]["calories_kcal"], 2950)
        log_workout.delete_workout_row(1, DAY)
        info = common.get_effective_targets_for_date(DAY)
        self.assertEqual(info["workout_adjustment"]["extra_surplus_kcal"], 100)
        self.assertEqual(info["effective_targets"]["calories_kcal"], 2760)
        row = read(self.workouts)[0]
        self.assertEqual(
            (row["estimated_burn_kcal"], row["calorie_bonus_kcal"]), ("190", "290")
        )

    def test_split_sets_equal_single_and_invalid_workouts_rejected(self):
        log_workout.append_workout(DAY, "17:00", "pull", "", "", 6, 30, 6, "light", "")
        one = common.get_effective_targets_for_date(DAY)["workout_adjustment"][
            "estimated_burn_kcal"
        ]
        self.set_workouts([])
        log_workout.append_workout(DAY, "17:00", "pull", "", "", 3, 15, 6, "light", "")
        log_workout.append_workout(DAY, "18:00", "pull", "", "", 3, 15, 6, "light", "")
        split = common.get_effective_targets_for_date(DAY)["workout_adjustment"][
            "estimated_burn_kcal"
        ]
        self.assertEqual((one, split), (60, 60))
        self.set_workouts([])
        for sets, duration in ((-1, 20), (3, -1), (0, 0)):
            with self.subTest(sets=sets, duration=duration), self.assertRaises(
                ValueError
            ):
                log_workout.append_workout(
                    DAY, "17:00", "pull", "", "", sets, duration, None, "light", ""
                )
        with self.assertRaises(ValueError):
            log_workout.append_workout(
                DAY, "17:00", "cardio", "", "", 0, None, None, "light", ""
            )
        with self.assertRaises(ValueError):
            log_workout.append_workout(
                DAY, "17:00", "pull", "", "", 1, 5, 10.1, "light", ""
            )
        _, energy = log_workout.append_workout(
            DAY, "17:00", "pull", "", "", 18, 180, 6.5, "light", ""
        )
        self.assertTrue(energy["warnings"])
        self.assertEqual(energy["duration_source"], "reported")

    def test_historical_workout_delete_mismatch_mutex_and_duplicate(self):
        self.set_body(
            [
                {
                    "date": "2026-12-01",
                    "weight_kg": "68",
                    "body_fat_pct": "",
                    "source": "",
                    "recorded_at": "",
                },
                {
                    "date": DAY,
                    "weight_kg": "70.1",
                    "body_fat_pct": "17.4",
                    "source": "",
                    "recorded_at": "",
                },
            ]
        )
        _, energy = log_workout.append_workout(
            "2026-12-05", "12:00", "pull", "", "", 7, 30, 6, "light", ""
        )
        self.assertEqual(
            energy["estimated_burn_kcal"],
            common.round_to_10(7 * 12.5 * (68 / 70) * 0.85),
        )
        self.set_workouts(
            [
                {
                    "date": DAY,
                    "time": "17:00",
                    "workout_type": "pull",
                    "intensity": "light",
                    "target_muscles": "",
                    "exercises": "",
                    "total_sets": "18",
                    "duration_min": "50",
                    "duration_source": "reported",
                    "raw_burn_kcal": "190",
                    "estimated_rpe": "6.5",
                    "estimated_burn_kcal": "190",
                    "calorie_bonus_kcal": "290",
                    "note": "",
                }
            ]
        )
        code, _, err = self.invoke(
            log_workout, ["--date", "2026-12-27", "--delete-row", "1"]
        )
        self.assertNotEqual(code, 0)
        self.assertIn(DAY, err)
        self.assertNotEqual(
            self.invoke(log_workout, ["--show-date", DAY, "--type", "pull"])[0], 0
        )
        args = [
            "--date",
            DAY,
            "--time",
            "17:00",
            "--type",
            "pull",
            "--sets",
            "18",
            "--duration",
            "50",
            "--intensity",
            "light",
        ]
        self.assertNotEqual(self.invoke(log_workout, args)[0], 0)
        self.assertEqual(len(read(self.workouts)), 1)

    def test_meal_validation_tier_time_duplicate_and_fiber(self):
        missing = [{"food_name": "缺宏量", "grams": 100, "source_tier": "estimated"}]
        self.assertNotEqual(
            self.invoke(log_meal, ["--date", DAY, "--items-json", json.dumps(missing)])[
                0
            ],
            0,
        )
        self.assertEqual(read(self.meals), [])
        item = {
            "food_name": "测试餐",
            "grams": 100,
            "kcal_100g": 120,
            "protein_100g": 10,
            "fat_100g": 5,
            "carbs_100g": 15,
            "fiber_100g": 4,
            "tier": "tier1_personal",
        }
        code, out, _ = self.invoke(
            log_meal,
            ["--date", DAY, "--time", "07:30", "--items-json", json.dumps([item])],
        )
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["meal_added"][0]["meal_type"], "breakfast")
        self.assertEqual(result["meal_added"][0]["source_tier"], "tier1_personal")
        self.assertEqual(result["meal_added"][0]["fiber_g"], "4.0")
        self.assertEqual(result["summary"]["target_progress"]["target_fiber_g"], 25)
        self.assertEqual(result["summary"]["target_progress"]["remaining_fiber_g"], 21)
        self.assertNotEqual(
            self.invoke(
                log_meal,
                ["--date", DAY, "--time", "07:30", "--items-json", json.dumps([item])],
            )[0],
            0,
        )
        self.assertEqual(len(read(self.meals)), 1)

    def test_meal_date_atomic_failure_mutual_exclusion_and_creatine(self):
        self.set_meals([self.meal_row(DAY, "breakfast", 200)])
        with self.assertRaisesRegex(ValueError, DAY):
            log_meal.edit_row(read(self.meals), "2026-12-27", 1, 100, "")
        self.assertNotEqual(
            self.invoke(log_meal, ["--show-date", "2026-12-27", "--items-json", "[]"])[
                0
            ],
            0,
        )
        item = {
            "food_name": "atomic",
            "grams": 100,
            "calories_kcal": 120,
            "protein_g": 10,
            "fat_g": 5,
            "carbs_g": 15,
            "source_tier": "estimated",
        }
        before = len(read(self.meals))
        self.assertNotEqual(
            self.invoke(
                log_meal,
                ["--date", DAY, "--items-json", json.dumps([item]), "--creatine", "0"],
            )[0],
            0,
        )
        self.assertEqual(len(read(self.meals)), before)
        code, out, _ = self.invoke(log_meal, ["--date", DAY, "--creatine", "5"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["summary"]["creatine_logged_g"], 5)
        self.assertNotEqual(
            self.invoke(log_meal, ["--date", DAY, "--creatine", "5"])[0], 0
        )
        code, out, _ = self.invoke(log_meal, ["--date", DAY, "--creatine", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["summary"]["creatine_logged_g"], 7)
        code, out, _ = self.invoke(log_meal, ["--date", DAY, "--set-creatine", "5"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["summary"]["creatine_logged_g"], 5)

    def test_body_batch_requires_dates_and_rejects_same_day_duplicates(self):
        with self.assertRaisesRegex(ValueError, "必须明确提供 date"):
            sync_body_metrics.sync_batch([{"weight_kg": 71}])
        with self.assertRaisesRegex(ValueError, "重复"):
            sync_body_metrics.sync_batch(
                [{"date": DAY, "weight_kg": 70}, {"date": DAY, "weight_kg": 71}]
            )
        self.assertEqual(read(self.body), [])
        code, out, _ = self.invoke(sync_body_metrics, ["--weight", "71"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["latest_record"]["date"], DAY)

    def test_review_config_threshold_bia_and_irregular_ols(self):
        self.set_body(self.weight_rows(0.015, bf=17.4))
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "slightly_slow")
        self.assertIn("略低于目标下限", report["recommendation"]["reason"])
        self.assertNotIn("理想区间", report["recommendation"]["reason"])
        dense_rows = self.weight_rows(0.04)
        dense = weekly_review.weight_trend(
            [
                (date.fromisoformat(r["date"]), float(r["weight_kg"]))
                for r in dense_rows
            ],
            date.fromisoformat(DAY),
        )
        offsets = [0, 1, 3, 5, 7, 9, 10, 12, 14, 16, 18, 20]
        sparse_rows = self.weight_rows(0.04, offsets=offsets)
        sparse = weekly_review.weight_trend(
            [
                (date.fromisoformat(r["date"]), float(r["weight_kg"]))
                for r in sparse_rows
            ],
            date.fromisoformat(DAY),
        )
        self.assertAlmostEqual(dense["weekly_change_kg"], 0.28, places=6)
        self.assertAlmostEqual(
            sparse["weekly_change_kg"], dense["weekly_change_kg"], places=6
        )
        self.assertAlmostEqual(
            sparse["weekly_change_pct"], dense["weekly_change_pct"], places=6
        )
        for row in dense_rows:
            row["body_fat_pct"] = "16.3" if row["date"] < "2026-12-21" else "17.4"
        self.set_body(dense_rows)
        report = weekly_review.analyze(DAY)
        self.assertGreater(report["body_trend"]["body_fat_14d_change_pct_pt"], 0.4)
        self.assertEqual(report["recommendation"]["status"], "slightly_fast")
        self.assertEqual(report["recommendation"]["delta_kcal"], 0)

    def test_review_filters_partial_days_and_gates_actual_adherence(self):
        self.set_body(self.weight_rows(0))
        self.set_meals([self.meal_row("2026-12-27", "breakfast", 200)])
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["diet_7d_avg"]["complete_logged_days"], 0)
        self.assertEqual(report["diet_7d_avg"]["excluded_incomplete_days"], 1)
        self.full_days(2100)
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "under_eating_target")
        self.assertEqual(report["recommendation"]["delta_kcal"], 0)
        self.set_body(self.weight_rows(0.06))
        self.full_days(2700)
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "over_eating_target")
        self.assertEqual(report["recommendation"]["delta_kcal"], 0)

    def test_review_creatine_watch_macro_reanchor_and_nonbulk(self):
        self.set_body(self.weight_rows(0.06))
        self.full_days(2470)
        self.write(
            self.sup,
            common.SUPPLEMENTS_HEADERS,
            [{"date": "2026-12-27", "creatine_g": "5", "note": ""}],
        )
        self.assertEqual(
            weekly_review.analyze(DAY)["recommendation"]["status"],
            "creatine_water_retention_watch",
        )
        self.write(self.sup, common.SUPPLEMENTS_HEADERS, [])
        self.set_body(self.weight_rows(0.025, base=74.1))
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "macro_reanchor_suggested")
        suggested = report["recommendation"]["suggested_targets"]
        self.assertEqual(
            suggested["calories_kcal"], self.profile["targets"]["calories_kcal"]
        )
        self.assertGreaterEqual(
            abs(suggested["protein_g"] - self.profile["targets"]["protein_g"]), 3
        )
        self.profile["goal"]["phase"] = "cut"
        self.config.write_text(json.dumps(self.profile), encoding="utf-8")
        self.assertEqual(
            weekly_review.analyze(DAY)["recommendation"]["status"],
            "manual_review_required",
        )

    def test_review_apply_is_idempotent_and_tdee_stays_separate(self):
        self.set_body(self.weight_rows(0))
        self.full_days(2470)
        args = ["--ref-date", DAY, "--apply-suggested"]
        code, out, err = self.invoke(weekly_review, args)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["applied"])
        current = json.loads(self.config.read_text(encoding="utf-8"))["targets"][
            "calories_kcal"
        ]
        code, out, err = self.invoke(weekly_review, args)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out)["recommendation"]["status"], "already_applied_recently"
        )
        profile = common.load_profile()
        profile["targets"]["baseline_date"] = "2026-12-01"
        common.save_profile(profile)
        self.set_body(self.weight_rows(0.02))
        self.set_workouts(
            [
                {
                    "date": "2026-12-25",
                    "time": "17:00",
                    "workout_type": "pull",
                    "intensity": "light",
                    "target_muscles": "",
                    "exercises": "",
                    "total_sets": "18",
                    "duration_min": "50",
                    "duration_source": "reported",
                    "raw_burn_kcal": "190",
                    "estimated_rpe": "6.5",
                    "estimated_burn_kcal": "190",
                    "calorie_bonus_kcal": "290",
                    "note": "",
                }
            ]
        )
        self.full_days(2470)
        report = weekly_review.analyze(DAY)
        trend = report["body_trend"]
        diet = report["diet_7d_avg"]
        self.assertEqual(
            trend["estimated_observed_rest_tdee_kcal"],
            common.round_half_up(
                trend["estimated_observed_avg_tdee_kcal"]
                - diet["avg_training_burn_kcal"]
            ),
        )
        self.assertEqual(report["current_targets"]["estimated_rest_tdee_kcal"], 2269)
        self.assertEqual(report["current_targets"]["calories_kcal"], current)

    def test_review_cooldown_requires_seven_calendar_days_and_three_weigh_ins(self):
        # 5 calendar days elapsed even with 5 weigh-ins -> still blocked
        self.profile["targets"]["last_review_applied_ref_date"] = "2026-12-23"
        self.config.write_text(json.dumps(self.profile), encoding="utf-8")
        self.set_body(self.weight_rows(0))
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "already_applied_recently")

        # 8 calendar days elapsed but only 2 new weigh-ins -> still blocked
        self.profile["targets"]["last_review_applied_ref_date"] = "2026-12-20"
        self.config.write_text(json.dumps(self.profile), encoding="utf-8")
        self.set_body(
            [
                {
                    "date": day,
                    "weight_kg": "70.1",
                    "body_fat_pct": "17.4",
                    "source": "test",
                    "recorded_at": "",
                }
                for day in ("2026-12-24", "2026-12-28")
            ]
        )
        report = weekly_review.analyze(DAY)
        self.assertEqual(report["recommendation"]["status"], "already_applied_recently")

        # 8 calendar days elapsed and 3 new weigh-ins (on a 21-day span) -> allowed
        offsets = [0, 2, 4, 6, 8, 10, 12, 14, 17, 20]
        self.set_body(self.weight_rows(0.02, offsets=offsets))
        self.full_days(2470)
        report = weekly_review.analyze(DAY)
        self.assertNotEqual(
            report["recommendation"]["status"], "already_applied_recently"
        )

    def test_historical_review_filters_future_body_supplement_workout(self):
        self.set_body(
            [
                {
                    "date": "2026-12-10",
                    "weight_kg": "70",
                    "body_fat_pct": "16",
                    "source": "",
                    "recorded_at": "",
                },
                {
                    "date": "2026-12-20",
                    "weight_kg": "70.2",
                    "body_fat_pct": "16.2",
                    "source": "",
                    "recorded_at": "",
                },
                {
                    "date": DAY,
                    "weight_kg": "74",
                    "body_fat_pct": "30",
                    "source": "",
                    "recorded_at": "",
                },
            ]
        )
        self.write(
            self.sup,
            common.SUPPLEMENTS_HEADERS,
            [{"date": DAY, "creatine_g": "5", "note": ""}],
        )
        self.set_workouts(
            [
                {
                    "date": DAY,
                    "time": "17:00",
                    "workout_type": "pull",
                    "intensity": "light",
                    "target_muscles": "",
                    "exercises": "",
                    "total_sets": "18",
                    "duration_min": "50",
                    "duration_source": "reported",
                    "raw_burn_kcal": "190",
                    "estimated_rpe": "6.5",
                    "estimated_burn_kcal": "190",
                    "calorie_bonus_kcal": "290",
                    "note": "",
                }
            ]
        )
        report = weekly_review.analyze("2026-12-20")
        self.assertEqual(report["body_trend"]["latest_date"], "2026-12-20")
        self.assertEqual(report["body_trend"]["latest_weight_kg"], 70.2)
        self.assertEqual(report["body_trend"]["latest_record_body_fat_pct"], 16.2)
        self.assertIsNone(report["first_creatine_date"])
        self.assertEqual(report["workouts_7d"]["session_count"], 0)

    def test_lookup_food_cache_database_and_real_read_only_smoke(self):
        for query in ("脱脂牛奶", "低脂牛奶", "麦当劳牛奶", "牛奶巧克力"):
            result = lookup.search_food(query)
            self.assertFalse(
                any(r["name"] == "山姆无乳糖全脂牛奶" for r in result["tier1_personal"])
            )
        beef = lookup.search_food("牛肉")
        self.assertFalse(beef["tier1_personal"])
        self.assertIn("瘦，fat3g", beef["tier2_cfcd"][0]["name"])
        self.assertEqual(lookup._normalize_name("香蕉［甘蕉］"), "香蕉")
        self.assertEqual(lookup._normalize_name("鸡蛋（代表值）"), "鸡蛋")
        self.assertEqual(lookup._normalize_name("苹果[红富士]"), "苹果")
        banana = lookup.search_food("香蕉")
        self.assertEqual(banana["tier2_cfcd"][0]["name"], "香蕉［甘蕉］")
        self.assertTrue(
            any(
                r["name"] == "香蕉［甘蕉］"
                for r in lookup.search_food("甘蕉")["tier2_cfcd"]
            )
        )
        self.assertEqual(
            lookup.search_food("葡萄柚")["tier2_cfcd"][0]["name"], "葡萄柚［西柚］"
        )
        self.assertTrue(
            any(
                "栗子" in r["name"]
                for r in lookup.search_food("板栗")["tier2_cfcd"][:2]
            )
        )
        self.assertIn("edible_pct", banana["tier2_cfcd"][0])
        self.assertIn("data_warning", lookup.search_food("蜂王浆")["tier2_cfcd"][0])
        self.assertEqual(
            next(r for r in self.database if r["name"] == "牛肉干")["state_hint"],
            "熟食/即食",
        )
        self.assertEqual(
            next(r for r in self.database if r["name"] == "猪肉脯")["state_hint"],
            "熟食/即食",
        )
        milk = next(r for r in self.foods if r["name"] == "山姆无乳糖全脂牛奶")
        self.assertNotIn("牛奶", milk["aliases"].split("|"))
        self.assertIn("每100mL", milk["notes"])
        self.assertFalse(any(r["name"] == "一水肌酸" for r in self.foods))
        self.assertIn(
            "一水肌酸",
            next(r for r in self.foods if r["name"] == "奥普帝蒙肌酸粉")[
                "aliases"
            ].split("|"),
        )
        creatine = lookup.search_food("一水肌酸")
        self.assertTrue(
            any(r["name"] == "奥普帝蒙肌酸粉" for r in creatine["tier1_personal"])
        )
        for row in self.foods:
            if row["source"] == "web_official":
                self.assertTrue(lookup.strip_audit_tags(row["notes"]).strip())
        custom_foods = self.root / "foods.csv"
        with patch.object(lookup, "MY_FOODS_PATH", custom_foods):
            code, _, err = self.invoke(
                lookup, ["--add-personal", "--name", "测试食品", "--kcal", "nan"]
            )
            self.assertNotEqual(code, 0)
            self.assertIn("有限非负数", err)
            self.assertFalse(custom_foods.exists())
            code, out, _ = self.invoke(
                lookup,
                [
                    "--add-personal",
                    "--name",
                    "测试食品",
                    "--kcal",
                    "120",
                    "--protein",
                    "10",
                    "--fat",
                    "5",
                    "--carbs",
                    "15",
                ],
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["food"]["name"], "测试食品")
        cmds = [
            [sys.executable, "-B", str(SCRIPTS / "log_meal.py"), "--show-date", DAY],
            [sys.executable, "-B", str(SCRIPTS / "log_workout.py"), "--show-date", DAY],
            [sys.executable, "-B", str(SCRIPTS / "weekly_review.py")],
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "lookup.py"),
                "脱脂牛奶",
                "牛肉",
                "香蕉",
            ],
        ]
        results = [
            subprocess.run(
                cmd,
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=True,
                encoding="utf-8",
            )
            for cmd in cmds
        ]
        meal = json.loads(results[0].stdout)["summary"]
        self.assertEqual(meal["target_progress"]["target_protein_g"], 154)
        self.assertEqual(meal["target_progress"]["target_fat_g"], 69)
        self.assertEqual(meal["target_progress"]["target_carbs_g"], 381)
        self.assertEqual(meal["target_progress"]["target_fiber_g"], 25)
        self.assertEqual(
            json.loads(results[1].stdout)["summary"]["workout_adjustment"][
                "total_bonus_kcal"
            ],
            290,
        )
        self.assertTrue(json.loads(results[2].stdout)["ok"])
        self.assertEqual(len(json.loads(results[3].stdout)["results"]), 3)

    @staticmethod
    def _private_folder_info(fid: str, name: str, parent: str = "root", **overrides) -> dict:
        info = {
            "id": fid,
            "name": name,
            "mimeType": archive_media.FOLDER_MIME,
            "parents": [parent],
            "shared": False,
            "trashed": False,
            "owners": [{"me": True, "permissionId": "owner_perm_1"}],
            "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
        }
        info.update(overrides)
        return info

    def test_archive_media_magic_bytes_dedupe_mixed_batch_and_cross_month(self):
        # Strictly magic-byte detection; placeholder .png suffix on non-image must fail
        jpg_bytes = b"\xff\xd8\xff\xdb\x00\x43\x00" + b"meal-photo-bytes"
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"label-photo-bytes"
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBP" + b"body-photo-bytes"
        heic_bytes = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
        self.assertEqual(archive_media.detect_image_format(jpg_bytes), (".jpg", "image/jpeg"))
        self.assertEqual(archive_media.detect_image_format(png_bytes), (".png", "image/png"))
        self.assertEqual(archive_media.detect_image_format(webp_bytes), (".webp", "image/webp"))
        self.assertEqual(archive_media.detect_image_format(heic_bytes), (".heic", "image/heic"))
        with self.assertRaises(archive_media.ArchiveError) as empty_ctx:
            archive_media.detect_image_format(b"")
        self.assertEqual(empty_ctx.exception.code, "EMPTY_FILE")
        with self.assertRaises(archive_media.ArchiveError) as bad_ctx:
            archive_media.detect_image_format(b"plain text disguised as png")
        self.assertEqual(bad_ctx.exception.code, "UNSUPPORTED_FORMAT")

        p_meal = self.root / "image.png"  # JPEG bytes under .png upload placeholder name
        p_label = self.root / "label.dat"
        p_body = self.root / "tanita.bin"
        p_fake = self.root / "corrupt.png"
        p_meal.write_bytes(jpg_bytes)
        p_label.write_bytes(png_bytes)
        p_body.write_bytes(webp_bytes)
        p_fake.write_bytes(b"not an image at all")

        calls: list[list[str]] = []
        folders: dict[tuple[str, str], list[dict]] = {}
        folder_infos: dict[str, dict] = {}
        files_by_folder: dict[str, list[dict]] = {}
        staged_parents: list[Path] = []
        next_id = iter(f"drv_id_{i}" for i in range(1, 50))

        def fake_run(cmd, **_kwargs):
            args = cmd[1:]
            calls.append(args)
            if args[:2] == ["readonly", "search"]:
                parent = args[args.index("--parent-id") + 1]
                name = args[args.index("--name-exact") + 1]
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps(folders.get((parent, name), [])), ""
                )
            if args[:2] == ["readonly", "info"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps(folder_infos[args[2]]), ""
                )
            if args[:2] == ["readonly", "ls"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps(files_by_folder.get(args[2], [])), ""
                )
            if args[:2] == ["mutate", "mkdir"]:
                name = args[2]
                parent = args[args.index("--parent") + 1] if "--parent" in args else "root"
                fid = next(next_id)
                entry = {"id": fid, "name": name, "mimeType": archive_media.FOLDER_MIME}
                folders.setdefault((parent, name), []).append(entry)
                folder_infos[fid] = self._private_folder_info(fid, name, parent)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(entry), "")
            if args[:2] == ["mutate", "upload"]:
                staged = Path(args[2])
                staged_parents.append(staged.parent.resolve())
                self.assertTrue(staged.exists())
                parent = args[args.index("--parent") + 1]
                mime = args[args.index("--mime-type") + 1]
                fid = next(next_id)
                entry = {"id": fid, "name": staged.name, "mimeType": mime}
                files_by_folder.setdefault(parent, []).append(entry)
                return subprocess.CompletedProcess(cmd, 0, json.dumps(entry), "")
            raise AssertionError(f"unexpected gdrive args: {args}")

        items = [
            {"path": str(p_meal), "kind": "lunch", "date": "2026-12-30", "time": "12:15"},
            {"path": str(p_label), "kind": "label", "date": "2026-12-30", "time": "12:15"},
            # Same-batch duplicate of p_meal at a later minute -> skipped via full SHA-256
            {"path": str(p_meal), "kind": "lunch", "date": "2026-12-30", "time": "12:17"},
            # Cross-month backfill
            {"path": str(p_body), "kind": "body", "date": "2026-11-30", "time": "08:05"},
            # Disguised non-image .png -> fails local magic-byte validation without affecting valid items
            {"path": str(p_fake), "kind": "snack", "date": "2026-12-30", "time": "15:00"},
        ]
        env_clean = {k: v for k, v in archive_media.os.environ.items() if k != "DIET_DRIVE_ROOT_ID"}
        with patch.dict(archive_media.os.environ, env_clean, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fake_run):
            code, out, err = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--items-json", json.dumps(items)]
            )
        self.assertEqual(code, 1, err)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertEqual(
            res["summary"],
            {"total": 5, "uploaded": 3, "duplicate_skipped": 1, "dry_run": 0, "unknown": 0, "failed": 1},
        )
        self.assertRegex(
            res["results"][0]["drive_path"],
            r"^DietAgent/2026-12/2026-12-30_1215_lunch_[0-9a-f]{16}\.jpg$",
        )
        self.assertEqual(res["results"][0]["detected_mime"], "image/jpeg")
        self.assertTrue(res["results"][1]["drive_path"].endswith(".png"))
        self.assertEqual(res["results"][2]["status"], "duplicate_skipped")
        self.assertEqual(res["results"][2]["drive_path"], res["results"][0]["drive_path"])
        self.assertTrue(res["results"][3]["drive_path"].startswith("DietAgent/2026-11/2026-11-30_0805_body_"))
        self.assertTrue(res["results"][3]["drive_path"].endswith(".webp"))
        self.assertEqual(res["results"][4]["error_code"], "UNSUPPORTED_FORMAT")
        # Output never leaks Drive folder/file IDs or URLs
        self.assertNotIn("drv_id_", out)
        self.assertNotIn("drive.google.com", out)
        # Month listing via readonly ls happened once per touched month (2026-12 and 2026-11)
        ls_calls = [c for c in calls if c[:2] == ["readonly", "ls"]]
        self.assertEqual(len(ls_calls), 2)
        # Staging happened strictly outside the Git repository and temp dirs were cleaned up
        for sp in staged_parents:
            self.assertFalse(sp.is_relative_to(ROOT.resolve()))
            self.assertFalse(sp.exists())

        # Inject a same-hash non-image file and a legacy 8-char archived image into 2026-12
        dec_id = folders[(folders[("root", "DietAgent")][0]["id"], "2026-12")][0]["id"]
        other_jpg = b"\xff\xd8\xff\xe0" + b"unique-photo-with-txt-collision"
        other_path = self.root / "other.jpg"
        other_path.write_bytes(other_jpg)
        other_h16 = archive_media.hashlib.sha256(other_jpg).hexdigest()[:16]
        legacy_jpg = b"\xff\xd8\xff\xe0" + b"legacy-8char-photo"
        legacy_path = self.root / "legacy.jpg"
        legacy_path.write_bytes(legacy_jpg)
        legacy_h8 = archive_media.hashlib.sha256(legacy_jpg).hexdigest()[:8]
        files_by_folder[dec_id].extend(
            [
                {"id": "txt_1", "name": f"notes_{other_h16}.txt", "mimeType": "text/plain"},
                {
                    "id": "leg_1",
                    "name": f"2026-12-29_0900_breakfast_{legacy_h8}.jpg",
                    "mimeType": "image/jpeg",
                },
            ]
        )

        # Cross-session re-run at a different minute:
        # - p_meal deduplicates via full readonly ls (no prefix-search bug!)
        # - legacy_path deduplicates against legacy 8-char archive name
        # - other_path is NOT falsely skipped by notes_<hash>.txt
        items2 = [
            {"path": str(p_meal), "kind": "lunch", "date": "2026-12-30", "time": "12:25"},
            {"path": str(legacy_path), "kind": "breakfast", "date": "2026-12-30", "time": "09:10"},
            {"path": str(other_path), "kind": "dinner", "date": "2026-12-30", "time": "19:00"},
        ]
        with patch.dict(archive_media.os.environ, env_clean, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fake_run):
            code2, out2, err2 = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--items-json", json.dumps(items2)]
            )
        self.assertEqual(code2, 0, err2)
        res2 = json.loads(out2)
        self.assertEqual(res2["summary"]["duplicate_skipped"], 2)
        self.assertEqual(res2["summary"]["uploaded"], 1)
        self.assertEqual(res2["results"][0]["drive_path"], res["results"][0]["drive_path"])
        self.assertEqual(
            res2["results"][1]["drive_path"],
            f"DietAgent/2026-12/2026-12-29_0900_breakfast_{legacy_h8}.jpg",
        )
        self.assertEqual(res2["results"][2]["status"], "uploaded")

    def test_archive_media_privacy_malformed_concurrency_timeout_and_sanitization(self):
        img = self.root / "pic.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0" + b"abc")
        img2 = self.root / "pic2.jpg"
        img2.write_bytes(b"\xff\xd8\xff\xe0" + b"def")
        env_clean = {k: v for k, v in archive_media.os.environ.items() if k != "DIET_DRIVE_ROOT_ID"}

        # 1. Dry-run never invokes subprocess.run
        with patch.dict(archive_media.os.environ, env_clean, clear=True), \
             patch.object(archive_media.subprocess, "run") as mocked_run:
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", "--dry-run", str(img)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["results"][0]["status"], "dry_run")
        self.assertEqual(mocked_run.call_count, 0)

        # 2. Missing gdrive CLI fails cleanly with controlled error code
        with patch.dict(archive_media.os.environ, env_clean, clear=True), \
             patch.object(archive_media.shutil, "which", return_value=None):
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["error_code"], "CLI_NOT_FOUND")

        # 3. Privacy checks reject shared folder, non-owner permission, trashed folder, wrong parent
        root_info_shared = self._private_folder_info("r_shared", "DietAgent", shared=True)
        root_info_anyone = self._private_folder_info(
            "r_any",
            "DietAgent",
            permissions=[
                {"id": "owner_perm_1", "role": "owner", "type": "user"},
                {"id": "anyoneWithLink", "role": "reader", "type": "anyone"},
            ],
        )
        root_info_trashed = self._private_folder_info("r_trash", "DietAgent", trashed=True)
        root_info_not_folder = self._private_folder_info("r_pdf", "DietAgent", mimeType="application/pdf")
        for bad_id, bad_info, expected_code in (
            ("r_shared", root_info_shared, "FOLDER_NOT_PRIVATE"),
            ("r_any", root_info_anyone, "FOLDER_NOT_PRIVATE"),
            ("r_trash", root_info_trashed, "FOLDER_TRASHED"),
            ("r_pdf", root_info_not_folder, "INVALID_FOLDER"),
        ):
            with self.subTest(bad_id=bad_id), \
                 patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": bad_id}, clear=True), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(
                     archive_media.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["gdrive"], 0, json.dumps(bad_info), ""),
                 ) as mocked:
                code, out, _ = self.invoke(
                    archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img)]
                )
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["results"][0]["error_code"], expected_code)
            self.assertEqual(mocked.call_count, 1)

        # Wrong parent on month folder is rejected before listing or uploading
        root_ok = self._private_folder_info("r_ok", "DietAgent")
        bad_parent_month = self._private_folder_info("m_wrong", "2026-12", parent="other_root")
        wrong_parent_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_wrong", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(bad_parent_month), ""),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=wrong_parent_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img)]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["error_code"], "INVALID_FOLDER")
        self.assertEqual(mocked.call_count, 3)

        # 4. Malformed search/ls responses (null, empty, {}, [{}], bad JSON) never trigger mkdir or upload
        for raw_bad in ("null", "", "{}", "[{}]", "{bad json"):
            with self.subTest(raw_bad=raw_bad), \
                 patch.dict(archive_media.os.environ, env_clean, clear=True), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(
                     archive_media.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["gdrive"], 0, raw_bad, ""),
                 ) as mocked:
                code, out, _ = self.invoke(
                    archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img)]
                )
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["results"][0]["error_code"], "INVALID_RESPONSE")
            self.assertEqual(mocked.call_count, 1)

        # 5. Post-mkdir concurrent duplicate month folder aborts safely with zero uploads
        dup_months = [
            {"id": "m1", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME},
            {"id": "m2", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME},
        ]
        conc_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),  # info root
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),  # search month -> empty
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(dup_months[0]), ""),  # mkdir -> m1
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(dup_months), ""),  # post-mkdir search -> 2!
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=conc_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img)]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["error_code"], "DUPLICATE_FOLDER")
        self.assertEqual(mocked.call_count, 4)

        # 6. Same-batch duplicate where first upload times out -> upload called ONCE, both marked unknown
        month_ok = self._private_folder_info("m_ok", "2026-12", parent="r_ok")
        timeout_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),  # info root
            subprocess.CompletedProcess(["gdrive"], 1, "", "context deadline exceeded"),  # transient month search
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),  # retry month search succeeds
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),  # info month
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),  # ls month -> empty
            subprocess.TimeoutExpired(["gdrive", "mutate", "upload"], 5),  # first upload times out
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=timeout_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media,
                [
                    "--strict-privacy",
                    "--dedupe",
                    "--no-cache",
                    "--kind",
                    "dinner",
                    "--timeout",
                    "5",
                    "--budget",
                    "15",
                    str(img),
                    str(img),
                ],
            )
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertEqual(res["summary"]["unknown"], 2)
        self.assertEqual(res["results"][0]["error_code"], "UPLOAD_TIMEOUT_UNKNOWN")
        self.assertEqual(res["results"][1]["error_code"], "DUPLICATE_OF_UNKNOWN_UPLOAD")
        self.assertEqual(mocked.call_count, 6)

        # 7. CLI stderr containing fake Drive ID/URL is NEVER echoed; RATE_LIMITED short-circuits batch
        leaky_err = "googleapi: Error 403: rateLimitExceeded on https://drive.google.com/folders/SECRET_FOLDER_XYZ"
        rate_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 1, "", leaky_err),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=rate_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img), str(img2)]
            )
        self.assertEqual(code, 1)
        self.assertNotIn("SECRET_FOLDER_XYZ", out)
        self.assertNotIn("drive.google.com", out)
        res_rate = json.loads(out)
        self.assertEqual(res_rate["results"][0]["error_code"], "RATE_LIMITED")
        self.assertEqual(res_rate["results"][1]["error_code"], "RATE_LIMITED")
        # Second item short-circuited without calling gdrive again
        self.assertEqual(mocked.call_count, 5)

        # 8. Plain-text mutate mkdir & mutate upload succeed; exit-0 error JSON fails; in-repo temp rejected
        plain_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, "Created folder 2026-12\n", ""),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, "Uploaded file ok\n", ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"error": "failed silently"}), ""),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=plain_seq):
            code, out, err = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img), str(img2)]
            )
        self.assertEqual(code, 1, err)
        res_plain = json.loads(out)
        self.assertEqual(res_plain["results"][0]["status"], "uploaded")
        self.assertEqual(res_plain["results"][1]["error_code"], "GDRIVE_ERROR")

        # 9. In-repo staging path is rejected before any image bytes are written (end-to-end via upload_bytes)
        in_repo_dir = ROOT / ".tmp_forbidden_stage_test"
        with patch.object(archive_media.tempfile, "mkdtemp", return_value=str(in_repo_dir)), \
             patch.object(archive_media.shutil, "rmtree") as mocked_rmtree, \
             patch.object(archive_media.subprocess, "run") as mocked_upload:
            with self.assertRaises(archive_media.ArchiveError) as repo_ctx:
                archive_media.upload_bytes(
                    b"\xff\xd8\xff\xe0abc", "2026-12-30_1200_lunch_0123456789abcdef.jpg", "m_ok", "image/jpeg",
                    timeout=5, deadline=None,
                )
        self.assertEqual(repo_ctx.exception.code, "STAGING_IN_REPO")
        self.assertFalse(in_repo_dir.exists())
        self.assertEqual(mocked_upload.call_count, 0)
        self.assertEqual(mocked_rmtree.call_count, 1)

    def test_archive_media_round2_hardening_regressions(self):
        img1 = self.root / "p1.jpg"
        img2 = self.root / "p2.jpg"
        img3 = self.root / "p3.jpg"
        img1.write_bytes(b"\xff\xd8\xff\xe0" + b"img-one")
        img2.write_bytes(b"\xff\xd8\xff\xe0" + b"img-two")
        img3.write_bytes(b"\xff\xd8\xff\xe0" + b"img-three")
        env_clean = {k: v for k, v in archive_media.os.environ.items() if k != "DIET_DRIVE_ROOT_ID"}
        root_ok = self._private_folder_info("r_ok", "DietAgent")
        month_ok = self._private_folder_info("m_ok", "2026-12", parent="r_ok")

        # 1. Missing owner permissionId, missing perm id, multiple owners, and wrong root name on DIET_DRIVE_ROOT_ID
        bad_roots = [
            ("missing_owner_pid", self._private_folder_info("r1", "DietAgent", owners=[{"me": True}]), "FOLDER_NOT_PRIVATE"),
            (
                "missing_both_pids",
                self._private_folder_info(
                    "r2", "DietAgent", owners=[{"me": True}], permissions=[{"role": "owner", "type": "user"}]
                ),
                "FOLDER_NOT_PRIVATE",
            ),
            (
                "two_owners",
                self._private_folder_info(
                    "r3", "DietAgent", owners=[{"me": True, "permissionId": "owner_perm_1"}, {"me": True, "permissionId": "p2"}]
                ),
                "FOLDER_NOT_PRIVATE",
            ),
            ("wrong_root_name", self._private_folder_info("r4", "OtherArchive"), "INVALID_FOLDER"),
        ]
        for label, info, expected_code in bad_roots:
            with self.subTest(case=label), \
                 patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": info["id"]}, clear=True), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(
                     archive_media.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["gdrive"], 0, json.dumps(info), ""),
                 ) as mocked:
                code, out, _ = self.invoke(
                    archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1)]
                )
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["results"][0]["error_code"], expected_code)
            self.assertEqual(mocked.call_count, 1)

        # 2. Permissions fallback via `readonly permissions` (both pass when private and reject when extra share)
        root_no_perms = {k: v for k, v in root_ok.items() if k != "permissions"}
        fallback_ok_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_no_perms), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "owner_perm_1", "role": "owner", "type": "user"}]), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1"}), ""),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fallback_ok_seq):
            code, out, err = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1)]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["summary"]["uploaded"], 1)

        fallback_shared_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_no_perms), ""),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([
                    {"id": "owner_perm_1", "role": "owner", "type": "user"},
                    {"id": "other_user", "role": "reader", "type": "user"},
                ]), ""
            ),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fallback_shared_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1)]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["error_code"], "FOLDER_NOT_PRIVATE")
        self.assertEqual(mocked.call_count, 2)

        # 3. Malformed month `readonly ls` response never uploads
        for bad_ls in ("null", "{}", "[{}]", "{invalid"):
            ls_seq = [
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
                subprocess.CompletedProcess(["gdrive"], 0, bad_ls, ""),
            ]
            with self.subTest(bad_ls=bad_ls), \
                 patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(archive_media.subprocess, "run", side_effect=ls_seq) as mocked:
                code, out, _ = self.invoke(
                    archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1)]
                )
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["results"][0]["error_code"], "INVALID_RESPONSE")
            self.assertEqual(mocked.call_count, 4)

        # 4. Post-mkdir unique ID mismatch aborts cleanly
        mismatch_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "m_created"}), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_different", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
        ]
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=mismatch_seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1)]
            )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["error_code"], "DUPLICATE_FOLDER")
        self.assertEqual(mocked.call_count, 4)

        # 5. Exit-0 JSON error payloads preserve TIMEOUT unknown dedupe, RATE_LIMITED and AUTH_FAILED short-circuit
        json_err_cases = [
            ("timeout", {"error": "context deadline exceeded"}, [img1, img1], ["unknown", "unknown"], ["UPLOAD_TIMEOUT_UNKNOWN", "DUPLICATE_OF_UNKNOWN_UPLOAD"]),
            ("grpc_deadline", {"error": {"status": "DEADLINE_EXCEEDED"}}, [img1, img1], ["unknown", "unknown"], ["UPLOAD_TIMEOUT_UNKNOWN", "DUPLICATE_OF_UNKNOWN_UPLOAD"]),
            ("rate", {"error": "rateLimitExceeded"}, [img1, img2], ["failed", "failed"], ["RATE_LIMITED", "RATE_LIMITED"]),
            ("auth", {"error": "needs authentication"}, [img1, img2], ["failed", "failed"], ["AUTH_FAILED", "AUTH_FAILED"]),
        ]
        for label, err_payload, paths, statuses, codes in json_err_cases:
            seq = [
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
                subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
                subprocess.CompletedProcess(["gdrive"], 0, json.dumps(err_payload), ""),
            ]
            with self.subTest(json_err=label), \
                 patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(archive_media.subprocess, "run", side_effect=seq) as mocked:
                code, out, _ = self.invoke(
                    archive_media,
                    ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", *[str(p) for p in paths]],
                )
            self.assertEqual(code, 1)
            res = json.loads(out)
            self.assertEqual([r["status"] for r in res["results"]], statuses)
            self.assertEqual([r["error_code"] for r in res["results"]], codes)
            # Upload called strictly once; second item either marked unknown or short-circuited
            self.assertEqual(mocked.call_count, 5)

        # 6. Staging OSError on item 2 preserves item 1 uploaded & item 3 uploaded with full summary/results
        stage_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1"}), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f3"}), ""),
        ]
        real_mkdtemp = archive_media.tempfile.mkdtemp
        mk_calls = {"n": 0}

        def flaky_mkdtemp(*a, **kw):
            mk_calls["n"] += 1
            if mk_calls["n"] == 2:
                raise OSError("No space left on device")
            return real_mkdtemp(*a, **kw)

        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.tempfile, "mkdtemp", side_effect=flaky_mkdtemp), \
             patch.object(archive_media.subprocess, "run", side_effect=stage_seq):
            code, out, err = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1), str(img2), str(img3)]
            )
        self.assertEqual(code, 1, err)
        res_stage = json.loads(out)
        self.assertEqual(res_stage["summary"], {"total": 3, "uploaded": 2, "duplicate_skipped": 0, "dry_run": 0, "unknown": 0, "failed": 1})
        self.assertEqual([r["status"] for r in res_stage["results"]], ["uploaded", "failed", "uploaded"])
        self.assertEqual(res_stage["results"][1]["error_code"], "STAGING_FAILED")

        # 7. Cleanup errors never lose uploaded or unknown status
        # (rmtree is invoked with ignore_errors=True; verify both uploaded and timeout preserve results)
        cleanup_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(root_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps([{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps(month_ok), ""),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1"}), ""),
            subprocess.TimeoutExpired(["gdrive", "mutate", "upload"], 5),
        ]
        real_rmtree = archive_media.shutil.rmtree
        rmtree_flags: list[bool] = []

        def spy_rmtree(path, *a, **kw):
            rmtree_flags.append(bool(kw.get("ignore_errors")))
            return real_rmtree(path, *a, **kw)

        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.shutil, "rmtree", side_effect=spy_rmtree), \
             patch.object(archive_media.subprocess, "run", side_effect=cleanup_seq):
            code, out, _ = self.invoke(
                archive_media, ["--strict-privacy", "--dedupe", "--no-cache", "--kind", "dinner", str(img1), str(img2)]
            )
        self.assertEqual(code, 1)
        res_clean = json.loads(out)
        self.assertEqual([r["status"] for r in res_clean["results"]], ["uploaded", "unknown"])
        self.assertEqual(rmtree_flags, [True, True])

        # 8. Total batch budget covers preprocessing and stops Drive uploads when exhausted
        t_values = iter([100.0, 100.0, 116.0, 116.0])
        with patch.dict(archive_media.os.environ, {**env_clean, "DIET_DRIVE_ROOT_ID": "r_ok"}, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.time, "monotonic", side_effect=lambda: next(t_values, 120.0)), \
             patch.object(archive_media.subprocess, "run") as mocked:
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", "--budget", "15", str(img1), str(img2)])
        self.assertEqual(code, 1)
        res_budget = json.loads(out)
        self.assertEqual([r["error_code"] for r in res_budget["results"]], ["BUDGET_EXCEEDED", "BUDGET_EXCEEDED"])
        self.assertEqual(mocked.call_count, 0)

    def test_audit_tags_and_lookup_invalidation_preservation(self):
        ref = date(2026, 12, 30)
        # Valid tags
        both = lookup.parse_audit_tag("每100mL含273kJ [AGY已核 2026-12-29 | Codex已核 2026-12-30]", today=ref)
        self.assertEqual(both["status"], "both_verified")
        self.assertEqual(both["business_notes"], "每100mL含273kJ")
        self.assertEqual((both["agy_date"], both["codex_date"]), ("2026-12-29", "2026-12-30"))

        agy_only = lookup.parse_audit_tag("纯备注 [AGY已核 2026-12-30 | Codex未核]", today=ref)
        self.assertEqual(agy_only["status"], "agy_only")
        self.assertTrue(agy_only["agy_verified"])
        self.assertFalse(agy_only["codex_verified"])

        unver = lookup.parse_audit_tag("含普通[中括号]说明", today=ref)
        self.assertEqual(unver["status"], "unverified")
        self.assertEqual(unver["business_notes"], "含普通[中括号]说明")

        # Invalid tags must NEVER be treated as verified
        for bad_notes in (
            "备注 [AGY已核 2026-02-30 | Codex已核 2026-12-30]",  # invalid calendar date
            "备注 [AGY已核 2027-01-01 | Codex已核 2026-12-30]",  # future date
            "备注 [AGY已核 2026-12-30 | Codex已核 2027-01-01]",  # future codex date
            "备注 [AGY已核 2026-12-29 | Codex已核 2026-12-29] 后置文字",  # non-trailing
            "备注 [AGY已核 2026-12-29 | Codex未核] [AGY已核 2026-12-30 | Codex已核 2026-12-30]",  # duplicate
            "备注  [AGY已核 2026-12-30 | Codex已核 2026-12-30]",  # double space
            "备注 AGY已核 2026-12-30",  # partial / malformed
        ):
            with self.subTest(bad_notes=bad_notes):
                parsed = lookup.parse_audit_tag(bad_notes, today=ref)
                self.assertEqual(parsed["status"], "invalid_tag")
                self.assertFalse(parsed["valid"])

        # lookup --add-personal preserves tag on alias-only / identical update, clears on substantive edit
        custom_foods = self.root / "audit_foods_lookup.csv"
        tag = "[AGY已核 2026-12-28 | Codex已核 2026-12-28]"
        self.write(
            custom_foods,
            common.MY_FOODS_HEADERS,
            [
                {
                    "name": "山姆牛奶测试",
                    "aliases": "山姆牛奶",
                    "default_serving_g": "200.0",
                    "calories_kcal": "65.2",
                    "protein_g": "3.4",
                    "fat_g": "3.6",
                    "carbs_g": "4.8",
                    "fiber_g": "0.0",
                    "source": "label_photo",
                    "notes": f"每100mL能量273kJ {tag}",
                }
            ],
        )
        with patch.object(lookup, "MY_FOODS_PATH", custom_foods), \
             patch.object(lookup, "now_beijing", return_value=datetime(2026, 12, 30, 12, 0, tzinfo=common.BEIJING_TZ)):
            # Alias-only change preserves tag even if caller passes notes without tag
            code, out, err = self.invoke(
                lookup,
                [
                    "--add-personal",
                    "--name", "山姆牛奶测试",
                    "--aliases", "山姆牛奶|无乳糖牛奶",
                    "--default-serving", "200",
                    "--kcal", "65.2", "--protein", "3.4", "--fat", "3.6", "--carbs", "4.8", "--fiber", "0",
                    "--source", "label_photo",
                    "--notes", "每100mL能量273kJ",
                ],
            )
            self.assertEqual(code, 0, err)
            res = json.loads(out)
            self.assertEqual(res["audit_tag_action"], "preserved")
            self.assertTrue(res["food"]["notes"].endswith(tag))

            # Nutrition change clears old tag even if caller accidentally copied the old tag into --notes
            code2, out2, err2 = self.invoke(
                lookup,
                [
                    "--add-personal",
                    "--name", "山姆牛奶测试",
                    "--aliases", "山姆牛奶|无乳糖牛奶",
                    "--default-serving", "200",
                    "--kcal", "68.0", "--protein", "3.4", "--fat", "3.6", "--carbs", "4.8", "--fiber", "0",
                    "--source", "label_photo",
                    "--notes", f"每100mL能量284kJ {tag}",
                ],
            )
            self.assertEqual(code2, 0, err2)
            res2 = json.loads(out2)
            self.assertEqual(res2["audit_tag_action"], "cleared")
            self.assertEqual(res2["food"]["notes"], "每100mL能量284kJ")

    def test_archive_media_file_level_privacy_and_omitempty(self):
        # Go omitempty omits `shared` and `trashed` when false; single-owner permissions still pass
        omitted_info = {
            "id": "f_ok",
            "name": "2026-12-30_1200_label_0123456789abcdef.jpg",
            "mimeType": "image/jpeg",
            "parents": ["m_ok"],
            "owners": [{"me": True, "permissionId": "owner_perm_1"}],
            "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
        }
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 return_value=subprocess.CompletedProcess(["gdrive"], 0, json.dumps(omitted_info), ""),
             ):
            info = archive_media.verify_private_drive_item(
                "f_ok",
                expect_folder=False,
                expected_name=omitted_info["name"],
                expected_parent="m_ok",
                allowed_mime_prefixes=("image/",),
                timeout=5.0,
                deadline=None,
            )
        self.assertEqual(info["id"], "f_ok")

        # Malformed string "true", shared=True, trashed=True, Google Doc, shortcut, wrong parent all rejected
        bad_cases = [
            ({**omitted_info, "shared": "true"}, "FILE_NOT_PRIVATE"),
            ({**omitted_info, "trashed": "true"}, "FILE_TRASHED"),
            ({**omitted_info, "shared": None}, "FILE_NOT_PRIVATE"),
            ({**omitted_info, "mimeType": "application/vnd.google-apps.shortcut"}, "INVALID_FILE"),
            ({**omitted_info, "mimeType": "application/pdf"}, "INVALID_FILE"),
            ({**omitted_info, "parents": ["other_month"]}, "INVALID_FILE"),
            (
                {
                    **omitted_info,
                    "permissions": [
                        {"id": "owner_perm_1", "role": "owner", "type": "user"},
                        {"id": "reader_2", "role": "reader", "type": "anyone"},
                    ],
                },
                "FILE_NOT_PRIVATE",
            ),
        ]
        for payload, exp_code in bad_cases:
            with self.subTest(exp_code=exp_code, payload=payload), \
                 patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
                 patch.object(
                     archive_media.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["gdrive"], 0, json.dumps(payload), ""),
                 ):
                with self.assertRaises(archive_media.ArchiveError) as ctx:
                    archive_media.verify_private_drive_item(
                        "f_ok",
                        expect_folder=False,
                        expected_name=omitted_info["name"],
                        expected_parent="m_ok",
                        allowed_mime_prefixes=("image/",),
                        timeout=5.0,
                        deadline=None,
                    )
                self.assertEqual(ctx.exception.code, exp_code)

    def test_audit_foods_strict_csv_short_circuit_and_remote_fallback(self):
        ref = date(2026, 12, 30)
        hdr = ",".join(common.MY_FOODS_HEADERS)
        # All double-verified -> short_circuit = True
        ok_csv = (
            f"{hdr}\n"
            "蛋白粉,乳清,30.0,372.4,88.0,0.4,2.8,0.0,label_photo,"
            "每100g能量1558kJ [AGY已核 2026-12-30 | Codex已核 2026-12-30]\n"
        )
        parsed = audit_foods.parse_foods_csv_strict(ok_csv, today=ref)
        self.assertTrue(parsed["short_circuit"])
        self.assertEqual(parsed["pending_count"], 0)

        # AGY-only row enters queue with blinded notes stripped of audit suffix
        catchup_csv = (
            f"{hdr}\n"
            "帕尼尼,鸡肉帕尼尼,130.0,225.4,14.6,6.9,21.5,1.2,web_official,"
            "肯德基轻盈版 [AGY已核 2026-12-29 | Codex未核]\n"
        )
        p2 = audit_foods.parse_foods_csv_strict(catchup_csv, today=ref)
        self.assertFalse(p2["short_circuit"])
        self.assertEqual(p2["pending_items"][0]["audit_mode"], "codex_catchup")
        self.assertEqual(p2["pending_items"][0]["blinded_row"]["notes"], "肯德基轻盈版")
        self.assertNotIn("AGY已核", p2["pending_items"][0]["blinded_row"]["notes"])

        # Strict CSV rejects blank numbers, bad headers, duplicates
        for bad_csv, exp_code in (
            ("", "CSV_EMPTY"),
            ("name,kcal\na,1\n", "CSV_BAD_HEADERS"),
            (f"{hdr}\n蛋白粉,,30,,88,0.4,2.8,0,label_photo,ok\n", "CSV_INVALID_NUMBER"),
            (f"{hdr}\n蛋白粉,,30,100,10,0,10,0,label_photo,a\n蛋白粉,,30,100,10,0,10,0,label_photo,b\n", "CSV_DUPLICATE_NAME"),
        ):
            with self.subTest(exp_code=exp_code):
                with self.assertRaises(audit_foods.AuditError) as ctx:
                    audit_foods.parse_foods_csv_strict(bad_csv, today=ref)
                self.assertEqual(ctx.exception.code, exp_code)

        # Remote fetch falls back from Raw to Contents API, and fails closed when both fail
        import base64 as _b64
        encoded = _b64.b64encode(ok_csv.encode("utf-8")).decode("ascii")
        api_json = json.dumps({"encoding": "base64", "content": encoded}).encode("utf-8")
        with patch.object(
            audit_foods,
            "_http_get_bytes",
            side_effect=[audit_foods.AuditError("HTTP_ERROR", "raw 502"), api_json],
        ):
            text, src = audit_foods.fetch_remote_my_foods_csv("BoyinZheng/diet-agent", "a" * 40)
        self.assertEqual(src, "github_contents_api")
        self.assertIn("蛋白粉", text)

        with patch.object(
            audit_foods,
            "_http_get_bytes",
            side_effect=[
                audit_foods.AuditError("HTTP_ERROR", "raw 502"),
                audit_foods.AuditError("HTTP_ERROR", "api 502"),
            ],
        ):
            with self.assertRaises(audit_foods.AuditError) as fail_ctx:
                audit_foods.fetch_remote_my_foods_csv("BoyinZheng/diet-agent", "a" * 40)
            self.assertEqual(fail_ctx.exception.code, "REMOTE_FETCH_FAILED")

    def test_audit_foods_fetch_photos_readonly_privacy_body_exclude_cap_and_cleanup(self):
        # 1. Zero pending & tier2_cfcd-only never touch gdrive
        with patch.object(audit_foods, "run_gdrive") as mocked_gd:
            r0 = audit_foods.fetch_reference_photos({"pending_items": []})
            r1 = audit_foods.fetch_reference_photos(
                {"pending_items": [{"name": "生抽", "source": "tier2_cfcd", "row_number": 2}]}
            )
        self.assertEqual(r0["drive_status"], "skipped_no_pending")
        self.assertEqual(r1["drive_status"], "skipped_no_visual_sources")
        self.assertEqual(mocked_gd.call_count, 0)

        # 2. Missing root folder returns root_not_found with ZERO mutate calls
        snap = {
            "snapshot_sha": "b" * 40,
            "repo": "BoyinZheng/diet-agent",
            "pending_items": [
                {"name": "新蛋白粉", "source": "label_photo", "row_number": 2},
                {"name": "新肥牛饭", "source": "personal", "row_number": 3},
            ],
        }
        ts_map = {
            "新蛋白粉": datetime(2026, 12, 31, 23, 30, tzinfo=common.BEIJING_TZ),  # crosses into 2027-01!
            "新肥牛饭": datetime(2026, 12, 31, 12, 0, tzinfo=common.BEIJING_TZ),
        }
        calls: list[list[str]] = []

        def fake_missing_root(args, **_kw):
            calls.append(list(args))
            return []

        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value=ts_map), \
             patch.object(audit_foods, "run_gdrive", side_effect=fake_missing_root), \
             patch.object(archive_media, "run_gdrive", side_effect=fake_missing_root):
            res_missing = audit_foods.fetch_reference_photos(snap)
        self.assertEqual(res_missing["drive_status"], "root_not_found")
        self.assertTrue(all(c[0] == "readonly" for c in calls))

        # 3. Full flow: cross-month, body hard-excluded, cross-kind fallback, file privacy reject, SHA check, cleanup
        # Structurally complete minimal JPEG (SOI + APP0 + DQT + SOF0 + DHT + SOS + scan + EOI)
        def make_jpg(w: int, h: int, tag: bytes) -> bytes:
            import struct as _st
            app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            dqt = b"\xff\xdb\x00\x43\x00" + bytes([1] * 64)
            sof0 = b"\xff\xc0\x00\x0b\x08" + _st.pack(">HH", h, w) + b"\x01\x01\x11\x00"
            dht = b"\xff\xc4\x00\x14\x00" + bytes([0] * 16) + b"\x00"
            sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
            com = b"\xff\xfe" + _st.pack(">H", len(tag) + 2) + tag
            return b"\xff\xd8" + app0 + com + dqt + sof0 + dht + sos + b"\x00\x3f\x00" + b"\xff\xd9"

        label_bytes = make_jpg(16, 16, b"real-label-image")
        label_h16 = archive_media.hashlib.sha256(label_bytes).hexdigest()[:16]
        meal_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10\x08\x02\x00\x00\x00" + b"meal-box"
        meal_h16 = archive_media.hashlib.sha256(meal_bytes).hexdigest()[:16]
        shared_bytes = make_jpg(16, 16, b"shared-label-should-skip")
        shared_h16 = archive_media.hashlib.sha256(shared_bytes).hexdigest()[:16]
        body_h16 = "abcdef0123456789"

        root_info = self._private_folder_info("drv_root", "DietAgent")
        m_dec = self._private_folder_info("drv_dec", "2026-12", parent="drv_root")
        m_jan = self._private_folder_info("drv_jan", "2027-01", parent="drv_root")
        f_label_info = {
            "id": "drv_f_label",
            "name": f"2027-01-01_0010_breakfast_{label_h16}.jpg",  # cross-month AND cross-kind dedupe!
            "mimeType": "image/jpeg",
            "parents": ["drv_jan"],
            "owners": [{"me": True, "permissionId": "owner_perm_1"}],
            "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
        }
        f_shared_info = {
            "id": "drv_f_shared",
            "name": f"2026-12-31_2320_label_{shared_h16}.jpg",
            "mimeType": "image/jpeg",
            "parents": ["drv_dec"],
            "shared": True,
            "owners": [{"me": True, "permissionId": "owner_perm_1"}],
            "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
        }
        f_meal_info = {
            "id": "drv_f_meal",
            "name": f"2026-12-31_1215_lunch_{meal_h16}.png",
            "mimeType": "image/png",
            "parents": ["drv_dec"],
            "owners": [{"me": True, "permissionId": "owner_perm_1"}],
            "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
        }
        info_map = {
            "drv_root": root_info,
            "drv_dec": m_dec,
            "drv_jan": m_jan,
            "drv_f_label": f_label_info,
            "drv_f_shared": f_shared_info,
            "drv_f_meal": f_meal_info,
        }
        ls_map = {
            "drv_dec": [
                {"id": "drv_f_body", "name": f"2026-12-31_0800_body_{body_h16}.jpg", "mimeType": "image/jpeg"},
                {"id": "drv_f_shared", "name": f_shared_info["name"], "mimeType": "image/jpeg"},
                {"id": "drv_f_meal", "name": f_meal_info["name"], "mimeType": "image/png"},
            ],
            "drv_jan": [
                {"id": "drv_f_label", "name": f_label_info["name"], "mimeType": "image/jpeg"},
            ],
        }
        dl_bytes = {"drv_f_label": label_bytes, "drv_f_meal": meal_bytes}
        inspected_ids: list[str] = []
        downloaded_ids: list[str] = []

        def fake_gd(args, **_kw):
            self.assertEqual(args[0], "readonly")
            if args[1] == "search":
                name = args[args.index("--name-exact") + 1]
                if name == "DietAgent":
                    return [{"id": "drv_root", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME}]
                if name == "2026-12":
                    return [{"id": "drv_dec", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]
                if name == "2027-01":
                    return [{"id": "drv_jan", "name": "2027-01", "mimeType": archive_media.FOLDER_MIME}]
                return []
            if args[1] == "info":
                inspected_ids.append(args[2])
                return info_map[args[2]]
            if args[1] == "ls":
                return ls_map[args[2]]
            raise AssertionError(f"unexpected gdrive args: {args}")

        def fake_dl(fid, dest, **_kw):
            downloaded_ids.append(fid)
            dest.write_bytes(dl_bytes[fid])

        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value=ts_map), \
             patch.object(audit_foods, "run_gdrive", side_effect=fake_gd), \
             patch.object(archive_media, "run_gdrive", side_effect=fake_gd), \
             patch.object(audit_foods, "_download_drive_file_readonly", side_effect=fake_dl):
            res = audit_foods.fetch_reference_photos(snap)

        out_json = json.dumps(res, ensure_ascii=False)
        self.assertNotIn("drv_root", out_json)
        self.assertNotIn("drv_f_", out_json)
        self.assertNotIn("drv_f_body", inspected_ids)
        self.assertNotIn("drv_f_body", downloaded_ids)
        self.assertNotIn("drv_f_shared", downloaded_ids)
        self.assertEqual(res["downloaded_count"], 2)
        self.assertEqual(len(res["skipped_candidates"]), 1)
        self.assertEqual(res["skipped_candidates"][0]["error_code"], "FILE_NOT_PRIVATE")
        td = Path(res["temp_dir"])
        self.assertTrue(td.exists())
        self.assertFalse(td.resolve().is_relative_to(ROOT.resolve()))

        # Cleanup removes directory cleanly (requiring run_id) and refuses unsafe paths
        clean_res = audit_foods.cleanup_temp_dir(td, expected_run_id=res["run_id"])
        self.assertTrue(clean_res["ok"])
        self.assertFalse(td.exists())
        with self.assertRaises(audit_foods.AuditError):
            audit_foods.cleanup_temp_dir(self.root, expected_run_id=res["run_id"])

    def test_audit_foods_apply_cas_idempotency_local_ahead_and_push_conflict(self):
        ref = date(2026, 12, 30)
        foods_csv = self.root / "cas_foods.csv"
        row_a = {
            "name": "肯德基帕尼尼",
            "aliases": "帕尼尼",
            "default_serving_g": "130.0",
            "calories_kcal": "225.4",
            "protein_g": "14.6",
            "fat_g": "6.9",
            "carbs_g": "21.5",
            "fiber_g": "1.2",
            "source": "web_official",
            "notes": "旧缓存口径",
        }
        row_b = {
            "name": "山姆牛奶",
            "aliases": "无乳糖牛奶",
            "default_serving_g": "200.0",
            "calories_kcal": "65.2",
            "protein_g": "3.4",
            "fat_g": "3.6",
            "carbs_g": "4.8",
            "fiber_g": "0.0",
            "source": "label_photo",
            "notes": "每100mL能量273kJ",
        }
        self.write(foods_csv, common.MY_FOODS_HEADERS, [row_a, row_b])

        # Simulate stale expected_original for row_a (cloud already changed calories), fresh for row_b
        stale_a = dict(row_a, calories_kcal="200.0")
        payload = {
            "decisions": [
                {
                    "name": "肯德基帕尼尼",
                    "expected_original": stale_a,
                    "updates": {"calories_kcal": 210.0},
                    "agy_date": "2026-12-30",
                    "codex_date": "2026-12-30",
                },
                {
                    "name": "山姆牛奶",
                    "expected_original": row_b,
                    "updates": {},
                    "agy_date": "2026-12-30",
                    "codex_date": "2026-12-30",
                },
            ]
        }
        res = audit_foods.apply_confirmed_audit(payload, foods_path=foods_csv, skip_git_checks=True, today=ref)
        self.assertFalse(res["ok"])
        self.assertTrue(res["written"])
        self.assertEqual(res["outcomes"][0]["status"], "conflict_changed_since_audit")
        self.assertEqual(res["outcomes"][1]["status"], "applied")

        after = read(foods_csv)
        # row_a untouched; row_b got dual tag without altering numeric fields
        self.assertEqual(after[0]["calories_kcal"], "225.4")
        self.assertEqual(after[1]["notes"], "每100mL能量273kJ [AGY已核 2026-12-30 | Codex已核 2026-12-30]")

        # Re-applying row_b is idempotent
        res_idem = audit_foods.apply_confirmed_audit(
            {"decisions": [payload["decisions"][1]]},
            foods_path=foods_csv,
            skip_git_checks=True,
            today=ref,
        )
        self.assertTrue(res_idem["ok"])
        self.assertFalse(res_idem["written"])
        self.assertEqual(res_idem["outcomes"][0]["status"], "idempotent_skipped")

        # Real temp Git repo test: local ahead commits MUST abort; concurrent unrelated push re-verifies & succeeds
        bare = self.root / "origin.git"
        work1 = self.root / "work1"
        work2 = self.root / "work2"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(work1)], check=True, capture_output=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(work1), "config", k, v], check=True, capture_output=True)
        w1_csv = work1 / "data" / "my_foods.csv"
        self.write(w1_csv, common.MY_FOODS_HEADERS, [row_a, row_b])
        subprocess.run(["git", "-C", str(work1), "add", "data/my_foods.csv"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work1), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work1), "push", "-u", "origin", "main"], check=True, capture_output=True)

        # Create an unrelated local unpushed commit -> apply MUST abort with LOCAL_AHEAD_COMMITS
        (work1 / "notes.txt").write_text("unpushed local work", encoding="utf-8")
        subprocess.run(["git", "-C", str(work1), "add", "notes.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work1), "commit", "-m", "local ahead"], check=True, capture_output=True)
        with self.assertRaises(audit_foods.AuditError) as ahead_ctx:
            audit_foods.apply_confirmed_audit(
                {"decisions": [payload["decisions"][1]]},
                foods_path=w1_csv,
                push=True,
                today=ref,
                cwd=work1,
            )
        self.assertEqual(ahead_ctx.exception.code, "LOCAL_AHEAD_COMMITS")

        # Clean clone work2 + concurrent push to row_a from work1 after resetting work1 -> push conflict re-CAS succeeds for row_b
        subprocess.run(["git", "-C", str(work1), "reset", "--hard", "origin/main"], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(work2)], check=True, capture_output=True)
        for k, v in (("user.name", "Test2"), ("user.email", "t2@example.com")):
            subprocess.run(["git", "-C", str(work2), "config", k, v], check=True, capture_output=True)
        # Push an unrelated change to row_a from work1 right when work2 attempts its first push
        row_a_updated = dict(row_a, notes="云端刚改了帕尼尼")
        self.write(w1_csv, common.MY_FOODS_HEADERS, [row_a_updated, row_b])
        subprocess.run(["git", "-C", str(work1), "add", "data/my_foods.csv"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work1), "commit", "-m", "cloud update row_a"], check=True, capture_output=True)

        real_sub_run = audit_foods.subprocess.run
        pushed_once = {"done": False}

        def race_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[:3] == ["git", "push", "origin"] and not pushed_once["done"]:
                pushed_once["done"] = True
                real_sub_run(["git", "-C", str(work1), "push", "origin", "main"], check=True, capture_output=True)
            return real_sub_run(cmd, *a, **kw)

        with patch.object(audit_foods.subprocess, "run", side_effect=race_run):
            res_race = audit_foods.apply_confirmed_audit(
                {"decisions": [payload["decisions"][1]]},
                foods_path=work2 / "data" / "my_foods.csv",
                push=True,
                today=ref,
                cwd=work2,
            )
        self.assertTrue(res_race["ok"])
        self.assertTrue(res_race["pushed"])
        self.assertTrue(res_race["retried_after_push_conflict"])
        final_rows = read(work2 / "data" / "my_foods.csv")
        self.assertEqual(final_rows[0]["notes"], "云端刚改了帕尼尼")
        self.assertIn("[AGY已核 2026-12-30 | Codex已核 2026-12-30]", final_rows[1]["notes"])

    def test_audit_foods_codex_review_b1_to_b10_regressions(self):
        import struct as _st

        ref = date(2026, 12, 30)
        hdr = ",".join(common.MY_FOODS_HEADERS)

        def make_jpg(w: int, h: int, tag: bytes = b"") -> bytes:
            app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            dqt = b"\xff\xdb\x00\x43\x00" + bytes([1] * 64)
            sof0 = b"\xff\xc0\x00\x0b\x08" + _st.pack(">HH", h, w) + b"\x01\x01\x11\x00"
            dht = b"\xff\xc4\x00\x14\x00" + bytes([0] * 16) + b"\x00"
            sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
            com = (b"\xff\xfe" + _st.pack(">H", len(tag) + 2) + tag) if tag else b""
            return b"\xff\xd8" + app0 + com + dqt + sof0 + dht + sos + b"\x00\x3f\x00" + b"\xff\xd9"

        def make_box(btype: bytes, payload: bytes) -> bytes:
            return _st.pack(">I", 8 + len(payload)) + btype + payload

        def make_heic(w: int, h: int) -> bytes:
            ftyp = make_box(b"ftyp", b"heic\x00\x00\x00\x00mif1heic")
            pitm = make_box(b"pitm", b"\x00\x00\x00\x00" + _st.pack(">H", 1))
            ispe = make_box(b"ispe", b"\x00\x00\x00\x00" + _st.pack(">II", w, h))
            ipco = make_box(b"ipco", ispe)
            # ipma v0 flags=0, 1 entry: item_id=1, assoc_count=1, prop_idx=1 (essential)
            ipma = make_box(b"ipma", b"\x00\x00\x00\x00" + _st.pack(">IHBB", 1, 1, 1, 0x81))
            iprp = make_box(b"iprp", ipco + ipma)
            meta = make_box(b"meta", b"\x00\x00\x00\x00" + pitm + iprp)
            return ftyp + meta

        def make_gif(screen_w: int, screen_h: int, frame_w: int, frame_h: int, left: int = 0, top: int = 0) -> bytes:
            hdr_gif = b"GIF89a" + _st.pack("<HHBBB", screen_w, screen_h, 0x00, 0x00, 0x00)
            frame = b"\x2c" + _st.pack("<HHHHB", left, top, frame_w, frame_h, 0x00) + b"\x02\x02\x4c\x01\x00"
            return hdr_gif + frame + b"\x3b"

        # B7: Bare & spaced malformed audit fragments (`AGY已核`, `AGY 已核`, `Codex 未核`) are caught & stripped from ALL fields
        leak_csv = (
            f"{hdr}\n"
            "测试食物,别名 Codex 未核,100,100,10,0,15,0,personal,普通备注 AGY 已核 2026-12-30\n"
        )
        parsed_leak = audit_foods.parse_foods_csv_strict(leak_csv, today=ref)
        self.assertEqual(parsed_leak["pending_items"][0]["audit"]["status"], "invalid_tag")
        self.assertNotIn("AGY", parsed_leak["pending_items"][0]["blinded_row"]["notes"])
        self.assertNotIn("Codex", parsed_leak["pending_items"][0]["blinded_row"]["aliases"])
        self.assertEqual(parsed_leak["pending_items"][0]["blinded_row"]["notes"], "普通备注")

        # B8: Partial `lookup --add-personal --name ... --aliases ...` preserves ALL nutrition fields & audit tag
        custom_foods = self.root / "partial_alias.csv"
        tag = "[AGY已核 2026-12-28 | Codex已核 2026-12-28]"
        self.write(
            custom_foods,
            common.MY_FOODS_HEADERS,
            [
                {
                    "name": "山姆牛奶B8",
                    "aliases": "旧别名",
                    "default_serving_g": "200.0",
                    "calories_kcal": "65.2",
                    "protein_g": "3.4",
                    "fat_g": "3.6",
                    "carbs_g": "4.8",
                    "fiber_g": "0.0",
                    "source": "label_photo",
                    "notes": f"每100mL能量273kJ {tag}",
                }
            ],
        )
        with patch.object(lookup, "MY_FOODS_PATH", custom_foods), \
             patch.object(lookup, "now_beijing", return_value=datetime(2026, 12, 30, 12, 0, tzinfo=common.BEIJING_TZ)):
            code, out, err = self.invoke(
                lookup,
                ["--add-personal", "--name", "山姆牛奶B8", "--aliases", "旧别名|新别名"],
            )
        self.assertEqual(code, 0, err)
        res_b8 = json.loads(out)
        self.assertEqual(res_b8["audit_tag_action"], "preserved")
        self.assertEqual(res_b8["food"]["calories_kcal"], "65.2")
        self.assertEqual(res_b8["food"]["default_serving_g"], "200.0")
        self.assertEqual(res_b8["food"]["source"], "label_photo")
        self.assertTrue(res_b8["food"]["notes"].endswith(tag))

        # B9: Non-canonical date `20261230` rejected; `apply` supports explicit `clear_audit_tag` under CAS;
        # AND `mark_only` / `clear_audit_tag` strictly REJECT non-empty `updates` (zero out-of-scope mutation)!
        with self.assertRaises(ValueError):
            lookup.format_notes_with_audit_tag("备注", "20261230", "2026-12-30", today=ref)
        row_b8_cur = read(custom_foods)[0]
        res_bad_mark = audit_foods.apply_confirmed_audit(
            {
                "decisions": [
                    {
                        "name": "山姆牛奶B8",
                        "action": "mark_only",
                        "expected_original": row_b8_cur,
                        "updates": {"fat_g": 9.0},
                        "agy_date": "2026-12-30",
                        "codex_date": "2026-12-30",
                    }
                ]
            },
            foods_path=custom_foods,
            skip_git_checks=True,
            today=ref,
        )
        self.assertFalse(res_bad_mark["ok"])
        self.assertFalse(res_bad_mark["written"])
        self.assertEqual(res_bad_mark["outcomes"][0]["status"], "invalid_decision")
        self.assertEqual(read(custom_foods)[0]["fat_g"], "3.6")

        res_bad_clear = audit_foods.apply_confirmed_audit(
            {
                "decisions": [
                    {
                        "name": "山姆牛奶B8",
                        "action": "clear_audit_tag",
                        "expected_original": row_b8_cur,
                        "updates": {"business_notes": "越权改备注"},
                    }
                ]
            },
            foods_path=custom_foods,
            skip_git_checks=True,
            today=ref,
        )
        self.assertFalse(res_bad_clear["ok"])
        self.assertFalse(res_bad_clear["written"])
        self.assertEqual(res_bad_clear["outcomes"][0]["status"], "invalid_decision")

        res_clear = audit_foods.apply_confirmed_audit(
            {
                "decisions": [
                    {
                        "name": "山姆牛奶B8",
                        "action": "clear_audit_tag",
                        "expected_original": row_b8_cur,
                    }
                ]
            },
            foods_path=custom_foods,
            skip_git_checks=True,
            today=ref,
        )
        self.assertTrue(res_clear["ok"])
        self.assertTrue(res_clear["written"])
        self.assertEqual(read(custom_foods)[0]["notes"], "每100mL能量273kJ")

        # NB2: Concurrent edit to untouched column (`aliases`) is NOT falsely marked `idempotent_skipped`
        row_nb2 = {
            "name": "山姆牛奶B8",
            "aliases": "旧别名|新别名",
            "default_serving_g": "200.0",
            "calories_kcal": "65.2",
            "protein_g": "3.4",
            "fat_g": "3.6",
            "carbs_g": "4.8",
            "fiber_g": "0.0",
            "source": "label_photo",
            "notes": f"每100mL能量273kJ {tag}",
        }
        self.write(custom_foods, common.MY_FOODS_HEADERS, [{**row_nb2, "aliases": "云端刚改了别名"}])
        res_nb2 = audit_foods.apply_confirmed_audit(
            {
                "decisions": [
                    {
                        "name": "山姆牛奶B8",
                        "expected_original": {**row_nb2, "notes": "每100mL能量273kJ"},
                        "agy_date": "2026-12-28",
                        "codex_date": "2026-12-28",
                    }
                ]
            },
            foods_path=custom_foods,
            skip_git_checks=True,
            today=ref,
        )
        self.assertFalse(res_nb2["ok"])
        self.assertEqual(res_nb2["outcomes"][0]["status"], "conflict_changed_since_audit")

        # B10: Zero-pending `snapshot --out` creates ZERO directories and ZERO files
        zero_out = self.root / "never_created_dir" / "snap.json"
        ok_csv = f"{hdr}\n蛋白粉,,30,372.4,88,0.4,2.8,0,label_photo,ok [AGY已核 2026-12-30 | Codex已核 2026-12-30]\n"
        with patch.object(audit_foods, "resolve_remote_main_sha", return_value="c" * 40), \
             patch.object(audit_foods, "fetch_remote_my_foods_csv", return_value=(ok_csv, "github_raw")), \
             patch.object(audit_foods, "inspect_local_git_status", return_value={"relation": "synced"}):
            rc_snap = audit_foods.main(["snapshot", "--today", "2026-12-30", "--out", str(zero_out)])
        self.assertEqual(rc_snap, 0)
        self.assertFalse(zero_out.exists())
        self.assertFalse(zero_out.parent.exists())

        # B4: Dimension parsing (JPEG EOI stop, GIF frame bounds, WEBP, BMP, ISO-BMFF HEIC container)
        self.assertEqual(audit_foods._inspect_image_dimensions(make_jpg(320, 240), ".jpg"), (320, 240))
        self.assertIsNone(audit_foods._inspect_image_dimensions(b"\xff\xd8\xff\xe0corrupt", ".jpg"))
        # JPEG with SOF0 placed AFTER EOI (`0xD9`) must fail closed!
        sof_after_eoi = b"\xff\xd8\xff\xd9\xff\xc0\x00\x0b\x08" + _st.pack(">HH", 240, 320) + b"\x01\x01\x11\x00"
        self.assertIsNone(audit_foods._inspect_image_dimensions(sof_after_eoi, ".jpg"))
        # GIF with tiny 16x16 logical screen but 9000x9000 local frame must report (9000, 9000)!
        self.assertEqual(audit_foods._inspect_image_dimensions(make_gif(16, 16, 16, 16), ".gif"), (16, 16))
        self.assertEqual(audit_foods._inspect_image_dimensions(make_gif(16, 16, 9000, 9000), ".gif"), (9000, 9000))
        bmp = b"BM" + b"\x00" * 12 + _st.pack("<Iii", 40, 200, -100)
        self.assertEqual(audit_foods._inspect_image_dimensions(bmp, ".bmp"), (200, 100))
        vp8 = b"RIFF\x20\x00\x00\x00WEBPVP8 \x10\x00\x00\x00\x00\x00\x00\x9d\x01\x2a" + _st.pack("<HH", 640, 480)
        self.assertEqual(audit_foods._inspect_image_dimensions(vp8, ".webp"), (640, 480))
        # Valid ISO-BMFF HEIC passes; stray unassociated `ispe` outside meta/iprp/ipco fails closed!
        self.assertEqual(audit_foods._inspect_image_dimensions(make_heic(1200, 900), ".heic"), (1200, 900))
        stray_heic = make_box(b"ftyp", b"heic\x00\x00\x00\x00mif1heic") + make_box(b"ispe", b"\x00\x00\x00\x00" + _st.pack(">II", 1200, 900))
        self.assertIsNone(audit_foods._inspect_image_dimensions(stray_heic, ".heic"))

        # B3/B4/NB3: >6 candidates cap (6 max, label_photo prioritized), hash mismatch, pixel bomb, unparseable JPEG,
        # per-file OSError isolation, and owner-marker enforcement on cleanup!
        snap_cap = {
            "snapshot_sha": "d" * 40,
            "repo": "BoyinZheng/diet-agent",
            "pending_items": [
                {"name": "标签0", "source": "label_photo", "row_number": 2},
                {"name": "标签1", "source": "label_photo", "row_number": 3},
                {"name": "餐盒A", "source": "personal", "row_number": 10},
            ],
        }
        dt_0 = datetime(2026, 12, 30, 12, 0, tzinfo=common.BEIJING_TZ)
        dt_1 = datetime(2026, 12, 30, 14, 0, tzinfo=common.BEIJING_TZ)
        dt_2 = datetime(2026, 12, 30, 18, 0, tzinfo=common.BEIJING_TZ)
        ts_cap = {"标签0": dt_0, "标签1": dt_1, "餐盒a": dt_2}

        good_imgs = [make_jpg(64, 64, f"good-{i}".encode()) for i in range(5)]
        bomb_img = make_jpg(9000, 9000, b"bomb")  # 81MP > 64MP!
        corrupt_jpg = b"\xff\xd8\xff\xe0no-sof-marker"
        wrong_hash_img = make_jpg(64, 64, b"different-content")

        all_payloads = [good_imgs[0], good_imgs[1], bomb_img, corrupt_jpg, good_imgs[2], good_imgs[3], good_imgs[4]]
        time_stamps = ["1200", "1201", "1202", "1400", "1401", "1402", "1800"]
        ls_rows = []
        info_map = {
            "r_ok": self._private_folder_info("r_ok", "DietAgent"),
            "m_ok": self._private_folder_info("m_ok", "2026-12", parent="r_ok"),
        }
        dl_map = {}
        for idx, raw in enumerate(all_payloads):
            fid = f"f_{idx}"
            h16 = archive_media.hashlib.sha256(raw).hexdigest()[:16]
            if idx == 4:
                # Corrupt hash test: filename has different hash than downloaded bytes
                dl_map[fid] = wrong_hash_img
            else:
                dl_map[fid] = raw
            kind = "label" if idx < 6 else "lunch"
            fname = f"2026-12-30_{time_stamps[idx]}_{kind}_{h16}.jpg"
            ls_rows.append({"id": fid, "name": fname, "mimeType": "image/jpeg"})
            info_map[fid] = {
                "id": fid,
                "name": fname,
                "mimeType": "image/jpeg",
                "parents": ["m_ok"],
                "owners": [{"me": True, "permissionId": "owner_perm_1"}],
                "permissions": [{"id": "owner_perm_1", "role": "owner", "type": "user"}],
            }

        def fake_gd_cap(args, **_kw):
            if args[1] == "search":
                n = args[args.index("--name-exact") + 1]
                if n == "DietAgent":
                    return [{"id": "r_ok", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME}]
                if n == "2026-12":
                    return [{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]
                return []
            if args[1] == "info":
                return info_map[args[2]]
            if args[1] == "ls":
                return ls_rows
            raise AssertionError(args)

        def fake_dl_cap(fid, dest, **_kw):
            if fid == "f_5":
                raise OSError("disk read glitch")
            dest.write_bytes(dl_map[fid])

        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value=ts_cap), \
             patch.object(audit_foods, "run_gdrive", side_effect=fake_gd_cap), \
             patch.object(archive_media, "run_gdrive", side_effect=fake_gd_cap), \
             patch.object(audit_foods, "_download_drive_file_readonly", side_effect=fake_dl_cap):
            res_cap = audit_foods.fetch_reference_photos(snap_cap, max_photos=6)

        # 6 candidates selected (f_6 capped out for 餐盒A!), of which f_0 & f_1 pass, f_2=PIXEL_LIMIT_EXCEEDED,
        # f_3=INVALID_DIMENSIONS, f_4=HASH_MISMATCH, f_5=LOCAL_IO_ERROR!
        self.assertEqual(res_cap["downloaded_count"], 2)
        skip_codes = {s["error_code"] for s in res_cap["skipped_candidates"]}
        self.assertEqual(skip_codes, {"PIXEL_LIMIT_EXCEEDED", "INVALID_DIMENSIONS", "HASH_MISMATCH", "LOCAL_IO_ERROR"})
        self.assertEqual(res_cap["food_photo_status"]["餐盒A"]["status"], "skipped_photo_cap")
        self.assertIsNotNone(res_cap["manifest_path"])

        # B6/NB3: Time budget exhaustion — BOTH zero-budget AND REAL ticking-clock mid-run deadline calculation
        # (including real `_effective_timeout` and `_http_get_bytes` trickle `read1()`!)
        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value=ts_cap):
            res_budget = audit_foods.fetch_reference_photos(snap_cap, budget=0.0)
        self.assertFalse(res_budget["ok"])
        self.assertEqual(res_budget["error_code"], "BUDGET_EXCEEDED")
        self.assertIsNone(res_budget["temp_dir"])

        # Real ticking clock: budget=2.0s; clock advances past deadline AFTER root search/info, triggering real `_effective_timeout`!
        clock = {"t": 100.0}

        def fake_monotonic():
            return clock["t"]

        def fake_gd_real_clock(args, *, timeout=10.0, deadline=None, **_kw):
            # Invoke REAL archive_media._effective_timeout to verify genuine deadline math!
            archive_media._effective_timeout(timeout, deadline)
            if args[1] == "search":
                n = args[args.index("--name-exact") + 1]
                if n == "DietAgent":
                    clock["t"] += 0.5
                    return [{"id": "r_ok", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME}]
                # Advance clock past the 2.0s budget before month listing completes
                clock["t"] += 2.0
                archive_media._effective_timeout(timeout, deadline)
            if args[1] == "info":
                clock["t"] += 0.2
                return info_map[args[2]]
            raise AssertionError(args)

        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value=ts_cap), \
             patch.object(audit_foods.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(archive_media.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(audit_foods, "run_gdrive", side_effect=fake_gd_real_clock), \
             patch.object(archive_media, "run_gdrive", side_effect=fake_gd_real_clock):
            res_mid = audit_foods.fetch_reference_photos(snap_cap, budget=2.0)
        self.assertFalse(res_mid["ok"])
        self.assertEqual(res_mid["error_code"], "BUDGET_EXCEEDED")
        self.assertIsNone(res_mid["temp_dir"])

        # Real trickle `read1()` HTTP deadline enforcement
        http_clock = {"t": 50.0}

        class _TrickleResp:
            status = 200
            def __init__(self):
                self.calls = 0
            def read1(self, _n):
                self.calls += 1
                http_clock["t"] += 0.6
                return b"x"
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        trickle_resp = _TrickleResp()
        with patch.object(audit_foods.time, "monotonic", side_effect=lambda: http_clock["t"]), \
             patch.object(archive_media.time, "monotonic", side_effect=lambda: http_clock["t"]), \
             patch.object(audit_foods.urllib.request, "urlopen", return_value=trickle_resp):
            with self.assertRaises(archive_media.ArchiveError) as cm_http_b:
                audit_foods._http_get_bytes("https://example.invalid/csv", timeout=5.0, deadline=51.0)
        self.assertEqual(cm_http_b.exception.code, "BUDGET_EXCEEDED")
        self.assertEqual(trickle_resp.calls, 2)

        # B6 download-success path overrun:
        # 1) Spawn latency pushes past (deadline - CLEANUP_RESERVE_SEC) -> recomputed timeout terminates BEFORE download wait!
        dl_clock = {"t": 200.0}
        spawn_events: list[tuple[str, float | None]] = []

        class _SlowSpawnProc:
            pid = 12345
            returncode = 0
            def poll(self):
                return 0
            def communicate(self, timeout=None):
                spawn_events.append(("communicate", timeout))
                return "", ""
            def kill(self):
                pass

        def fake_slow_popen(cmd, **_kw):
            dl_clock["t"] += 2.0  # Popen itself took 2.0s out of 3.0s remaining (reserve is 1.5s!)
            return _SlowSpawnProc()

        def fake_term_rec(*_a, **_kw):
            spawn_events.append(("terminate_tree", _kw.get("timeout")))
            return True, "terminated"

        late_dest = self.root / "late_spawn.jpg"
        with patch.object(audit_foods.shutil, "which", return_value="gdrive.exe"), \
             patch.object(audit_foods.time, "monotonic", side_effect=lambda: dl_clock["t"]), \
             patch.object(audit_foods.subprocess, "Popen", side_effect=fake_slow_popen), \
             patch.object(audit_foods, "_terminate_tree", side_effect=fake_term_rec), \
             patch.object(audit_foods, "_Win32JobObject", return_value=None):
            with self.assertRaises(archive_media.ArchiveError) as cm_spawn_b:
                audit_foods._download_drive_file_readonly("fid_slow", late_dest, timeout=10.0, deadline=203.0)
        self.assertEqual(cm_spawn_b.exception.code, "BUDGET_EXCEEDED")
        self.assertGreaterEqual(len(spawn_events), 1)
        self.assertEqual(spawn_events[0][0], "terminate_tree")
        self.assertTrue(all(t is not None and t <= 0.5 for ev, t in spawn_events if ev == "communicate"))
        self.assertFalse(late_dest.exists())

        # 2) Last (and only) photo downloads with rc=0 AFTER clock crossed deadline -> discarded, cleaned up, BUDGET_EXCEEDED!
        snap_single = {
            "run_id": "run_late_success",
            "snapshot_sha": "d" * 40,
            "repo": "BoyinZheng/diet-agent",
            "pending_items": [{"name": "标签0", "source": "label_photo", "row_number": 2}],
        }
        late_clock = {"t": 300.0}

        class _LateSuccessProc:
            pid = 12346
            returncode = 0
            def __init__(self, out_path: Path):
                self._out = out_path
            def poll(self):
                return 0
            def communicate(self, timeout=None):
                self._out.write_bytes(good_imgs[0])
                late_clock["t"] += 2.5  # Succeeds with rc=0, but AFTER deadline=303.0!
                return "", ""

        def fake_late_success_popen(cmd, **_kw):
            out_path = Path(cmd[cmd.index("--out") + 1])
            late_clock["t"] += 0.6  # Spawn takes 0.6s -> rem_after_spawn = 0.9s > 0.05 -> enters communicate
            return _LateSuccessProc(out_path)

        def fake_gd_single(args, **_kw):
            if args[1] == "search":
                n = args[args.index("--name-exact") + 1]
                if n == "DietAgent":
                    return [{"id": "r_ok", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME}]
                if n == "2026-12":
                    return [{"id": "m_ok", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]
                return []
            if args[1] == "info":
                return info_map[args[2]]
            if args[1] == "ls":
                return [ls_rows[0]]
            raise AssertionError(args)

        with patch.object(audit_foods, "_find_substantive_timestamps_local", return_value={"标签0": dt_0}), \
             patch.object(audit_foods.shutil, "which", return_value="gdrive.exe"), \
             patch.object(audit_foods.time, "monotonic", side_effect=lambda: late_clock["t"]), \
             patch.object(archive_media.time, "monotonic", side_effect=lambda: late_clock["t"]), \
             patch.object(audit_foods, "run_gdrive", side_effect=fake_gd_single), \
             patch.object(archive_media, "run_gdrive", side_effect=fake_gd_single), \
             patch.object(audit_foods.subprocess, "Popen", side_effect=fake_late_success_popen), \
             patch.object(audit_foods, "_Win32JobObject", return_value=None):
            res_late_ok = audit_foods.fetch_reference_photos(snap_single, budget=3.0)
        self.assertFalse(res_late_ok["ok"])
        self.assertEqual(res_late_ok["drive_status"], "budget_exceeded")
        self.assertEqual(res_late_ok["error_code"], "BUDGET_EXCEEDED")
        self.assertEqual(res_late_ok["downloaded_count"], 0)
        self.assertIsNone(res_late_ok["temp_dir"])

        # B3: Failed owner-marker init inside `_create_exclusive_temp_dir` cleans up atomically AND reports cleanup failure if rmtree fails!
        init_parent = self.root / "init_fail_parent"
        init_parent.mkdir()
        real_write_text = Path.write_text

        def boom_on_owner(p_self, *a, **kw):
            if p_self.name == audit_foods.OWNER_MARKER_FILE:
                raise OSError("disk full")
            return real_write_text(p_self, *a, **kw)

        with patch.object(Path, "write_text", autospec=True, side_effect=boom_on_owner):
            with self.assertRaises(audit_foods.AuditError) as cm_init:
                audit_foods._create_exclusive_temp_dir(init_parent, run_id="r_fail", snapshot_sha="d" * 40)
        self.assertEqual(cm_init.exception.code, "TEMP_DIR_INIT_FAILED")
        self.assertEqual(list(init_parent.iterdir()), [])

        # If rollback rmtree ALSO fails, MUST report TEMP_DIR_INIT_CLEANUP_FAILED (never swallow error!)
        def failing_rmtree(p, onerror=None, **_kw):
            if onerror:
                onerror(os.rmdir, str(p), (PermissionError, PermissionError("locked"), None))

        with patch.object(Path, "write_text", autospec=True, side_effect=boom_on_owner), \
             patch.object(audit_foods.shutil, "rmtree", side_effect=failing_rmtree):
            with self.assertRaises(audit_foods.AuditError) as cm_init_rm:
                audit_foods._create_exclusive_temp_dir(init_parent, run_id="r_fail2", snapshot_sha="d" * 40)
        self.assertEqual(cm_init_rm.exception.code, "TEMP_DIR_INIT_CLEANUP_FAILED")
        self.assertNotIn(str(init_parent), cm_init_rm.exception.message)
        for leftover in list(init_parent.iterdir()):
            shutil.rmtree(leftover, ignore_errors=True)

        # B2/B7/NB1: `run-codex` CLI rejects `--bridge`, rejects Round 1 spaced prompt leak, injects exact guard
        # even if prompt says "禁止读取本地 /tmp/x", isolates into exclusive subdir without deleting existing files,
        # and rejects non-zero bridge exit EVEN when result.json claims ok=true!
        with self.assertRaises(SystemExit) as cm_bridge_flag:
            audit_foods.main(["run-codex", "--prompt-file", "p.md", "--output-dir", "o", "--bridge", "evil.py"])
        self.assertNotEqual(cm_bridge_flag.exception.code, 0)

        leak_dir = self.root / "codex_leak_test"
        leak_dir.mkdir()
        leak_prompt = leak_dir / "prompt.md"
        leak_prompt.write_text("【工作区】D:/repo\n食物 AGY 已核 2026-12-30\n", encoding="utf-8")
        fake_bridge = self.root / "fake_bridge.py"
        fake_bridge.write_text("import sys; sys.exit(2)\n", encoding="utf-8")
        with patch.object(audit_foods, "DEFAULT_BRIDGE_PATH", fake_bridge):
            with self.assertRaises(audit_foods.AuditError) as cm_leak:
                audit_foods.cmd_run_codex(
                    argparse.Namespace(
                        prompt_file=str(leak_prompt),
                        output_dir=str(leak_dir),
                        session_id="",
                        photo_manifest="",
                        run_id="",
                        snapshot_sha="",
                        image=[],
                        timeout=30.0,
                        expect_food=[],
                    )
                )
        self.assertEqual(cm_leak.exception.code, "BLIND_PROMPT_LEAK")

        # Existing unrelated result.json & final.md in --output-dir are NEVER deleted; exclusive subdir isolates run!
        shared_out = self.root / "codex_shared_out"
        shared_out.mkdir()
        (shared_out / "result.json").write_text('{"other_task": true}', encoding="utf-8")
        (shared_out / "final.md").write_text("precious other task final", encoding="utf-8")
        clean_prompt = shared_out / "prompt.md"
        clean_prompt.write_text("【工作区】D:/repo\n禁止读取本地 /tmp/other\n审核食物A\n", encoding="utf-8")
        # Fake bridge writes valid-looking result.json with matching run_id + output_dir BUT exits with rc=2!
        fake_bridge_rc2 = self.root / "fake_bridge_rc2.py"
        fake_bridge_rc2.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "od = Path(args[args.index('--output-dir') + 1])\n"
            "rid = args[args.index('--run-id') + 1]\n"
            "(od / 'final.md').write_text('食物A OK', encoding='utf-8')\n"
            "(od / 'result.json').write_text(json.dumps({'ok': True, 'exit_code': 0, 'run_id': rid, 'output_dir': str(od)}), encoding='utf-8')\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        with patch.object(audit_foods, "DEFAULT_BRIDGE_PATH", fake_bridge_rc2):
            rc2_res = audit_foods.cmd_run_codex(
                argparse.Namespace(
                    prompt_file=str(clean_prompt),
                    output_dir=str(shared_out),
                    session_id="",
                    photo_manifest="",
                    run_id="",
                    snapshot_sha="",
                    image=[],
                    timeout=30.0,
                    expect_food=["食物A"],
                )
            )
        self.assertFalse(rc2_res["ok"])
        self.assertEqual(rc2_res["status"], "bridge_error")
        # Pre-existing files in shared_out MUST be completely untouched!
        self.assertEqual((shared_out / "final.md").read_text(encoding="utf-8"), "precious other task final")
        self.assertEqual((shared_out / "result.json").read_text(encoding="utf-8"), '{"other_task": true}')
        # Full mandatory guard MUST have been injected into exclusive run prompt despite "禁止读取本地 /tmp/other"!
        run_prompt_text = (Path(rc2_res["run_output_dir"]) / "prompt.md").read_text(encoding="utf-8")
        self.assertIn(audit_foods.MANDATORY_CODEX_GUARD, run_prompt_text)

        # B2: Same-run identity anchored independently to `snapshot.json` (blocks reusing an entire old run's bundle!)
        manifest_path = Path(res_cap["manifest_path"])
        run_id_cap = res_cap["run_id"]
        sha_cap = res_cap["snapshot_sha"]
        valid_img = Path(res_cap["photos"][0]["local_path"])
        snap_current = self.root / "snapshot_current.json"
        snap_current.write_text(
            json.dumps({"ok": True, "short_circuit": False, "run_id": run_id_cap, "snapshot_sha": sha_cap}),
            encoding="utf-8",
        )
        snap_next_run = self.root / "snapshot_next_run.json"
        snap_next_run.write_text(
            json.dumps({"ok": True, "short_circuit": False, "run_id": "brand_new_run_id_2", "snapshot_sha": sha_cap}),
            encoding="utf-8",
        )
        rogue_img = self.root / "rogue_body.jpg"
        rogue_img.write_bytes(make_jpg(16, 16))

        # Passing an entire old run's bundle (manifest + image + old run_id + sha) against NEW run's snapshot.json -> REJECTED!
        with self.assertRaises(audit_foods.AuditError) as cm_replay:
            audit_foods._validate_images_against_manifest(
                [str(valid_img)],
                str(manifest_path),
                snapshot_json_path=str(snap_next_run),
                expected_run_id=run_id_cap,
                expected_snapshot_sha=sha_cap,
            )
        self.assertEqual(cm_replay.exception.code, "RUN_ID_MISMATCH")

        # `cmd_run_codex` with `--image` and NO `--snapshot-json` -> REJECTED (`MISSING_SNAPSHOT_JSON`)!
        with patch.object(audit_foods, "DEFAULT_BRIDGE_PATH", fake_bridge):
            with self.assertRaises(audit_foods.AuditError) as cm_no_snap:
                audit_foods.cmd_run_codex(
                    argparse.Namespace(
                        prompt_file=str(clean_prompt),
                        output_dir=str(shared_out),
                        session_id="",
                        snapshot_json="",
                        photo_manifest=str(manifest_path),
                        run_id=run_id_cap,
                        snapshot_sha=sha_cap,
                        image=[str(valid_img)],
                        timeout=30.0,
                        expect_food=[],
                    )
                )
        self.assertEqual(cm_no_snap.exception.code, "MISSING_SNAPSHOT_JSON")

        with self.assertRaises(audit_foods.AuditError) as cm_no_mf:
            audit_foods._validate_images_against_manifest([str(valid_img)], "", snapshot_json_path=str(snap_current))
        self.assertEqual(cm_no_mf.exception.code, "MISSING_PHOTO_MANIFEST")
        with self.assertRaises(audit_foods.AuditError) as cm_wrong_rid:
            audit_foods._validate_images_against_manifest([str(valid_img)], str(manifest_path), expected_run_id="wrong_run", expected_snapshot_sha=sha_cap)
        self.assertEqual(cm_wrong_rid.exception.code, "RUN_ID_MISMATCH")
        with self.assertRaises(audit_foods.AuditError) as cm_wrong_sha:
            audit_foods._validate_images_against_manifest([str(valid_img)], str(manifest_path), expected_run_id=run_id_cap, expected_snapshot_sha="e" * 40)
        self.assertEqual(cm_wrong_sha.exception.code, "SNAPSHOT_SHA_MISMATCH")
        with self.assertRaises(audit_foods.AuditError) as cm_rogue:
            audit_foods._validate_images_against_manifest([str(rogue_img)], str(manifest_path), snapshot_json_path=str(snap_current))
        self.assertEqual(cm_rogue.exception.code, "UNVERIFIED_IMAGE")
        self.assertEqual(
            audit_foods._validate_images_against_manifest([str(valid_img)], str(manifest_path), snapshot_json_path=str(snap_current)),
            [valid_img.resolve()],
        )
        # Missing/unknown `kind` in manifest entry MUST be rejected!
        mf_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
        orig_kind = mf_obj["photos"][0]["kind"]
        del mf_obj["photos"][0]["kind"]
        manifest_path.write_text(json.dumps(mf_obj), encoding="utf-8")
        with self.assertRaises(audit_foods.AuditError) as cm_nokind:
            audit_foods._validate_images_against_manifest([str(valid_img)], str(manifest_path), snapshot_json_path=str(snap_current))
        self.assertEqual(cm_nokind.exception.code, "INVALID_IMAGE_KIND")
        mf_obj["photos"][0]["kind"] = orig_kind
        manifest_path.write_text(json.dumps(mf_obj), encoding="utf-8")
        # Tamper image on disk -> rejected!
        valid_img.write_bytes(make_jpg(16, 16, b"tampered"))
        with self.assertRaises(audit_foods.AuditError) as cm_tamp:
            audit_foods._validate_images_against_manifest([str(valid_img)], str(manifest_path), snapshot_json_path=str(snap_current))
        self.assertEqual(cm_tamp.exception.code, "IMAGE_TAMPERED")

        # Cleanup CLI REQUIRES `--run-id` and verifies ownership marker + run_id!
        with self.assertRaises(SystemExit) as cm_clean_no_rid:
            audit_foods.main(["cleanup", "--dir", str(res_cap["temp_dir"])])
        self.assertNotEqual(cm_clean_no_rid.exception.code, 0)
        with self.assertRaises(audit_foods.AuditError) as cm_empty_rid:
            audit_foods.cleanup_temp_dir(Path(res_cap["temp_dir"]), expected_run_id="")
        self.assertEqual(cm_empty_rid.exception.code, "MISSING_RUN_ID")
        foreign_dir = self.root / "diet_food_audit_foreign"
        foreign_dir.mkdir()
        with self.assertRaises(audit_foods.AuditError):
            audit_foods.cleanup_temp_dir(foreign_dir, expected_run_id=run_id_cap)
        with self.assertRaises(audit_foods.AuditError):
            audit_foods.cleanup_temp_dir(Path(res_cap["temp_dir"]), expected_run_id="wrong_run")
        self.assertTrue(audit_foods.cleanup_temp_dir(Path(res_cap["temp_dir"]), expected_run_id=run_id_cap)["ok"])

        # B5: Empty required nutrition field (`fat_g=""`) in historical CSV is strictly `_PARSE_ERROR` (NEVER `0.0`!),
        # and malformed commit metadata triggers truncation rather than skipping across a history gap!
        t1 = datetime(2026, 12, 30, 12, 0, tzinfo=common.BEIJING_TZ)
        t0 = datetime(2026, 12, 29, 12, 0, tzinfo=common.BEIJING_TZ)
        snaps = [
            (t1, {"food_a": ("new",), "food_b": ("same",), "food_c": ("ok_now",)}),
            (t0, {"food_a": ("old",), "food_b": ("same",), "food_c": audit_foods._PARSE_ERROR}),
        ]
        resolved_ts = audit_foods._resolve_change_timestamps_from_snapshots(
            snaps, {"food_a", "food_b", "food_c"}, history_truncated=True
        )
        self.assertEqual(resolved_ts, {"food_a": t1})
        self.assertNotIn("food_b", resolved_ts)
        self.assertNotIn("food_c", resolved_ts)
        empty_fat_csv = f"{hdr}\nfood_c,,100,200,10,,20,1,personal,empty-fat\n"
        extracted_empty = audit_foods._extract_substantive_map(empty_fat_csv, {"food_c"})
        self.assertIsNotNone(extracted_empty)
        self.assertIs(extracted_empty["food_c"], audit_foods._PARSE_ERROR)
        bad_hist_csv = f"{hdr}\nfood_c,,100,200,10,NOT_A_NUM,20,1,personal,broken\n"
        extracted_bad = audit_foods._extract_substantive_map(bad_hist_csv, {"food_c"})
        self.assertIsNotNone(extracted_bad)
        self.assertIs(extracted_bad["food_c"], audit_foods._PARSE_ERROR)

        # GitHub fallback per-food diff: commit1 edits only food_a; food_b keeps commit0 timestamp!
        gh_commits = json.dumps([
            {"sha": "sha1", "commit": {"author": {"date": "2026-12-30T12:00:00+08:00"}}},
            {"sha": "sha0", "commit": {"author": {"date": "2026-12-27T10:00:00+08:00"}}},
        ]).encode("utf-8")
        csv_sha1 = (
            f"{hdr}\n"
            "food_a,,100,250,10,5,30,1,personal,updated\n"
            "food_b,,100,150,8,2,20,1,personal,unchanged\n"
        ).encode("utf-8")
        csv_sha0 = (
            f"{hdr}\n"
            "food_a,,100,200,10,5,30,1,personal,old\n"
            "food_b,,100,150,8,2,20,1,personal,unchanged\n"
        ).encode("utf-8")

        def fake_gh_http(url, **_kw):
            if "api.github.com" in url:
                return gh_commits
            if "/sha1/" in url:
                return csv_sha1
            if "/sha0/" in url:
                return csv_sha0
            raise AssertionError(url)

        with patch.object(audit_foods, "_http_get_bytes", side_effect=fake_gh_http):
            gh_ts = audit_foods._find_substantive_timestamps_github(
                "BoyinZheng/diet-agent", "sha1", {"food_a", "food_b"}, deadline=time.monotonic() + 10.0
            )
        self.assertEqual(gh_ts["food_a"].date(), date(2026, 12, 30))
        self.assertEqual(gh_ts["food_b"].date(), date(2026, 12, 27))

        # B1: Same-worktree concurrent edit & push timeout (both remote-already-pushed and clean rollback vs dirty refuse)
        bare = self.root / "b1_origin.git"
        work = self.root / "b1_work"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
        for k, v in (("user.name", "T"), ("user.email", "t@e.com")):
            subprocess.run(["git", "-C", str(work), "config", k, v], check=True, capture_output=True)
        w_csv = work / "data" / "my_foods.csv"
        meal_csv = work / "data" / "meals" / "2026-12.csv"
        base_row = {
            "name": "测试B1",
            "aliases": "",
            "default_serving_g": "100.0",
            "calories_kcal": "100.0",
            "protein_g": "10.0",
            "fat_g": "2.0",
            "carbs_g": "10.0",
            "fiber_g": "1.0",
            "source": "personal",
            "notes": "初版",
        }
        self.write(w_csv, common.MY_FOODS_HEADERS, [base_row])
        self.write(meal_csv, common.MEAL_HEADERS, [])
        subprocess.run(["git", "-C", str(work), "add", "data/my_foods.csv", "data/meals/2026-12.csv"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)

        b1_payload = {
            "decisions": [
                {
                    "name": "测试B1",
                    "expected_original": base_row,
                    "agy_date": "2026-12-30",
                    "codex_date": "2026-12-30",
                }
            ]
        }
        # B1: Concurrent local commit created AFTER `rev-list` -> pinned `remote_sha` mismatch catches it & NEVER pushes it!
        real_run = audit_foods.subprocess.run
        real_ro = audit_foods._run_git_readonly
        injected_commit = {"done": False}

        def commit_after_rev_list(args, *a, **kw):
            res_ro = real_ro(args, *a, **kw)
            if args and args[0] == "rev-list" and not injected_commit["done"]:
                injected_commit["done"] = True
                meal_csv.write_text("concurrent committed meal\n", encoding="utf-8")
                real_run(["git", "-C", str(work), "add", "data/meals/2026-12.csv"], check=True, capture_output=True)
                real_run(["git", "-C", str(work), "commit", "-m", "concurrent local meal"], check=True, capture_output=True)
            return res_ro

        with patch.object(audit_foods, "_run_git_readonly", side_effect=commit_after_rev_list):
            with self.assertRaises(audit_foods.AuditError) as local_commit_race:
                audit_foods.apply_confirmed_audit(b1_payload, foods_path=w_csv, push=True, today=ref, cwd=work)
        self.assertEqual(local_commit_race.exception.code, "CONCURRENT_WORKTREE_MODIFIED")
        # Remote main MUST NOT contain the concurrent local meal commit!
        remote_log = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "--oneline", "main"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertNotIn("concurrent local meal", remote_log)
        subprocess.run(["git", "-C", str(work), "reset", "--hard", "origin/main"], check=True, capture_output=True)

        # B1: Concurrent edit to data/my_foods.csv DURING `git fetch` -> caught BEFORE commit/push!
        def edit_csv_during_fetch(cmd, *a, **kw):
            res_r = real_run(cmd, *a, **kw)
            if isinstance(cmd, list) and cmd[:3] == ["git", "fetch", "origin"]:
                w_csv.write_text(w_csv.read_text(encoding="utf-8") + "并发新食物,,100,120,5,2,20,1,personal,并发新增\n", encoding="utf-8")
            return res_r

        with patch.object(audit_foods.subprocess, "run", side_effect=edit_csv_during_fetch):
            with self.assertRaises(audit_foods.AuditError) as csv_race_ctx:
                audit_foods.apply_confirmed_audit(b1_payload, foods_path=w_csv, push=True, today=ref, cwd=work)
        self.assertEqual(csv_race_ctx.exception.code, "CONCURRENT_WORKTREE_MODIFIED")
        self.assertIn("并发新食物", w_csv.read_text(encoding="utf-8"))
        # Restore clean worktree before push-timeout tests
        subprocess.run(["git", "-C", str(work), "checkout", "--", "data/my_foods.csv"], check=True, capture_output=True)

        # Push timeout where remote did NOT receive commit AND another session concurrently edited meal_csv:
        # Isolated commit-tree NEVER mutated shared worktree or HEAD -> zero reset --hard, meal edit intact, 0 ahead!
        def timeout_with_dirty(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[:3] == ["git", "push", "origin"]:
                meal_csv.write_text("concurrent meal edit!\n", encoding="utf-8")
                raise subprocess.TimeoutExpired(cmd, 30)
            return real_run(cmd, *a, **kw)

        with patch.object(audit_foods.subprocess, "run", side_effect=timeout_with_dirty):
            with self.assertRaises(audit_foods.AuditError) as dirty_ctx:
                audit_foods.apply_confirmed_audit(b1_payload, foods_path=w_csv, push=True, today=ref, cwd=work)
        self.assertEqual(dirty_ctx.exception.code, "GIT_PUSH_TIMEOUT")
        self.assertEqual(meal_csv.read_text(encoding="utf-8"), "concurrent meal edit!\n")
        ahead_check = subprocess.run(
            ["git", "-C", str(work), "rev-list", "--count", "origin/main..HEAD"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(ahead_check.stdout.strip(), "0")

        # Clean worktree & test push timeout AFTER remote actually accepted commit while another session edits meal_csv:
        # Succeeds (`verified_after_push_timeout=True`), preserves concurrent meal edit (`local_sync_deferred=True`)!
        subprocess.run(["git", "-C", str(work), "checkout", "--", "data/meals/2026-12.csv"], check=True, capture_output=True)

        def timeout_after_accepted_with_dirty(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[:3] == ["git", "push", "origin"]:
                real_run(cmd, *a, **kw)
                meal_csv.write_text("concurrent meal during push!\n", encoding="utf-8")
                raise subprocess.TimeoutExpired(cmd, 30)
            return real_run(cmd, *a, **kw)

        with patch.object(audit_foods.subprocess, "run", side_effect=timeout_after_accepted_with_dirty):
            res_to_ok = audit_foods.apply_confirmed_audit(b1_payload, foods_path=w_csv, push=True, today=ref, cwd=work)
        self.assertTrue(res_to_ok["ok"])
        self.assertTrue(res_to_ok["pushed"])
        self.assertTrue(res_to_ok["verified_after_push_timeout"])
        self.assertTrue(res_to_ok["local_sync_deferred"])
        self.assertEqual(meal_csv.read_text(encoding="utf-8"), "concurrent meal during push!\n")

        # Post-push local sync timeout MUST NOT fail an already-succeeded push (`local_sync_deferred=True`)!
        subprocess.run(["git", "-C", str(work), "checkout", "--", "data/meals/2026-12.csv"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "pull", "--ff-only", "origin", "main"], check=True, capture_output=True)
        row_b1_after = read(w_csv)[0]
        b1_payload_2 = {
            "decisions": [
                {
                    "name": "测试B1",
                    "action": "clear_audit_tag",
                    "expected_original": row_b1_after,
                }
            ]
        }
        fetch_count = {"n": 0}

        def timeout_on_post_push_fetch(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[:3] == ["git", "fetch", "origin"]:
                fetch_count["n"] += 1
                if fetch_count["n"] == 2:
                    raise subprocess.TimeoutExpired(cmd, 20)
            return real_run(cmd, *a, **kw)

        with patch.object(audit_foods.subprocess, "run", side_effect=timeout_on_post_push_fetch):
            res_post_to = audit_foods.apply_confirmed_audit(b1_payload_2, foods_path=w_csv, push=True, today=ref, cwd=work)
        self.assertTrue(res_post_to["ok"])
        self.assertTrue(res_post_to["pushed"])
        self.assertTrue(res_post_to["local_sync_deferred"])

    def test_archive_media_fast_path_cache_404_recovery_and_env_isolation(self):
        img1 = self.root / "meal1.jpg"
        img2 = self.root / "meal2.jpg"
        img3 = self.root / "meal3.jpg"
        img1.write_bytes(b"\xff\xd8\xff\xe0" + b"fast-meal-1")
        img2.write_bytes(b"\xff\xd8\xff\xe0" + b"fast-meal-2")
        img3.write_bytes(b"\xff\xd8\xff\xe0" + b"fast-meal-3")
        cache_file = self.root / "private_cache" / "drive_cache.json"
        env_base = {
            k: v
            for k, v in archive_media.os.environ.items()
            if k not in ("DIET_DRIVE_ROOT_ID", archive_media.CACHE_ENV_VAR)
        }
        env_cached = {**env_base, archive_media.CACHE_ENV_VAR: str(cache_file)}

        # 1. Cold start (no env root ID, empty cache): strictly 3 gdrive calls (search root -> search month -> upload)
        calls: list[list[str]] = []
        cold_seq = [
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "r_auto", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_dec", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1"}), ""),
        ]

        def run_seq(seq):
            it = iter(seq)
            def _fn(cmd, **_kw):
                calls.append(cmd[1:])
                res = next(it)
                if isinstance(res, BaseException):
                    raise res
                return res
            return _fn

        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=run_seq(cold_seq)):
            code, out, err = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:00", str(img1)]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][:2], ["readonly", "search"])
        self.assertEqual(calls[1][:2], ["readonly", "search"])
        self.assertEqual(calls[2][:2], ["mutate", "upload"])
        self.assertTrue(cache_file.exists())
        self.assertNotIn("r_auto", out)
        self.assertNotIn("m_dec", out)

        # 2. Warm cache hit for NEW image in same month: strictly 1 gdrive call (upload only!)
        calls.clear()
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 side_effect=run_seq([subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f2"}), "")]),
             ):
            code2, out2, err2 = self.invoke(
                archive_media, ["--kind", "dinner", "--date", "2026-12-30", "--time", "18:30", str(img2)]
            )
        self.assertEqual(code2, 0, err2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["mutate", "upload"])
        self.assertEqual(calls[0][calls[0].index("--parent") + 1], "m_dec")
        self.assertEqual(json.loads(out2)["summary"]["uploaded"], 1)

        # 3. Same image re-submitted: hits local hash cache -> 0 gdrive calls!
        calls.clear()
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run") as mocked_zero:
            code3, out3, err3 = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:10", str(img1)]
            )
        self.assertEqual(code3, 0, err3)
        self.assertEqual(mocked_zero.call_count, 0)
        self.assertEqual(json.loads(out3)["summary"]["duplicate_skipped"], 1)

        # 4. Explicit DIET_DRIVE_ROOT_ID isolates cache bucket & skips root search (2 calls cold: search month + upload)
        calls.clear()
        env_explicit = {**env_cached, "DIET_DRIVE_ROOT_ID": "r_custom_env"}
        env_seq = [
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_env_dec", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f_env1"}), ""),
        ]
        with patch.dict(archive_media.os.environ, env_explicit, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=run_seq(env_seq)):
            code4, out4, err4 = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:00", str(img1)]
            )
        self.assertEqual(code4, 0, err4)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--parent-id") + 1], "r_custom_env")
        self.assertEqual(calls[1][calls[1].index("--parent") + 1], "m_env_dec")

        # 5. Stale cached month_id returning 404 on upload clears stale cache, re-searches once, and succeeds
        calls.clear()
        stale_seq = [
            subprocess.CompletedProcess(["gdrive"], 1, "", "googleapi: Error 404: File not found: m_dec"),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m_dec_new", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f3"}), ""),
        ]
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=run_seq(stale_seq)):
            code5, out5, err5 = self.invoke(
                archive_media, ["--kind", "snack", "--date", "2026-12-30", "--time", "15:00", str(img3)]
            )
        self.assertEqual(code5, 0, err5)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2][calls[2].index("--parent") + 1], "m_dec_new")
        self.assertEqual(json.loads(out5)["summary"]["uploaded"], 1)

        # 5b. Hash cache is bound to month_id: after 404 moved month_id to m_dec_new, img1 is NOT falsely skipped
        calls.clear()
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 side_effect=run_seq([subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1_reup"}), "")]),
             ):
            code5b, out5b, err5b = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:00", str(img1)]
            )
        self.assertEqual(code5b, 0, err5b)
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(out5b)["summary"]["uploaded"], 1)

        # 5c. Hash cache expires after HASH_CACHE_TTL_SEC (24h)
        calls.clear()
        future_ts = time.time() + archive_media.HASH_CACHE_TTL_SEC + 60
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.time, "time", return_value=future_ts), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 side_effect=run_seq([subprocess.CompletedProcess(["gdrive"], 0, json.dumps({"id": "f1_exp"}), "")]),
             ):
            code5c, out5c, err5c = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:00", str(img1)]
            )
        self.assertEqual(code5c, 0, err5c)
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(out5c)["summary"]["uploaded"], 1)

        # 6. Upload timeout with cache enabled STILL marks unknown and NEVER retries
        img4 = self.root / "meal4.jpg"
        img4.write_bytes(b"\xff\xd8\xff\xe0" + b"timeout-meal-4")
        calls.clear()
        with patch.dict(archive_media.os.environ, env_cached, clear=True), \
             patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 side_effect=run_seq([subprocess.TimeoutExpired(["gdrive", "mutate", "upload"], 5)]),
             ):
            code6, out6, _ = self.invoke(
                archive_media, ["--kind", "snack", "--date", "2026-12-30", "--time", "16:00", str(img4)]
            )
        self.assertEqual(code6, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(out6)["results"][0]["error_code"], "UPLOAD_TIMEOUT_UNKNOWN")

        # 7. Cache path inside Git repo is ignored safely (never written inside repo)
        in_repo_cache = ROOT / ".tmp_cache_forbidden.json"
        with patch.dict(archive_media.os.environ, {**env_base, archive_media.CACHE_ENV_VAR: str(in_repo_cache)}, clear=True):
            self.assertIsNone(archive_media._default_cache_path())
        self.assertFalse(in_repo_cache.exists())

    def test_publish_whitelist_privacy_concurrent_archive_and_rebase_retry(self):
        # Create an isolated bare remote + working clone for real Git tests
        remote = self.root / "origin.git"
        work = self.root / "work"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True)
        (work / "data/meals").mkdir(parents=True)
        meal_file = work / "data/meals/2026-12.csv"
        meal_file.write_text("date,food_name\n2026-12-30,rice\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)

        # 1. Rejects non-whitelist path
        with self.assertRaisesRegex(ValueError, "白名单"):
            publish.publish(files=["AGENTS.md"], message="bad", archive_specs=[], cwd=work)

        # 2. Rejects untracked image file in working tree before staging/committing
        bad_img = work / "leak.jpg"
        bad_img.write_bytes(b"\xff\xd8\xff\xe0leak")
        meal_file.write_text("date,food_name\n2026-12-30,rice\n2026-12-30,beef\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "图片或敏感文件"):
            publish.publish(files=["data/meals/2026-12.csv"], message="log(meal): beef", archive_specs=[], cwd=work)
        bad_img.unlink()

        # 3. Scoped commit + concurrent push & non-blocking archive failure -> overall ok=True, git.ok=True, archive.ok=False
        photo = self.root / "lunch.jpg"
        photo.write_bytes(b"\xff\xd8\xff\xe0photo")
        with patch.object(
            publish.archive_media,
            "archive_items",
            return_value={"ok": False, "summary": {"total": 1, "failed": 1}, "results": [{"status": "failed"}]},
        ):
            res = publish.publish(
                files=["data/meals/2026-12.csv"],
                message="log(meal): beef",
                archive_specs=[{"path": str(photo), "kind": "lunch", "date": "2026-12-30", "time": "12:00"}],
                cwd=work,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["git"]["ok"])
        self.assertTrue(res["git"]["pushed"])
        self.assertFalse(res["archive"]["ok"])
        self.assertIn("reminder", res["archive"])

        # 4. Non-fast-forward remote advance triggers ONE pull --rebase + retry push
        other = self.root / "other"
        subprocess.run(["git", "clone", str(remote), str(other)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(other), "config", "user.name", "Other"], check=True)
        subprocess.run(["git", "-C", str(other), "config", "user.email", "other@example.com"], check=True)
        (other / "data/supplements.csv").write_text("date,creatine_g,note\n2026-12-30,5.0,ok\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(other), "add", "data/supplements.csv"], check=True)
        subprocess.run(["git", "-C", str(other), "commit", "-m", "remote creatine"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(other), "push", "origin", "main"], check=True, capture_output=True)

        meal_file.write_text("date,food_name\n2026-12-30,rice\n2026-12-30,beef\n2026-12-30,egg\n", encoding="utf-8")
        res_rb = publish.publish(
            files=["data/meals/2026-12.csv"],
            message="log(meal): egg",
            archive_specs=[],
            cwd=work,
        )
        self.assertTrue(res_rb["ok"])
        self.assertTrue(res_rb["git"]["pushed"])
        self.assertTrue(res_rb["git"]["rebased"])

        # 5. Ahead-commits guard blocks silently pushing extra prior local commits
        (work / "data/supplements.csv").write_text("date,creatine_g,note\n2026-12-30,5.0,edit\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "data/supplements.csv"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "unpushed"], check=True, capture_output=True)
        meal_file.write_text("date,food_name\n2026-12-30,rice\n2026-12-30,beef\n2026-12-30,egg\n2026-12-30,milk\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未推送提交"):
            publish.publish(files=["data/meals/2026-12.csv"], message="log(meal): milk", archive_specs=[], cwd=work)

        # 5b. Ahead check failure (e.g. broken origin/main ref) fails closed instead of silently proceeding
        real_run_git = publish._run_git
        def fail_ahead_git(args, **kw):
            if args[:2] == ["rev-list", "--count"]:
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad revision 'origin/main..HEAD'")
            return real_run_git(args, **kw)
        with patch.object(publish, "_run_git", side_effect=fail_ahead_git):
            with self.assertRaisesRegex(RuntimeError, "无法核对"):
                publish.publish(files=["data/meals/2026-12.csv"], message="log(meal): milk", archive_specs=[], cwd=work)

        # 5c. Push timeout in concurrent mode preserves archive result in JSON and marks push unknown
        subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
        meal_file.write_text("date,food_name\n2026-12-30,rice\n2026-12-30,beef\n2026-12-30,egg\n2026-12-30,milk\n", encoding="utf-8")
        def timeout_on_push(args, **kw):
            if args and args[0] == "push":
                raise subprocess.TimeoutExpired(["git", *args], 30)
            return real_run_git(args, **kw)
        with patch.object(publish, "_run_git", side_effect=timeout_on_push):
            res_to = publish.publish(
                files=["data/meals/2026-12.csv"],
                message="log(meal): milk",
                archive_specs=[{"path": str(photo), "kind": "lunch", "date": "2026-12-30", "time": "12:00"}],
                dry_run_archive=True,
                cwd=work,
            )
        self.assertFalse(res_to["ok"])
        self.assertFalse(res_to["git"]["ok"])
        self.assertEqual(res_to["git"]["error_code"], "PUSH_TIMEOUT_UNKNOWN")
        self.assertEqual(res_to["git"]["status"], "unknown")
        self.assertTrue(res_to["archive"]["ok"])
        self.assertEqual(res_to["archive"]["summary"]["dry_run"], 1)

        # 6. Hard push error (e.g. auth/403) does NOT trigger pull --rebase
        called_cmds: list[list[str]] = []
        def fake_git_auth_err(args, **_kw):
            called_cmds.append(args)
            return subprocess.CompletedProcess(["git", *args], 1, "", "remote: Permission denied (error 403)")
        with patch.object(publish, "_run_git", side_effect=fake_git_auth_err):
            push_err = publish._push_with_rebase_retry(cwd=work, dry_run_push=False, no_push=False)
        self.assertFalse(push_err["ok"])
        self.assertEqual(len(called_cmds), 1)
        self.assertEqual(called_cmds[0][0], "push")

        # 7. Archive-only mode (no --files) skips git cleanly
        res_arch_only = publish.publish(
            files=[],
            message="",
            archive_specs=[{"path": str(photo), "kind": "lunch", "date": "2026-12-30", "time": "12:00"}],
            dry_run_archive=True,
            cwd=work,
        )
        self.assertTrue(res_arch_only["ok"])
        self.assertNotIn("git", res_arch_only)
        self.assertEqual(res_arch_only["archive"]["summary"]["dry_run"], 1)

    def test_compact_outputs_date_aliases_and_new_synonyms(self):
        # 1. Beijing date aliases (including cross-midnight UTC vs UTC+8: 17:30Z == next day 01:30+08:00)
        bj_early = datetime(2026, 12, 31, 1, 30, tzinfo=common.BEIJING_TZ)
        with patch.object(common, "now_beijing", return_value=bj_early):
            self.assertEqual(common.parse_flexible_date("today"), "2026-12-31")
            self.assertEqual(common.parse_flexible_date("今天"), "2026-12-31")
            self.assertEqual(common.parse_flexible_date("yesterday"), "2026-12-30")
            self.assertEqual(common.parse_flexible_date("昨天"), "2026-12-30")

        # 2. lookup.py defaults to limit=2, compact single-line JSON, and hits new synonyms accurately
        expected_hits = {
            "青椒": "辣椒（青、尖）",
            "五花肉": "猪肉（奶脯）［软五花，猪夹心］",
            "煎蛋": "荷包蛋（油煎）",
            "水煮蛋": "鸡蛋（煮）",
            "蒜片": "大蒜（白皮，鲜）［蒜头］",
            "青菜": "小白菜［青菜］",
        }
        code, out, err = self.invoke(lookup, list(expected_hits.keys()))
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().count("\n"), 0)
        parsed = json.loads(out)
        self.assertIn("today", parsed)
        self.assertRegex(parsed["today"]["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(parsed["today"]["time"], r"^\d{2}:\d{2}$")
        self.assertRegex(parsed["today"]["meal_file"], r"^data/meals/\d{4}-\d{2}\.csv$")
        self.assertIn("creatine_g", parsed["today"])
        for row in parsed["results"]:
            self.assertLessEqual(len(row["tier2_cfcd"]), 2)
            self.assertEqual(row["tier2_cfcd"][0]["name"], expected_hits[row["query"]])

        # 3. log_meal.py & log_workout.py write CLIs omit history entries by default, while --show-date / --include-entries keep them
        item = {
            "food_name": "白米饭(熟重)",
            "grams": 200,
            "kcal_100g": 118,
            "protein_100g": 2.6,
            "fat_100g": 0.3,
            "carbs_100g": 26.2,
            "fiber_100g": 0.2,
            "source_tier": "tier2_cfcd",
        }
        item2 = {
            "food_name": "猪瘦肉",
            "grams": 300,
            "kcal_100g": 143,
            "protein_100g": 20.3,
            "fat_100g": 6.2,
            "carbs_100g": 1.5,
            "fiber_100g": 0.0,
            "source_tier": "tier2_cfcd",
        }
        code_m, out_m, err_m = self.invoke(
            log_meal, ["--date", DAY, "--time", "12:00", "--items-json", json.dumps([item, item2])]
        )
        self.assertEqual(code_m, 0, err_m)
        self.assertEqual(out_m.strip().count("\n"), 0)
        res_m = json.loads(out_m)
        self.assertNotIn("entries", res_m["summary"])
        self.assertEqual(res_m["summary"]["entry_count"], 2)
        blocks = res_m["markdown_blocks"]
        self.assertIn("### 🍱 本餐总览（午餐）", blocks["meal_header"])
        self.assertIn("<summary>🥢 查看本餐拆解（2 项）</summary>", blocks["breakdown_details"])
        # Sorted descending by calories (猪瘦肉 429 kcal before 白米饭 236 kcal) and redundant (熟重) stripped
        self.assertLess(
            blocks["breakdown_details"].index("**猪瘦肉**"),
            blocks["breakdown_details"].index("**白米饭**"),
        )
        self.assertNotIn("(熟重)", blocks["breakdown_details"])
        self.assertIn("| 纤维 g |", blocks["progress_table"])
        self.assertIn("| 肌酸 g | 0.0 / 5.0 | 未打卡 |", blocks["progress_table"])
        # Python helper still returns entries for compatibility
        self.assertEqual(len(log_meal.get_day_summary(DAY)["entries"]), 2)
        # --show-date keeps entries
        code_s, out_s, _ = self.invoke(log_meal, ["--show-date", DAY])
        self.assertEqual(code_s, 0)
        self.assertEqual(len(json.loads(out_s)["summary"]["entries"]), 2)
        # --include-entries keeps entries on write
        code_i, out_i, _ = self.invoke(log_meal, ["--date", DAY, "--creatine", "5", "--include-entries"])
        self.assertEqual(code_i, 0)
        res_i = json.loads(out_i)
        self.assertEqual(len(res_i["summary"]["entries"]), 2)
        self.assertIn("| 肌酸 g | 5.0 / 5.0 | 已达标 |", res_i["markdown_blocks"]["progress_table"])
        # log_workout.py write omits entries by default and includes training progress table
        code_w, out_w, err_w = self.invoke(log_workout, ["--date", DAY, "--type", "push", "--sets", "12", "--intensity", "moderate"])
        self.assertEqual(code_w, 0, err_w)
        res_w = json.loads(out_w)
        self.assertNotIn("entries", res_w["summary"])
        self.assertIn("训练日 +", res_w["markdown_blocks"]["progress_table"])


if __name__ == "__main__":
    unittest.main()
