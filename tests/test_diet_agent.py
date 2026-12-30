from __future__ import annotations
import contextlib, copy, csv, io, json, subprocess, sys, tempfile, unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/diet-logger/scripts"
sys.path.insert(0, str(SCRIPTS))
import archive_media, common, log_meal, log_workout, lookup, sync_body_metrics, weekly_review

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
                self.assertTrue(row["notes"].strip())
        custom_foods = self.root / "foods.csv"
        lookup.MY_FOODS_PATH = custom_foods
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

    def test_archive_media_magic_bytes_dedupe_mixed_batch_and_cross_month(self):
        # JPEG bytes disguised with a .png filename (real Remote Agent upload behavior)
        jpg_bytes = b"\xff\xd8\xff\xdb\x00\x43\x00" + b"meal-photo-bytes"
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"label-photo-bytes"
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBP" + b"body-photo-bytes"
        heic_bytes = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
        self.assertEqual(archive_media.detect_image_format(jpg_bytes, ".png"), (".jpg", "image/jpeg"))
        self.assertEqual(archive_media.detect_image_format(png_bytes, ".jpg"), (".png", "image/png"))
        self.assertEqual(archive_media.detect_image_format(webp_bytes, ""), (".webp", "image/webp"))
        self.assertEqual(archive_media.detect_image_format(heic_bytes, ".bin"), (".heic", "image/heic"))
        with self.assertRaisesRegex(ValueError, "空"):
            archive_media.detect_image_format(b"", ".jpg")
        with self.assertRaisesRegex(ValueError, "无法识别"):
            archive_media.detect_image_format(b"plain text", ".txt")

        p_meal = self.root / "image.png"
        p_label = self.root / "label.dat"
        p_body = self.root / "tanita.bin"
        p_meal.write_bytes(jpg_bytes)
        p_label.write_bytes(png_bytes)
        p_body.write_bytes(webp_bytes)

        calls: list[list[str]] = []
        folders: dict[tuple[str, str], list[dict[str, str]]] = {}
        files_by_folder: dict[str, list[dict[str, str]]] = {}
        staged_parents: list[Path] = []
        next_id = iter(f"id_{i}" for i in range(1, 50))

        def fake_run(cmd, **_kwargs):
            args = cmd[1:]
            calls.append(args)
            if args[:2] == ["readonly", "search"]:
                parent = args[args.index("--parent-id") + 1]
                if "--name-exact" in args:
                    name = args[args.index("--name-exact") + 1]
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps(folders.get((parent, name), [])), ""
                    )
                token = args[args.index("--name-contains") + 1]
                found = [
                    f for f in files_by_folder.get(parent, []) if token in f["name"]
                ]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(found), "")
            if args[:2] == ["mutate", "mkdir"]:
                name = args[2]
                parent = args[args.index("--parent") + 1] if "--parent" in args else "root"
                fid = next(next_id)
                entry = {"id": fid, "name": name, "mimeType": archive_media.FOLDER_MIME}
                folders.setdefault((parent, name), []).append(entry)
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
            # Same-batch duplicate of p_meal with slightly later minute -> skipped before Drive call
            {"path": str(p_meal), "kind": "lunch", "date": "2026-12-30", "time": "12:17"},
            # Cross-month backfill
            {"path": str(p_body), "kind": "body", "date": "2026-11-30", "time": "08:05"},
        ]
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fake_run):
            code, out, err = self.invoke(
                archive_media, ["--items-json", json.dumps(items)]
            )
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["summary"], {"total": 4, "uploaded": 3, "duplicate_skipped": 1, "dry_run": 0, "failed": 0})
        self.assertTrue(res["results"][0]["drive_path"].startswith("DietAgent/2026-12/2026-12-30_1215_lunch_"))
        self.assertTrue(res["results"][0]["drive_path"].endswith(".jpg"))
        self.assertEqual(res["results"][0]["detected_mime"], "image/jpeg")
        self.assertTrue(res["results"][1]["drive_path"].endswith(".png"))
        self.assertEqual(res["results"][2]["status"], "duplicate_skipped")
        self.assertEqual(res["results"][2]["drive_path"], res["results"][0]["drive_path"])
        self.assertTrue(res["results"][3]["drive_path"].startswith("DietAgent/2026-11/2026-11-30_0805_body_"))
        self.assertTrue(res["results"][3]["drive_path"].endswith(".webp"))
        # Output never leaks Drive folder/file IDs or URLs
        self.assertNotIn("id_1", out)
        self.assertNotIn("drive.google.com", out)
        # Month lookup was reused once for 2026-12 (1 root search + 2 month searches total)
        month_searches = [c for c in calls if c[:2] == ["readonly", "search"] and "--name-exact" in c]
        self.assertEqual(len(month_searches), 3)
        # Staging happened strictly outside the Git repository and temp dirs were cleaned up
        for sp in staged_parents:
            self.assertFalse(sp.is_relative_to(ROOT.resolve()))
            self.assertFalse(sp.exists())

        # Re-running in a new session with a later timestamp deduplicates via Drive hash search
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=fake_run):
            code2, out2, _ = self.invoke(
                archive_media, ["--kind", "lunch", "--date", "2026-12-30", "--time", "12:25", str(p_meal)]
            )
        self.assertEqual(code2, 0)
        res2 = json.loads(out2)
        self.assertEqual(res2["summary"]["duplicate_skipped"], 1)
        self.assertEqual(res2["results"][0]["drive_path"], res["results"][0]["drive_path"])

    def test_archive_media_duplicate_folders_missing_cli_retry_and_root_id(self):
        img = self.root / "pic.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0" + b"abc")

        # 1. Dry-run succeeds without touching gdrive
        code, out, _ = self.invoke(archive_media, ["--kind", "dinner", "--dry-run", str(img)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["results"][0]["status"], "dry_run")

        # 2. Missing gdrive CLI fails cleanly with structured JSON
        with patch.object(archive_media.shutil, "which", return_value=None):
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
        self.assertEqual(code, 1)
        self.assertIn("未找到 gdrive CLI", json.loads(out)["results"][0]["error"])

        # 3. Duplicate root folders abort safely without uploading
        dup_roots = [
            {"id": "r1", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME},
            {"id": "r2", "name": "DietAgent", "mimeType": archive_media.FOLDER_MIME},
        ]
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(
                 archive_media.subprocess,
                 "run",
                 return_value=subprocess.CompletedProcess(["gdrive"], 0, json.dumps(dup_roots), ""),
             ) as mocked:
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
        self.assertEqual(code, 1)
        self.assertIn("同名文件夹", json.loads(out)["results"][0]["error"])
        self.assertEqual(mocked.call_count, 1)

        # 4. Readonly retries once on transient token timeout; DIET_DRIVE_ROOT_ID skips root search;
        #    mutate timeout is NOT blindly retried.
        seq = [
            subprocess.CompletedProcess(["gdrive"], 1, "", "context deadline exceeded"),
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m1", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),
            subprocess.TimeoutExpired(["gdrive", "mutate", "upload"], 5),
        ]
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=seq) as mocked:
            code, out, _ = self.invoke(
                archive_media, ["--kind", "dinner", "--root-id", "fixed_root", "--timeout", "5", str(img)]
            )
        self.assertEqual(code, 1)
        self.assertIn("超时", json.loads(out)["results"][0]["error"])
        # Exactly 4 calls: 1 failed month search + 1 retry + 1 hash search + 1 upload (no upload retry)
        self.assertEqual(mocked.call_count, 4)
        self.assertEqual(mocked.call_args_list[0].args[0][1:5], ["readonly", "search", "--parent-id", "fixed_root"])

        # 5. Plain-text mutate mkdir & mutate upload output still resolves folder via readonly search
        plain_seq = [
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),  # search month -> empty
            subprocess.CompletedProcess(["gdrive"], 0, "Created folder 2026-12\n", ""),  # plain-text mkdir
            subprocess.CompletedProcess(
                ["gdrive"], 0, json.dumps([{"id": "m2", "name": "2026-12", "mimeType": archive_media.FOLDER_MIME}]), ""
            ),  # fallback search month -> m2
            subprocess.CompletedProcess(["gdrive"], 0, "[]", ""),  # hash dedupe search -> empty
            subprocess.CompletedProcess(["gdrive"], 0, "Uploaded file ok\n", ""),  # plain-text upload
        ]
        with patch.object(archive_media.shutil, "which", return_value="/usr/bin/gdrive"), \
             patch.object(archive_media.subprocess, "run", side_effect=plain_seq):
            code, out, err = self.invoke(
                archive_media, ["--kind", "dinner", "--root-id", "fixed_root", str(img)]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["summary"]["uploaded"], 1)


if __name__ == "__main__":
    unittest.main()
