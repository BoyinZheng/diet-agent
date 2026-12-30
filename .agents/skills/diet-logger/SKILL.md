---
name: diet-logger
description: 三级权威查表、拍照拆解中餐、自动记录饮食/训练与肌酸、按方法B动态计算训练日与休息日碳水目标、识别康乐达体脂秤截图批量入库及基于体重/体脂趋势的增肌饮食指导。当用户发来餐食照片、营养成分表照片、康乐达截图、报餐文字、健身训练记录、补剂打卡、修正记录或要求饮食复盘时使用。
---

# Diet Logger 饮食与增肌记录 Skill

- **通用写前同步**：任何读写或复盘工作流开始前（工作区干净时），先执行 `git pull --rebase origin main`（首轮可与读本 Skill 并行；日常报餐可把 `git pull --rebase origin main && python .agents/skills/diet-logger/scripts/lookup.py ...` 串在首轮同一条命令里确保先拉取再查表，严禁并发跑 `pull` 与 `lookup`；已有未提交改动时不要重复 rebase）。
- **日常记餐精简闭环**：直接按下方脚本参数执行，**无需预先调用 `list_plugin_accounts`，无需另写 Python 查时间（`lookup.py` 已带 `today` 北京时间与当日肌酸状态），无需翻读脚本源码**。低频场景按需读取 `references/` 子文档。

---

## 核心流程：餐食照片 / 文字报餐

### 1. 直接估重（不反问、不标不确定项）
- 直接给出最佳**熟重（克）**估计。中餐炒菜/外卖拆为「主料 + 配料 + 烹调用油/酱汁」：
  - 估油参考：清炒/白灼 `5–8g`；家常/食堂炒菜 `12–18g`；重油外卖/干锅/红烧 `20–30g`；浓糖醋/勾芡另估糖/淀粉 `8–15g`。
  - 生熟折算：数据库若只有生肉条目，瘦肉直接按**生重（熟重 × 1.3）**配生肉每 100g 数值入账并在 `note` 写“熟约 Xg 折生重”，**无需手工反算熟肉每 100g 数值**；肥肉按实物单独估。

### 2. 三级权威查表（一次批量查完）
```bash
python .agents/skills/diet-logger/scripts/lookup.py "熟米饭" "猪瘦肉" "青椒" "油麦菜" "植物油"
```
- 返回中已附带 `today`（北京时间 `date`/`time`、`meal_file`、今日已打卡 `creatine_g`）。
- 优先采用 `tier1_personal`，次选 `tier2_cfcd`（核对 `state_hint` 生/熟状态）。
- 若蔬果/谷物/豆制品在 CFCD 中纤维为 `0`，按 USDA 总膳食纤维补齐 `fiber_100g` 并在 `note` 简注。
- 仅国内连锁品牌/包装品一二级未命中时联网查官方表，并用 `lookup.py --add-personal` 缓存（`source="web_official"`）。

### 3. 一条命令入账 + 精准提交推送 + 并发归档
把 `log_meal.py` 与 `publish.py` 串在同一条命令里执行（单行写法同时兼容 Linux Bash 与 Windows PowerShell 7；若在旧版 PowerShell 5.1 请改用 `; if ($LASTEXITCODE -eq 0) { ... }`，不要用反斜杠 `\` 续行）。`publish.py` 会自动检查无图片/敏感文件、精准 `git commit --only`，并**并发**执行 `git push` 与原图归档（归档失败不阻塞记账）：

```bash
python .agents/skills/diet-logger/scripts/log_meal.py --meal-type lunch --items-json '[{"food_name":"白米饭","grams":200,"kcal_100g":118,"protein_100g":2.6,"fat_100g":0.3,"carbs_100g":26.2,"fiber_100g":0.2,"source_tier":"tier2_cfcd","note":"一中碗"},{"food_name":"烹调用植物油","grams":15,"kcal_100g":899,"protein_100g":0,"fat_100g":99.9,"carbs_100g":0,"fiber_100g":0,"source_tier":"tier2_cfcd","note":"食堂炒菜估油"}]' && python .agents/skills/diet-logger/scripts/publish.py --files data/meals/2026-12.csv --message "log(meal): lunch 2026-12-30" --archive-kind lunch --archive-date 2026-12-30 --archive-time 12:15 --archive-paths "/path/to/meal.jpg"
```

- **同时打卡肌酸**：先看 `lookup.py` 返回的 `today.creatine_g`：
  - 若用户未报告新喝肌酸，不传 `--creatine`；
  - 若用户报告刚喝 5g 且今日尚未达标（`creatine_g < creatine_target_g`），追加 `--creatine 5`（此时 `publish.py --files` 传 `data/meals/YYYY-MM.csv data/supplements.csv`）；
  - 若今日已达标（如已有 5.0g）且用户**明确说明是今天第二次/追加服用**（如“今天第二次喝/又补了一勺”），传 `--creatine 5 --allow-duplicate` 如实入账；若未说明二次服用（可能只是重复报备同一剂），先不传 `--creatine` 写入餐食，并在回复中提醒今日已记录 5g、请确认是否需追加。
- **失败重试原则**：若 `log_meal.py` 已成功写入但 `publish.py` 失败，**只重跑 `publish.py`**，切勿重复执行 `log_meal.py` 造成重复行。
- **无原图本地路径时**：省略 `--archive-*` 参数即可。
- **混发多类原图**（如餐食照 + 营养成分表）：改用 `--archive-items-json '[{"path":"...","kind":"lunch","date":"...","time":"..."},{"path":"...","kind":"label","date":"...","time":"..."}]'`。
- **推送冲突**：`publish.py` 遇到远端领先会自动 `git pull --rebase` 并重推一次；若 CSV 冲突会保留冲突现场并报错，须人工合并保留双方有效行后再推。

### 4. 手机窄屏回复模板（直接复用 `markdown_blocks`）
`log_meal.py` 写入成功后会直接返回精确排版的 `markdown_blocks`（`meal_header`、按热量降序的 `breakdown_details`、6 行 `progress_table`）。**直接原样复用这三块**，只需在 `meal_header` 与 `breakdown_details` 之间补写 2 条简评（`✅ 可取` / `⚠️ 可优化`），并在 `progress_table` 后补写 `### 💡 下顿建议`（2–3 条短句，兼顾宏量与纤维；18:00 后若 `creatine_done=false` 顺嘴提醒补肌酸；若 `publish.py` 返回 `archive.ok=false` 在末尾附一句简短提醒）。

---

## 高频脚本参数速查

| 脚本 | 常用参数与说明 |
| :--- | :--- |
| `lookup.py` | `食物1 食物2 ... [--limit 2]` 查表；`--add-personal --name ... [--aliases "a\|b"] [--default-serving 30] --kcal ... --protein ... --fat ... --carbs ... --fiber ... --source label_photo --notes ...` 写入/更新一级库 |
| `log_meal.py` | `--date`（默认今天，支持 `today`/`yesterday`/`YYYY-MM-DD`）、`--time HH:MM`、`--meal-type breakfast\|lunch\|dinner\|snack`、`--items-json '[...]'`、`--creatine 5`、`--set-creatine 5`、`--allow-duplicate`；查/改/删：`--show-date today`（返回行号明细）、`--update-row N --grams G [--note ...]`、`--delete-row N`。写操作默认不返回历史 `entries`（需要时加 `--include-entries`） |
| `publish.py` | `--files <白名单路径...>` `--message "..."`；可选 `--archive-kind breakfast\|lunch\|dinner\|snack\|label\|body --archive-date --archive-time --archive-paths <图...>` 或 `--archive-items-json '[...]'`；仅补发原图无 CSV 变更时不传 `--files` 并加 `--dedupe` |
| `archive_media.py` | 独立归档时使用；支持 `--dry-run`、`--dedupe`（远端全月去重，补发时用）、`--strict-privacy`、`--no-cache`、`--root-id`（默认读 `DIET_DRIVE_ROOT_ID`） |

---

## 其他场景路由

- **收到营养成分表 / 配料表照片**：提取每 100g（/100mL）数值，注意 `kcal = kJ / 4.184`（保留 1 位小数），运行 `lookup.py --add-personal ...` 写入 `data/my_foods.csv`；若同时说明刚吃/刚喝，顺手记入当日流水；最后用 `publish.py` 提交 `data/my_foods.csv`（及当日月表）并归档 `--archive-kind label`。
- **健身训练记录（方法 B 动态碳水）**：先读取 `.agents/skills/diet-logger/references/workouts_method_b.md`。
- **康乐达体重/体脂/肌肉量截图 & 周度趋势复盘**：先读取 `.agents/skills/diet-logger/references/body_and_review.md`。
- **原图归档边界、双审标记失效与后台 `audit_foods.py`**：先读取 `.agents/skills/diet-logger/references/archive_and_audit.md`。
