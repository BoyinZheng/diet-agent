# Diet Agent · 个人云端饮食与增肌追踪仓库

基于 **Google Antigravity (Remote Agents) + GitHub 公开仓库 + GitHub Pages** 搭建的零订阅、零服务器、可编程饮食追踪系统。

- **云端仓库**：https://github.com/BoyinZheng/diet-agent
- **在线看板**：https://boyinzheng.github.io/diet-agent/
- **手机端上手指南**：见 [SETUP.md](./SETUP.md)

## 核心工作流

1. **云端拍照记餐与配料表建库（不依赖电脑开机）**：在 iPhone 上用 Google Antigravity（选 `Remote` 绑定本仓库），发餐食照自动写入 `data/meals/YYYY-MM.csv`，单发营养成分表/配料表自动写入一级个人库 `data/my_foods.csv` 并 `git push`（若启用了 Google Drive 插件且目录校验为私有，原图会顺手归档至个人私有 Drive，公开仓库保持零原图），返回本餐拆解、今日缺口与下顿增肌建议。
2. **体脂秤每周 1 张截图批量录入**：每周复盘时截 1 张「康乐达日记」历史记录图发给云端 Agent → 自动批量去重写入 `data/body_metrics.csv`。
3. **方法 B 训练日/休息日动态目标（蛋白 2.2 g/kg、脂肪按至少 0.8 g/kg 与基底热量 25% 计算，纤维固定 25 g/天）及趋势校准**：按 Katch-McArdle 公式计算非训练日基底（`BMR × 1.40 + 200 kcal`），录入当日训练后自动按肌群/组数/强度叠加训练消耗与增肌额外盈余（全部补碳水）；由 `weekly_review.py` 基于 21 日自然日 OLS 趋势、完整饮食记录和执行度给出微调建议，经你确认后更新 `config/profile.json`。
4. **在线看板**：打开 GitHub Pages 即可查看当日训练日/休息日动态目标、热量/蛋白质/脂肪/碳水/膳食纤维进度、肌酸打卡、当日训练明细与近 30 天体重/体脂趋势。

## 本地验证

运行纯标准库 Python 测试与 Node.js 看板测试：

```powershell
python -B -m unittest discover -s tests -v
node tests/test_dashboard.js index.html
```

## 目录结构

- `AGENTS.md`：项目级规则（隐私脱敏红线、自动入账规范、回复格式）
- `SETUP.md`：手机端 Google Antigravity 云端环境绑定与日常用法
- `index.html`：GitHub Pages 静态看板
- `config/profile.json`：脱敏个人体征与当前方法 B 休息日基底目标
- `data/my_foods.csv`：一级个人常用库（蛋白粉、补剂、已拍配料表与品牌缓存）
- `data/body_metrics.csv`：体重与体脂率记录
- `data/supplements.csv`：每日肌酸打卡记录
- `data/workouts.csv`：每日健身训练记录与方法 B 动态热量加成
- `data/meals/YYYY-MM.csv`：按月饮食流水
- `.agents/skills/diet-logger/`：饮食与训练识别 Skill、清洗后的《中国食物成分表（第 6 版）》1,677 条本地库及查表/记账/训练/复盘/Drive 原图归档脚本

## 权威数据致谢

本地二级食物库整理自开源项目 [Sanotsu/china-food-composition-data](https://github.com/Sanotsu/china-food-composition-data)（基于中国疾病预防控制中心营养与健康所编著《中国食物成分表 标准版 第 6 版》）。
