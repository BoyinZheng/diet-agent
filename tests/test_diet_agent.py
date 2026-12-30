from __future__ import annotations
import contextlib, copy, csv, io, json, subprocess, sys, tempfile, unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/diet-logger/scripts"
sys.path.insert(0, str(SCRIPTS))
import archive_media, audit_foods, common, log_meal, log_workout, lookup, sync_body_metrics, weekly_review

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
            code, out, err = self.invoke(archive_media, ["--items-json", json.dumps(items)])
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
            code2, out2, err2 = self.invoke(archive_media, ["--items-json", json.dumps(items2)])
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
                code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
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
                code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img)])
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
                archive_media, ["--kind", "dinner", "--timeout", "5", "--budget", "15", str(img), str(img)]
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img), str(img2)])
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
            code, out, err = self.invoke(archive_media, ["--kind", "dinner", str(img), str(img2)])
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
                code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img1)])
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
            code, out, err = self.invoke(archive_media, ["--kind", "dinner", str(img1)])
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img1)])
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
                code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img1)])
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img1)])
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
                code, out, _ = self.invoke(archive_media, ["--kind", "dinner", *[str(p) for p in paths]])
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
            code, out, err = self.invoke(archive_media, ["--kind", "dinner", str(img1), str(img2), str(img3)])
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
            code, out, _ = self.invoke(archive_media, ["--kind", "dinner", str(img1), str(img2)])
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
        label_bytes = b"\xff\xd8\xff\xe0" + b"real-label-image"
        label_h16 = archive_media.hashlib.sha256(label_bytes).hexdigest()[:16]
        meal_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10\x08\x02\x00\x00\x00" + b"meal-box"
        meal_h16 = archive_media.hashlib.sha256(meal_bytes).hexdigest()[:16]
        shared_bytes = b"\xff\xd8\xff\xe0" + b"shared-label-should-skip"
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

        # Cleanup removes directory cleanly and refuses unsafe paths
        clean_res = audit_foods.cleanup_temp_dir(td)
        self.assertTrue(clean_res["ok"])
        self.assertFalse(td.exists())
        with self.assertRaises(audit_foods.AuditError):
            audit_foods.cleanup_temp_dir(self.root)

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


if __name__ == "__main__":
    unittest.main()
