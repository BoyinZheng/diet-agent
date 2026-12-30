# 健身训练记录与方法 B 动态碳水加成

## 方法 B 目标口径

- **休息日基底**：$\text{BMR} \times 1.40 + 200\text{ kcal}$；蛋白 `2.2 g/kg`；脂肪取 `0.8 g/kg` 与 `基底热量 × 25% ÷ 9` 中较高值；膳食纤维固定 `25 g/天`（训练日不额外上浮）。
- **力量训练消耗**：$\text{消耗} = \text{组数} \times 12.5 \times (\text{体重}/70) \times \text{肌群系数} \times \text{强度系数}$（四舍五入至 10 kcal）。
  - 肌群系数：`legs/lower/full_body = 1.20`，`push/pull/upper = 1.00`，`arms_shoulders = 0.75`，`core = 0.70`，`other = 0.85`。
  - 强度系数：`light (RPE ≤ 6.5) = 0.85`，`moderate (RPE 7–8) = 1.00`，`hard (RPE ≥ 8.5) = 1.20`。
  - 增肌期当日合格力量训练（力量总组数 ≥ 6 或总时长 ≥ 20 分钟）统一叠加一次 `+100 kcal`，全部折算为当日碳水增量；重复或分段记录不重复叠加，删改任一条自动按当日总量重算。
- **有氧训练**：净 METs（`light=3.0 / moderate=6.0 / hard=8.5`）× 体重 × 时长(h)，不额外加合成盈余。

## `log_workout.py` 用法

- 写前先确认工作区干净并已执行 `git pull --rebase origin main`。
- 力量训练至少提供正数 `--sets` 或正数 `--duration`；有氧必须提供 `--duration`。
- 重复记录默认阻止，确为当日第二次训练时加 `--allow-duplicate`；查/删用 `--show-date` / `--delete-row N`。

```bash
python .agents/skills/diet-logger/scripts/log_workout.py --type pull --intensity light --muscles "背部/二头/肩后束" --exercises "下拉A 3x12, 下拉B 3x12, 上背 3x10, 二头弯举 3x8" --sets 18 --rpe 6.5 --note "拉类训练，程度偏弱" && python .agents/skills/diet-logger/scripts/publish.py --files data/workouts.csv --message "log(workout): pull 18 sets"
```

提交后用与主 Skill 一致的手机端紧凑表格展示本次训练消耗、动态碳水加成及更新后的今日进度（含热量、蛋白、脂肪、碳水、膳食纤维与肌酸）。
