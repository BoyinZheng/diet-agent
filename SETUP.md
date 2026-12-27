# 手机端与体脂秤自动化配置指南

本指南只需在首次启用时花约 **5 分钟** 一次性配好，之后日常称重和拍照记餐全程无感运行。

---

## 一、理清数据流向（为什么不是 GitHub Pages 去拉 Apple 健康？）

Apple 健康（HealthKit）的数据完全加密保存在你的 iPhone 本地，**任何网页（包括 GitHub Pages）都不可能直接去拉它**。

实际跑通的链路是**手机主动推送（Push）**：

```text
体脂秤 → 康乐达日记 → Apple 健康(本机)
                         ↓ (每次关闭康乐达日记时，iOS 快捷指令在解锁态自动读取)
                  POST GitHub API
                         ↓ (免费触发本仓库 GitHub Actions)
              自动去重写入 data/body_metrics.csv + 自动初始化增肌基线
                         ↓
           GitHub Pages 看板 & 反重力云端 Agent 直接读取 CSV
```

---

## 二、开启「康乐达日记 → Apple 健康」同步

1. 打开 iPhone 上的 **「康乐达日记」** → 进入 **「我的」** → 找到 **「苹果健康 / Apple Health」** → 点击开启授权，勾选允许写入 **体重、体脂率、BMI**。
2. 打开 iPhone 自带的 **「健康」App** → 点击右上角头像 → **App** → 找到 **「康乐达日记」**，确认「体重」与「体脂率」写入开关均为开启状态。
3. 上秤测一次，打开 Apple「健康」→ 浏览 → 身体测量，确认能看到最新体重和体脂率。

---

## 三、创建一个仅限本仓库的 GitHub Token（安全最小权限）

> **注意**：Token 只保存在你 iPhone 本地的快捷指令里，**绝对不要写进本仓库任何文件**。

1. 打开 GitHub：右上角头像 → **Settings** → 左侧最底部 **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**。
2. 配置如下：
   - **Token name**：`ios-tanita-sync`
   - **Expiration**：选 90 天或 1 年（到期续一个即可）
   - **Repository access**：选 **Only select repositories** → 只勾选 **`BoyinZheng/diet-agent`**
   - **Repository permissions**：
     - **Actions**：`Read and write`
     - **Contents**：`Read and write`
3. 点击生成并复制这串 `github_pat_...` 开头的 Token。

---

## 四、5 步搭好 iOS「快捷指令」并绑定自动化

打开 iPhone 自带的 **「快捷指令」App** → 点击右上角 `+` 新建快捷指令，命名为 **`同步康乐达体重`**，按顺序添加以下 6 个动作：

### 动作 1：读取最新体重
- 添加动作：**查找健康样本**（Find Health Samples）
- 类型：**体重**（Weight）
- 排序方式：**开始日期** → **最新优先**
- 打开 **限制** → 设为 **`1`** 条
- *(确保健康 App 体重单位为 `kg`)*

### 动作 2：读取最新体脂率
- 添加动作：**查找健康样本**
- 类型：**体脂率**（Body Fat Percentage）
- 排序方式：**开始日期** → **最新优先**
- 打开 **限制** → 设为 **`1`** 条

### 动作 3：取出数值（防格式异常）
- 快捷指令里可直接点击上方动作输出的变量，点变量弹出属性菜单时选 **「值」（Value）**。
- *(不用管体脂率出来是 `0.165` 还是 `16.5`，也不用管日期是中文格式还是斜杠格式，仓库里的 Python 脚本已自动兼容归一化！)*

### 动作 4：构造外层请求字典（或直接用「获取 URL 内容」的 JSON 正文）
- 添加动作：**词典**（Dictionary），先建一个内部词典 `client_payload`（用于存放数据）：
  - 文本 `date` = 选择动作 1（体重健康样本）→ 点变量选属性 **「开始日期」**
  - 文本 `weight_kg` = 选择动作 1（体重健康样本）→ 点变量选属性 **「值」**
  - 文本 `body_fat_pct` = 选择动作 2（体脂率健康样本）→ 点变量选属性 **「值」**
  - 文本 `source` = `apple_health_tanita`

### 动作 5：发送 POST 到 GitHub 触发同步
- 添加动作：**获取 URL 内容**（Get Contents of URL）
- **URL**：
  ```text
  https://api.github.com/repos/BoyinZheng/diet-agent/dispatches
  ```
- 展开更多选项：
  - **方法**：`POST`
  - **标头（Headers）** 添加 4 行：
    - `Authorization`：`Bearer 粘贴你的github_pat_xxx`
    - `Accept`：`application/vnd.github+json`
    - `X-GitHub-Api-Version`：`2022-11-28`
    - `User-Agent`：`iOS-Shortcuts-DietAgent`
  - **请求体**：选 **`JSON`**，添加 2 个键：
    - 文本 `event_type` = `body_metrics`
    - 词典 `client_payload` = 选择动作 4 中建好的词典

### 动作 6：先手动点运行测一次！
- 点击右下角运行按钮，首次会弹窗问是否允许访问 Apple 健康数据，选 **「始终允许」**。
- 正常情况下 GitHub API 返回 HTTP `204`（无正文报错即成功）；过约 20 秒刷新 `https://github.com/BoyinZheng/diet-agent/actions`，看到 **Sync Body Metrics from Apple Health** 变绿，且 `data/body_metrics.csv` 出现你的真实体重与体脂率，说明全链路彻底打通！

### 设为自动触发（免手动点）
1. 在「快捷指令」底部切到 **「自动化」** → `+` → **App**。
2. 选择 App：**「康乐达日记」** → 仅勾选 **「已关闭」** → 勾选 **「立即运行」**（关闭“运行时通知”更安静）。
3. 下一步选择刚才建好的 **`同步康乐达体重`**。
4. 以后每次上秤 → 康乐达日记读完数据 → 划掉/切出 App 的瞬间，数据自动推入 GitHub（此时手机处于解锁状态，完美避开 Apple 健康的锁屏读取限制）。

---

## 五、手机端绑定 Google Antigravity

1. 美区 App Store 安装 **Google Antigravity**（或 Safari 打开 `antigravity.google.com`），登录你的 Google 账号。
2. 底部输入框把环境切到 **Remote**，点击项目选择器连接 GitHub 并选中 **`BoyinZheng/diet-agent`**（分支 `main`）。
3. 权限预设建议选 **Turbo**（自动读写本饮食仓库并推送，免去每顿饭手动点批准）。
4. **建议用法**：按天或按周新开一个云端对话，发饭菜照片/蛋白粉配料表照片即可；历史数据全部沉淀在仓库 CSV 里，换新对话也不会丢记忆。
