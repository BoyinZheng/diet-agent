# 原图私有归档细节与个人食物库双审边界

## 1. Google Drive 私有归档说明

- 命名格式：`DietAgent/YYYY-MM/YYYY-MM-DD_HHMM_<kind>_<hash16><ext>`，`<kind>` 为 `breakfast|lunch|dinner|snack|label|body`；图片格式严格按文件头魔数识别，临时文件仅在仓库外系统临时目录中转并自动清理。
- **速度优化与缓存**：
  - 日常归档默认走轻量快速路径（直接解析 `DietAgent/YYYY-MM` 并上传，免去每次 4 次重复权限复查与全月列举；默认信任已缓存或显式 `DIET_DRIVE_ROOT_ID` 指向的本人私有目录，不再重复调用 `info`/`permissions`）。
  - 本机用户私有缓存（不在仓库内）采用原子替换写入，属 best-effort 加速（极罕见并发进程写缓存可能互相覆盖并多触发一次查询/上传）；本地哈希索引绑定 `month_id` 且 24 小时过期，目录重建或 404 时会自动清空旧 ID 与旧哈希并重查一次，上传超时仍标 `unknown` 禁止重试。
  - 若在云端/本地环境变量配置 `DIET_DRIVE_ROOT_ID`，冷启动可直接跳过根目录搜索（严禁将 ID 写入公开仓库）。
  - **补发历史原图**（无 CSV 变更）或需跨会话远端全月去重（兼容旧 8 位哈希）时，传 `--dedupe`：`publish.py --archive-kind lunch --archive-date ... --archive-time ... --dedupe --archive-paths ...`（非 `--dedupe` 模式下，在 Drive 网页端手工增删的文件不会立即同步到本地哈希缓存）。
  - 如需显式执行严格目录私有性复查（`info` + `permissions`），传 `--strict-privacy`。
- **时间与删除口径**：显式传北京时间 `--archive-date`/`--archive-time`（餐食按原餐时间，跨日康乐达截图按接收当日）；删除餐食记录默认保留 Drive 原图。

## 2. 个人食物库双审标记与后台 `audit_foods.py` 边界

- **标记自动失效**：通过 `lookup.py --add-personal` 修改营养数值、默认份量、来源或业务备注时，旧的 `[AGY已核 ... | Codex已核 ...]` 标记会自动清除以触发重审；仅增删别名或完全一致复写时保留。若用户事后补发了营养成分表或实物证据但暂未改数值，提醒核查是否需清标重审。
- **后台定时双审（AGY × Codex）豁免与红线**：
  - 豁免日常记餐的自动 `git pull / commit / push`；后台阶段仅允许调用受控只读子命令（`audit_foods.py snapshot / fetch-photos / run-codex / cleanup`），严禁修改仓库文件、严禁调用 Drive `mutate`、严禁下载或传输 `body` 体脂截图、严禁在仓库内落盘参考图或输出 Drive ID/链接。
  - 所有 `data/my_foods.csv` 改动与双状态标记写入均须等待用户明确确认后，通过 `audit_foods.py apply` 执行，且永不回溯修改历史 `data/meals/*.csv`。
