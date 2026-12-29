const assert = require("node:assert/strict");
const fs = require("node:fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const inlineStart = html.indexOf("<script>", html.indexOf("<script src=")) + "<script>".length;
const inlineEnd = html.indexOf("</script>", inlineStart);
const source = html.slice(inlineStart, inlineEnd);
function extract(start, end) {
  const a = source.indexOf(start);
  const b = source.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, "Missing function " + start);
  return source.slice(a, b);
}
new Function(source);
const now = extract("function getBeijingToday()", "function parseCSV(");
const csv = extract("function parseCSV(", "async function fetchOptional(");
const targets = extract("function getEffectiveTargetsForDay(", "function render(");
const fetchers = extract("async function fetchOptional(", "function getRecentMonths(");
const loader = extract("function getRecentMonths(", "function getEffectiveTargetsForDay(");
class FixedDate extends Date {
  static now() { return this.instant; }
}
FixedDate.instant = Date.parse("2026-12-27T16:13:00Z");
let state = { workouts: [], errors: new Set() };
const elements = { "load-warning": { hidden: true, textContent: "" } };
let activeFetch = async () => { throw new Error("offline"); };
let api = new Function("state", "fetch", "Date", "document", now + "\n" + csv + "\n" + targets + "\n" + fetchers + "\n" + loader + "\nreturn {getBeijingToday,parseCSV,getBodyMetricsThroughDay,getEffectiveTargetsForDay,fetchTextOptional,loadAllData};")(
  state, (...args) => activeFetch(...args), FixedDate, { getElementById: id => elements[id] || { hidden: true, textContent: "" } });
assert.equal(api.getBeijingToday(), "2026-12-28", "Beijing midnight is independent of local timezone");
FixedDate.instant = Date.parse("2026-12-28T02:30:00Z");
assert.equal(api.getBeijingToday(), "2026-12-28", "New York evening maps to Beijing date");
assert.deepEqual(api.getBodyMetricsThroughDay("2026-12-28", [
  { date: "2026-12-20", weight_kg: "69" }, { date: "2026-12-22", weight_kg: "70" },
  { date: "2026-12-29", weight_kg: "71" }
]).map(row => row.date), ["2026-12-22"], "body metrics use the selected calendar week and exclude future rows");
const parsed = api.parseCSV('date,exercises,note\r\n2026-12-28,"row one, with comma\nrow ""two""",ok\r\n');
assert.equal(parsed.length, 1);
assert.equal(parsed[0].exercises, 'row one, with comma\nrow "two"');
assert.equal(parsed[0].note, "ok");
const profile = { goal: { target_mode: "method_b_dynamic", phase: "bulk", training_extra_surplus_kcal: 100, fiber_daily_target_g: 25 },
  targets: { initialized: true, mode: "method_b_dynamic", baseline_date: "2026-12-28", calories_kcal: 2470,
    protein_g: 154, fat_g: 69, carbs_g: 308 } };
state.workouts = [{ date: "2026-12-28", workout_type: "pull", total_sets: "18", duration_min: "50", estimated_burn_kcal: "190" }];
let eff = api.getEffectiveTargetsForDay("2026-12-28", profile);
assert.equal(eff.calories_kcal, 2760);
assert.equal(eff.carbs_g, 381);
assert.equal(eff.fiber_g, 25);
assert.equal(eff.extra, 100);
const legacyFiberProfile = { ...profile, goal: { target_mode: "method_b_dynamic", phase: "bulk", training_extra_surplus_kcal: 100, fiber_g_per_1000kcal: 10 } };
assert.equal(api.getEffectiveTargetsForDay("2026-12-28", legacyFiberProfile).fiber_g, 28);
assert.equal(api.getEffectiveTargetsForDay("2026-12-27", profile).is_before_target_effective_date, true);
const half = { goal: profile.goal, targets: { initialized: true, mode: "method_b_dynamic", baseline_date: "2026-12-01",
  calories_kcal: 1000, protein_g: 100, fat_g: 50, carbs_g: 38 } };
state.workouts = [];
assert.equal(api.getEffectiveTargetsForDay("2026-12-28", half).carbs_g, 38, "positive .5 uses Python-compatible half-up rounding");
state.errors.add("训练");
eff = api.getEffectiveTargetsForDay("2026-12-28", profile);
assert.equal(eff.unavailable, true);
assert.equal(eff.isTraining, null, "a network error cannot silently become a rest day");
(async () => {
  const failure = await api.fetchTextOptional("./data/workouts.csv");
  assert.equal(failure.ok, false);
  assert.equal(failure.missing, false);
  assert.match(failure.error, /offline/);
  const missing = await new Function("fetch", "Date", fetchers + "\nreturn fetchTextOptional;")(
    async () => ({ status: 404, ok: false }), FixedDate)("./missing.csv");
assert.equal(missing.missing, true);
const fetchWithWorkoutFailure = async url => {
  if (url.startsWith("./config/profile.json")) return { ok: true, status: 200, json: async () => profile };
  if (url.startsWith("./data/workouts.csv")) throw new Error("network failure");
  return { ok: true, status: 200, text: async () => "date\n" };
};
activeFetch = fetchWithWorkoutFailure;
await api.loadAllData("2026-12-28");
assert.equal(elements["load-warning"].hidden, false, "loadAllData surfaces workout fetch failures");
assert.equal(api.getEffectiveTargetsForDay("2026-12-28", profile).isTraining, null,
  "failed workout load cannot silently render a rest day");
console.log("Dashboard Node.js checks passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
