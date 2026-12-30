---
name: diet-logger
description: 三级权威查表、拍照拆解中餐、自动记录饮食/训练与肌酸、按方法B动态计算训练日与休息日碳水目标、识别康乐达体脂秤截图批量入库及基于体重/体脂趋势的增肌饮食指导。当用户发来餐食照片、营养成分表照片、康乐达截图、报餐文字、健身训练记录、补剂打卡、修正记录或要求饮食复盘时使用。
---

# Diet Logger 饮食记录与增肌指导 Skill

## 适用场景

- 用户发来**餐食照片**或**文字描述**（例如“午饭吃这个，米饭吃了一半”）
- 用户发来**营养成分表 / 配料表照片**（如蛋白粉、零食、饮料、便利店便当）
- 用户发来**康乐达日记体重/体脂截图**（单次称重图或历史记录列表图）
- 用户发来**健身训练记录**（动作、组数、强度）触发方法 B 动态碳水加成
- 用户报备**蛋白粉、肌酸**等补剂
- 用户事后**修正某顿记录**（如“刚才那顿米饭只吃了一半”）
- 用户要求**今日汇总**或**周度趋势复盘与热量目标调整**

---

## Git 同步与推送规范（所有工作流通用；后台食物双审定时任务除外）

1. **流程开始前同步**：每轮工作流开始查表、读写或复盘前（工作区干净时），先运行 `git pull --rebase origin main`，确保当前工作区同步到远端最新 `main`（避免旧云端会话或本地副本基于过期数据读写；已有未提交改动时不要中途重复 rebase）。
2. **精准暂存并推送**：写入完成后先运行 `git status --short` 确认无图片或隐私文件，再仅暂存本次变更的具体文件（如 `git add -- data/meals/2026-12.csv`，禁止整目录 `git add data/`、`config/`），提交并执行 `git push origin main`。
3. **推送冲突处理**：若 `git push` 因远端已有新提交被拒，先运行 `git pull --rebase origin main` 再重推；若 CSV 出现冲突，必须合并保留双方有效记录，严禁直接覆盖丢行。
4. **后台双审豁免**：`audit_foods.py` 后台定时双审任务全程只读拉取远端固定 SHA 快照，严禁自动 `git pull / commit / push`，仅在用户明确确认后才通过 `audit_foods.py apply` 落库推送。

---

## 原图归档规范（Google Drive 私有存档，非阻塞）

1. **执行时机与降级原则**：在完成入账脚本与 `git push` **之后**再执行归档（若仅为补发原图且无 CSV 变更，无需重复记账或空提交，可直接调用归档脚本）；若环境未启用 Google Drive 插件（`gdrive`）、拿不到原图本地路径、目录未通过私有性校验、部分/全部上传失败或超时（`status="unknown"`），**绝不阻塞或回滚记账**，也禁止盲目重试上传，仅在回复末尾简注状态提醒即可（禁止截图重建冒充原图）。
2. **目录、命名与隐私边界**：统一由 `archive_media.py` 在系统临时目录中转并上传至已验证私有的 `DietAgent/YYYY-MM/YYYY-MM-DD_HHMM_<kind>_<hash16><ext>`：
   - `<kind>` 取值：`breakfast` / `lunch` / `dinner` / `snack` / `label` / `body`。
   - 脚本**仅按文件头魔数**识别真实图片扩展名与 MIME（不信任 `.png` 等上传占位后缀，无法识别即失败），在写入前校验目标根目录与月份目录为本人独占、未共享且不在回收站，并通过 `gdrive readonly ls` 完整列举当月目录按 SHA-256 前 16 位去重（兼容旧 8 位归档名）；创建目录后会复查同名目录防分裂（若检测到多个同名目录则安全中止）。
   - 严禁对目录/文件开启任何分享权限，严禁把 Drive 链接或文件/目录 ID 写入公开 CSV/JSON，严禁在 Git 仓库内落盘图片临时文件。
   - **显式传递北京时间**：调用时尽量显式传 `--date` 与 `--time`（原餐时间或截图接收时间，防止跨午夜错归次日/次月）；补发餐食原图沿用原餐北京时间；删除餐食记录默认保留 Drive 原图；跨日康乐达截图按接收当日北京时间归档。
3. **调用方式**：
   ```bash
   # 单图或同类别多图（默认单次超时 10s、整批预算 15s）
   python .agents/skills/diet-logger/scripts/archive_media.py \
     --kind lunch --date 2026-12-30 --time 12:15 \
     /home/antigravity/upload/<uuid>/image.png

   # 同条消息混发多类图片（如餐食照 + 营养成分表）
   python .agents/skills/diet-logger/scripts/archive_media.py --items-json '[
     {"path":"/home/antigravity/upload/<id1>/image.png","kind":"lunch","date":"2026-12-30","time":"12:15"},
     {"path":"/home/antigravity/upload/<id2>/image.png","kind":"label","date":"2026-12-30","time":"12:15"}
   ]'
   ```

---

## 工作流 1：收到营养成分表 / 配料表照片

1. 从照片读取每份或每 100g（/100ml）的能量、蛋白质、脂肪、碳水化合物、膳食纤维（若有）以及每勺/每份克重。
   - **能量单位注意**：中国包装常标 `kJ`（千焦），务必换算为千卡：`kcal = kJ / 4.184`（保留 1 位小数）。
2. 调用查表脚本写入一级个人库（固体食物按每 100g；液体按包装原单位记录并在 notes 注明）：
   ```bash
   python .agents/skills/diet-logger/scripts/lookup.py --add-personal \
     --name "蛋白粉品牌名" \
     --aliases "蛋白粉|乳清蛋白" \
     --default-serving 30 \
     --kcal 380 --protein 76 --fat 5 --carbs 8 --fiber 0 \
     --source "label_photo" \
     --notes "每勺30g"
   ```
3. 如果用户同时说明“刚喝了一勺/刚吃了”，立刻按工作流 2 入账（混发餐食照与配料表照时一起归档）；否则检查 `git status --short`，确认没有图片后仅暂存 `data/my_foods.csv`，提交推送后按顶部「原图归档规范」调用 `archive_media.py --kind label` 归档配料表原图（失败不阻塞）。
4. **审核标记自动失效与补图重审**：使用 `lookup.py --add-personal` 更新食物时，脚本会自动剥离手写审核后缀；凡修改营养数值、默认份量、来源或业务备注，旧的 `[AGY已核 ... | Codex已核 ...]` 标记会自动清除以触发重审（仅增删别名或完全一致复写时自动保留）。若用户事后补发了已有食物的营养成分表原图、新版包装照或实物修正证据，即使暂未改动数值，也应提醒核查是否需要清除旧审核标记并重新审核（经用户确认后再变更标记）。

---

## 工作流 2：收到餐食照片或文字报餐（核心流程）

### 第 1 步：直接视觉拆解（禁止反问重拍，不标不确定项）

- 直接按画面给出你的**最佳分量估计（克）**，不要列出“不确定项”，不要让用户重拍。
- **成品中餐拆解规则**：将一盘中餐炒菜/外卖/食堂菜拆成**「主料 + 配料 + 烹调用油/酱汁」**三部分分别估重。
  - 参考基准：清炒/白灼菜估油 `5–8g`；普通家常/食堂炒菜估油 `12–18g`；重油外卖/干锅/红烧/麻辣烫红油估油 `20–30g`；浓糖醋/红烧勾芡额外估白糖/淀粉 `8–15g`。
  - **生重 vs 熟重铁律**：照片里看到的米饭、面条、煮/炒肉都是**熟重**！查表时务必匹配熟食条目（例如熟米饭约 `118 kcal/100g`，绝不能拿生大米 `345 kcal/100g` 乘以熟饭克重；若数据库只有生肉条目，可用 **生重约等于熟重 × 1.3** 粗估瘦肉；肥肉、析油肉按实物单独估算，并在备注说明）。
- **肌酸识别**：如果用户提到“喝了肌酸 / 吃了 5g 肌酸”，顺手调用 `log_meal.py --creatine 5` 打卡。

### 第 2 步：严格执行三级权威查表（禁止凭记忆编造每 100g 数值）

对拆解出的每一项食物，按以下顺序查表：

1. **一级（个人常用库）→ 二级（《中国食物成分表 第 6 版》）**：
   ```bash
   python .agents/skills/diet-logger/scripts/lookup.py "熟米饭" "鸡胸肉" "鸡蛋" "植物油"
   ```
   - 优先采用 `tier=1 (personal)` 命中结果；其次采用 `tier=2 (cfcd_6th)` 官方表结果。
2. **三级（联网查连锁品牌并自动缓存）**：
   - 若为国内连锁餐饮/茶饮/便利店单品（如麦当劳、瑞幸、霸王茶姬、赛百味、罗森/全家饭团）且 1、2 级均未命中，联网检索官方公开营养成分表。
   - 查到后**立刻用 `lookup.py --add-personal` 缓存进 `data/my_foods.csv`**（标注 `source="web_official"`），下次自动升级为一级命中。

### 第 3 步：脚本精确入账与当日汇总

整理好本餐 JSON 列表后，调用 `log_meal.py` 一次性原子入账（支持同时打卡肌酸）：

```bash
python .agents/skills/diet-logger/scripts/log_meal.py --meal-type lunch --items-json '[
  {"food_name":"熟米饭","grams":200,"kcal_100g":118,"protein_100g":2.6,"fat_100g":0.3,"carbs_100g":26.2,"fiber_100g":0.2,"source_tier":"tier2_cfcd","note":"一中碗"},
  {"food_name":"去皮鸡胸肉(熟折算)","grams":150,"kcal_100g":153,"protein_100g":32,"fat_100g":2.5,"carbs_100g":0.8,"fiber_100g":0,"source_tier":"tier2_cfcd","note":"按生重195g折算"},
  {"food_name":"烹调用植物油","grams":15,"kcal_100g":899,"protein_100g":0,"fat_100g":99.9,"carbs_100g":0,"fiber_100g":0,"source_tier":"tier2_cfcd","note":"外卖炒菜估油"}
]'
```

- 仅打卡肌酸时：
  ```bash
  python .agents/skills/diet-logger/scripts/log_meal.py --date 2026-12-28 --creatine 5 --note "练后"
  python .agents/skills/diet-logger/scripts/log_meal.py --date 2026-12-28 --set-creatine 5 --note "修正当日总量"
  ```
- 事后修正记录时（先用 `--show-date` 查看行号，再用 `--update-row` 或 `--delete-row`）：
  ```bash
  python .agents/skills/diet-logger/scripts/log_meal.py --show-date 2026-12-27
  python .agents/skills/diet-logger/scripts/log_meal.py --date 2026-12-27 --update-row 1 --grams 100 --note "米饭吃了一半"
  ```

### 第 4 步：立即提交并推送 GitHub，再顺手归档原图

按顶部「Git 同步与推送规范」执行：先运行 `git status --short` 检查改动并确认没有图片，再按实际变更精确暂存（例如 `git add -- data/meals/2026-12.csv`），提交并推送到远端 `main`（若推送被拒则先 `git pull --rebase origin main` 再推）。禁止整目录 `git add data/ config/`。推送完成后，若本轮包含餐食/配料表原图且环境有本地图片路径，按顶部「原图归档规范」调用 `archive_media.py` 归档到私人 Google Drive（失败不阻塞记账）。

### 第 5 步：按手机端友好结构输出回复

直接引用 `log_meal.py` 输出的精确数值（禁止自行心算），**严禁遗漏膳食纤维**，并严格遵守窄屏不折行排版（不要用单行长 `|` 串起食物名和所有营养素）：

1. **本餐总览（餐次）**（标题保留餐次，如 `### 🍱 本餐总览（午餐）`，整顿饭的信息收拢在这一块）：
   - 先用两行引用块高亮本餐小计：首行总热量，次行 `蛋 · 脂 · 碳 · 纤`。
   - **不另起“本餐评价”标题**，紧接在营养小计下方用 2 条简明要点点评本餐：**✅ 可取**（如低脂高蛋白、控油清淡、碳水足量）与 **⚠️ 可优化**（如高脂吸油配菜、隐形油脂偏高、蔬菜纤维偏少）。
   - **紧接在 `⚠️ 可优化` 下方**用 `<details><summary>🥢 查看本餐拆解（N 项）</summary>` 折叠本餐逐项明细（`</summary>` 后与 `</details>` 前各空一行，确保 Markdown 正常渲染）。内部按热量从高到低（或主菜 → 配菜 → 油酱）排列，采用**两行嵌套列表**：首行加粗 `食物名 克重 · 热量`，次行子项 `蛋 · 脂 · 碳 · 纤`（每项必须含纤维）；显示食物名时省略 `(熟重)`、`(熟可食部)`、`(熟重折算)` 等冗余库标签，仅保留必要短备注（如 `仅1小块`）。
2. **今日进度**（倒数第二）：紧凑 3 列表格（`指标 | 今日累计 | 缺口`），固定展示 **热量、蛋白、脂肪、碳水、纤维、肌酸** 6 行，标题括号注明`休息日基底`或`训练日 +XXX kcal`。超额时缺口列写 `超 X.X`，达标时写 `已达标`。
3. **下顿建议**（最后）：2–3 条短句，紧扣今日进度剩余缺口，兼顾蛋白/碳水/脂肪与**膳食纤维**给出具体可落地吃法；若当前为北京时间 18:00 以后且 `creatine_done` 为 `false`，顺嘴提醒补吃今日肌酸。

标准手机端输出模板：

```markdown
### 🍱 本餐总览（午餐）
> **797.5 kcal**
>
> 蛋 41.6g · 脂 25.0g · 碳 104.6g · 纤 2.6g

- **✅ 可取**：蒸滑牛肉片低脂高蛋白、清蒸做法整体控油不错，碳水也给足了增肌基数。
- **⚠️ 可优化**：油豆腐吸油后脂肪偏高不太建议吃（避开很明智）；配菜偏少，膳食纤维仅 2.6g。

<details>
<summary>🥢 查看本餐拆解（8 项）</summary>

- **籼米饭** 350g · **409.5 kcal**
  - 蛋 10.5g · 脂 1.3g · 碳 92.3g · 纤 1.1g
- **豉汁蒸排骨** 75g · **165.0 kcal**
  - 蛋 10.5g · 脂 11.2g · 碳 4.7g · 纤 0.2g

</details>

### 📊 今日进度（休息日基底）
| 指标 | 今日累计 | 缺口 |
| :--- | ---: | ---: |
| 热量 kcal | 1326.5 / 2470 | 1143.5 |
| 蛋白 g | 75.0 / 154 | 79.0 |
| 脂肪 g | 48.1 / 69 | 20.9 |
| 碳水 g | 144.8 / 308 | 163.2 |
| 纤维 g | 4.2 / 25 | 20.8 |
| 肌酸 g | 0.0 / 5.0 | 未打卡 |

### 💡 下顿建议
- **宏量**：...
- **纤维**：...
```

> **膳食纤维入账提醒**：若《中国食物成分表》中某蔬果、谷物或豆制品条目未测纤维或仅列不可溶纤维，入账时结合权威总膳食纤维参考值（如 USDA）补齐 `fiber_100g` 并在 `note` 简注。

---

## 工作流 3：收到康乐达日记体重/体脂/肌肉量截图（单条或批量入库）

1. 从截图中识别出全部有效记录的**日期（`YYYY-MM-DD`）、体重（`weight_kg`）、体脂率（`body_fat_pct`，无则留空）、肌肉量（`muscle_mass_kg`，详细报告图必提，无则留空）**。
   - 若同一天有多条称重，优先取**早晨空腹**那一条（或按时间最新的一条）。
   - 仅提取体重、体脂率与肌肉量，不记录体水分率、内脏脂肪等级、秤测基础代谢、BMI 或综合评分等额外项。
2. 调用批量入库脚本（按日期自动去重并排序，同日重复录入若未提供体脂率或肌肉量会自动保留已有值；若 `config/profile.json` 尚未初始化基线，会自动用最新体重/体脂率算好 Katch-McArdle 增肌目标）：
   ```bash
   python .agents/skills/diet-logger/scripts/sync_body_metrics.py --records-json '[
     {"date":"2026-12-21","weight_kg":72.4,"body_fat_pct":16.5,"muscle_mass_kg":57.2},
     {"date":"2026-12-27","weight_kg":72.6,"body_fat_pct":16.4,"muscle_mass_kg":57.5}
   ]'
   ```
3. 顺手运行一次 `weekly_review.py` 查看趋势状态（不自动改已有目标），然后提交推送，并在推送后按顶部「原图归档规范」调用 `archive_media.py --kind body` 归档体脂截图（失败不阻塞）：
   ```bash
   git status --short
   git add -- data/body_metrics.csv config/profile.json
   git commit -m "log(body): batch import tanita weigh-ins"
   git push
   ```
4. 回复用户：已录入哪几天、最新体重/体脂/肌肉量与 7 日均重；若首次初始化了基线则展示新的每日目标（含热量、蛋白、脂肪、碳水与膳食纤维参考目标）；若满 14 天且有调整建议则请用户确认是否应用。

---

## 工作流 4：收到健身训练记录（方法 B 动态碳水加成）

当前项目采用**方法 B（底层休息日基底 + 单次训练动态加碳水）**：
- **休息日基底**：$\text{BMR} \times 1.40 + 200\text{ kcal}$（蛋白 `2.2 g/kg`；脂肪取 `0.8 g/kg` 与 `目标热量 × 25% ÷ 9` 中较高值；纤维固定 `25 g/天`，训练日不额外上浮）。
- **力量训练消耗公式**：$\text{消耗} = \text{组数} \times 12.5 \times (\text{体重}/70) \times \text{肌群系数} \times \text{强度系数}$（四舍五入到 10 kcal）。
  - 肌群系数：`legs/lower/full_body = 1.20`，`push/pull/upper = 1.00`，`arms_shoulders = 0.75`，`core = 0.70`。
  - 强度系数：`light (RPE ≤ 6.5) = 0.85`，`moderate (RPE 7–8) = 1.00`，`hard (RPE ≥ 8.5) = 1.20`。
  - 增肌期当日合格力量训练（力量总组数 ≥ 6 或总时长 ≥ 20 分钟）统一叠加一次 `+100 kcal`，全部转为当日碳水增量；重复或分段记录不会多加，撤销任一条后重新按当日总量计算。
- **有氧训练**：按净 METs（`light=3.0 / moderate=6.0 / hard=8.5`）× 体重 × 时长(h) 补齐消耗（不额外加合成盈余）。
- 训练日尽早报备训练类型、组数和强度，便于按当日目标安排训练前后的碳水摄入。

力量训练至少提供正数组数或正时长；有氧必须提供正时长。训练总组数/时长组合明显异常时核对提醒会显示。重复提交会被阻止，确认确实是第二次训练时可使用 `--allow-duplicate`。

记录训练并获取更新后的当日动态目标与缺口：

```bash
python .agents/skills/diet-logger/scripts/log_workout.py \
  --type pull \
  --intensity light \
  --muscles "背部/二头/肩后束" \
  --exercises "下拉A 3x12, 下拉B 3x12, 上背 3x10, 下背 3x10, 二头弯举 3x8, 面拉 3x12" \
  --sets 18 --rpe 6.5 \
  --note "拉类训练，程度偏弱"
```

随后检查 git status --short，确认没有图片，再精准暂存 git add -- data/workouts.csv，然后提交并推送，并用与工作流 2 一致的手机端紧凑表格展示本次训练消耗、动态碳水加成及更新后的今日进度（含热量、蛋白、脂肪、碳水、膳食纤维与肌酸）。

---

## 工作流 5：周复盘与目标校准（仅在用户确认后才改目标）

运行趋势诊断脚本（默认**只读不修改** `config/profile.json`）：

```bash
python .agents/skills/diet-logger/scripts/weekly_review.py
```

周复盘汇报（含每周一定时周报）务必围绕以下两点清晰回答：
1. **过去一周肌肉量变化**：直接引用 `weekly_review.py` 输出的最新肌肉量、本周（近 7 天）vs 上周均值变化（或较前一次有效肌肉量变化）以及 28 天稳健趋势状态（样本未满时如实说明“仍在积累基线”），并结合同期体重与体脂率简评，不把单周 BIA 水分波动误判为纯肌增减。
2. **是否有必要修正健身饮食计划**：结合 21 天体重趋势、完整饮食执行度、训练日/休息日宏量结构（如蛋白是否达标、高脂是否挤占训练日碳水、膳食纤维缺口）以及肌肉量长期方向，给出明确的「维持现状 / 建议微调」结论；**严禁自动修改目标**！只有当用户明确回复同意调整后，才执行：
  ```bash
  python .agents/skills/diet-logger/scripts/weekly_review.py --apply-suggested
  ```
  或当用户明确要求按最新单次体态重算方法 B 基底时执行：
  ```bash
  python .agents/skills/diet-logger/scripts/sync_body_metrics.py --recalc-baseline
  ```
  随后 `git add -- config/profile.json && git commit && git push`。
