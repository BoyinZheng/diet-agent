# Diet Agent · 个人云端饮食与增肌追踪仓库

基于 **Google Antigravity (Remote Agents) + GitHub 公开仓库 + iOS 快捷指令 + GitHub Pages** 搭建的零订阅、可编程饮食追踪系统。

## 工作流一览

1. **手机拍照记餐**：在 iOS 端打开 Google Antigravity App（切到 `Remote` 绑定本仓库），直接拍餐食或营养成分表发给 Agent → Agent 按三级食物库查表估算、自动写入 `data/meals/YYYY-MM.csv` 并 `git push`，立刻回复本餐拆解、今日缺口与下顿增肌建议。
2. **体脂秤无感同步**：百利达体脂秤 → 康乐达日记 → Apple 健康 → iOS 快捷指令（关闭康乐达日记时自动触发）→ GitHub Actions 写入 `data/body_metrics.csv`。
3. **动态趋势校准**：首次同步体重与体脂率后，自动按 Katch-McArdle 公式初始化干净增肌基准目标；满 14 天后运行 `weekly_review.py`，基于 7 日均重增速给出微调建议，经你确认后更新 `config/profile.json`。
4. **在线看板**：访问本仓库对应的 GitHub Pages，查看当日热量/蛋白质/脂肪/碳水进度、肌酸打卡与近 30 天体重/体脂趋势。

## 目录结构

- `AGENTS.md`：项目级规则（隐私脱敏红线、自动入账规范、回复格式）
- `SETUP.md`：康乐达日记 + Apple 健康 + iOS 快捷指令 + Antigravity 手机端配置手册
- `index.html`：GitHub Pages 静态看板
- `config/profile.json`：脱敏个人体征与当前每日营养目标
- `data/my_foods.csv`：一级个人常用库（蛋白粉、补剂、已拍配料表与品牌缓存）
- `data/body_metrics.csv`：体脂秤同步记录
- `data/supplements.csv`：每日肌酸打卡记录
- `data/meals/YYYY-MM.csv`：按月饮食流水
- `.agents/skills/diet-logger/`：饮食识别 Skill、清洗后的《中国食物成分表（第 6 版）》本地库及查表/记账/复盘脚本

## 权威数据致谢

本地二级食物库整理自开源项目 [Sanotsu/china-food-composition-data](https://github.com/Sanotsu/china-food-composition-data)（基于中国疾病预防控制中心营养与健康所编著《中国食物成分表 标准版 第 6 版》）。
