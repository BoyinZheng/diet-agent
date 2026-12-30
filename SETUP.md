# 云端 Agent 手机端上手指南（3 步开用，零 Token 配置）

本仓库已经托管在云端 GitHub，日常使用**完全不依赖你的本地笔记本电脑**，关机照常在手机上用。

- **云端仓库**：`https://github.com/BoyinZheng/diet-agent`（分支：`main`）
- **在线看板**：`https://boyinzheng.github.io/diet-agent/`

---

## 第 1 步：在手机上打开 Google Antigravity

- **iPhone App**：美区 App Store 下载 **Google Antigravity** 并登录你的 Google 账号。
- **或手机网页端**：浏览器直接访问 `https://antigravity.google.com` 登录。

## 第 2 步：连接云端环境（Remote Agents）与本仓库

1. 点击底部输入框的环境选择器，切换为 **`Remote`**（Google 云端隔离沙盒，不需要开电脑）。
2. 点击项目选择器 → 连接 GitHub（首次需 OAuth 授权一次）→ 选中仓库 **`BoyinZheng/diet-agent`**，分支选 **`main`**。
3. 权限预设建议选 **`Turbo`**（自动写 CSV 和 `git push`，不用每吃一顿饭都手动点“同意”）。
4. **（可选）开启原图私有归档**：在手机 App `Settings > Plugins > Remote Plugins` 或网页端 `antigravity.google.com` 左侧 `Plugins > Marketplace` 启用官方 **Google Drive** 插件并完成一次 OAuth 授权（新开云端对话生效）。当云端环境可读取原图且目标目录校验为本人私有时，餐食照、营养成分表和体脂截图会在记账推送后自动归档到你私人 Drive 的 `DietAgent/YYYY-MM/`（归档异常或超时会自动降级跳过，不阻塞记账；公开 GitHub 仓库继续保持零原图）。如需省去根目录检索，还可在云端项目环境变量中可选配置私有根目录 ID `DIET_DRIVE_ROOT_ID`。

## 第 3 步：日常 3 种用法（直接发图或打字）

1. **吃饭拍照记餐**：拍一张餐食发出去（可顺手补一句如“米饭吃一半”），可直接锁屏吃饭；云端 Agent 会自动加载仓库里的 `AGENTS.md` 与 `diet-logger` Skill，查权威食物库估算、自动写入 CSV 并推送，十几秒后推送回复你本餐拆解、今日缺口和下顿增肌建议。
2. **包装/蛋白粉建库**：拍一张营养成分表照片发出去，Agent 自动折算每 100g 存进一级个人库 `data/my_foods.csv`。
3. **每周体重与体脂复盘**：周末打开手机「康乐达日记」历史记录列表，**截 1 张图发给云端 Agent**，它会自动批量把这一周的体重和体脂率写入 `data/body_metrics.csv` 并给出下周热量微调建议（等你确认后才会改目标）。

> **省配额小贴士**：建议**按天或按周新开一个云端对话**，不要一个月都挤在同一个长对话里发照片；你的全部饮食和体态历史都存在 GitHub 仓库的 CSV 里，开新对话不会丢任何记忆。
