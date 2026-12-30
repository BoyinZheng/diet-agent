# 康乐达体脂截图录入与周度趋势复盘

## 1. 康乐达日记截图批量入库

- 写前先确认工作区干净并已执行 `git pull --rebase origin main`。
- 仅提取日期（`YYYY-MM-DD`）、体重（`weight_kg`）、体脂率（`body_fat_pct`，无则留空）与肌肉量（`muscle_mass_kg`，详细报告图必提，无则留空）；忽略水分率、内脏脂肪、BMI、秤测 BMR 等字段。
- 同日多条称重优先取**早晨空腹**一条（或最新一条）；同日重复录入未提供体脂/肌肉量时脚本会自动保留已有值。
- `config/profile.json` 尚未初始化基线时，`sync_body_metrics.py` 会自动按最新记录初始化 Katch-McArdle 基底；已初始化后绝不擅自改动目标。

```bash
python .agents/skills/diet-logger/scripts/sync_body_metrics.py --records-json '[{"date":"2026-12-21","weight_kg":72.4,"body_fat_pct":16.5,"muscle_mass_kg":57.2},{"date":"2026-12-27","weight_kg":72.6,"body_fat_pct":16.4,"muscle_mass_kg":57.5}]' && python .agents/skills/diet-logger/scripts/weekly_review.py && python .agents/skills/diet-logger/scripts/publish.py --files data/body_metrics.csv config/profile.json --message "log(body): import tanita weigh-ins" --archive-kind body --archive-date 2026-12-27 --archive-paths "/path/to/tanita.jpg"
```

回复要点：已录入日期、最新体重/体脂/肌肉量与 7 日均重；首次初始化时展示新每日目标；满 14 天且有调整建议时请用户确认后再应用。

## 2. 周度趋势复盘（审批制，默认只读）

运行只读分析：
```bash
python .agents/skills/diet-logger/scripts/weekly_review.py
```

汇报务必围绕两点回答：
1. **过去一周肌肉量变化**：直接引用脚本输出的最新肌肉量、近 7 天 vs 上周均值变化（或较前次变化）及 28 天稳健趋势状态（样本不足如实说明仍在积累基线），结合体重与体脂率简评，不把单周 BIA 水分波动误判为纯肌增减。
2. **是否有必要修正健身饮食计划**：结合 21 天体重趋势、完整饮食执行度、训练日/休息日宏量结构（蛋白、高脂挤占碳水、纤维缺口）与肌肉量方向，给出明确的「维持现状 / 建议微调」结论。

**仅在用户明确回复同意后**才应用目标更新并推送：
```bash
# 应用周复盘建议
python .agents/skills/diet-logger/scripts/weekly_review.py --apply-suggested && python .agents/skills/diet-logger/scripts/publish.py --files config/profile.json --message "chore(profile): apply weekly review targets"

# 或用户明确要求按最新单次体态重算方法 B 基底
python .agents/skills/diet-logger/scripts/sync_body_metrics.py --recalc-baseline && python .agents/skills/diet-logger/scripts/publish.py --files config/profile.json --message "chore(profile): recalc method B baseline"
```
