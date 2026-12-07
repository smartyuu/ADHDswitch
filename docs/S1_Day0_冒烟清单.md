# S1 第 1 步：24 小时实机冒烟（Day 0）

> 目的：**在进入 18 天正式试验前，确认采集链路在真实桌面上完整跑通一整天**。
> 这一步不做统计分析，只排除「数据根本收不到」这类致命问题。
>
> 依据：ROADMAP.md P3 / EXPERIMENTS.md §1.5。

---

## 0. 前置：端点

| 档案 | 说明 | 内容是否出网 |
|---|---|---|
| `local` | 本地 Ollama（`http://localhost:11434`） | **否** |
| `cloud` | 云端 API key | 是（已脱敏） |

本轮用 `local`（隐私优先，且不受额度限制）。

### ✅ 本机已就绪（2026-12-07 装好并验证）

| 项 | 值 |
|---|---|
| Ollama | `C:\Users\Administrator\AppData\Local\Programs\Ollama\ollama.exe` |
| 模型 | `qwen2.5:7b`（4.36 GB） |
| 端点 | `http://localhost:11434` |

Ollama 装完会自启（托盘图标）。确认：

```powershell
cd E:\yzh_project\adhdswitch
.\anchor.ps1 local llm-check     # 期望：模型列表 ✓ + 推理请求 ✓
```

**若 Ollama 没起**（重启电脑后可能要重新拉起）：

```powershell
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
```

> ⚠️ `anchor.ps1` 的 base url **不要带 `/v1`**（脚本里已处理）。
> 客户端自己会拼 `/v1/messages`，写成 `/v1` 会变成 `/v1/v1` → 404。

> 卡片压缩走的是**后台线程 + 本地缓存**，所以即使 Ollama 临时挂了，
> 也会降级成纯规则模板卡，**不会中断采集**。

### 隐私行为说明（已验证）

`privacy.allow_upload` 管的是「内容会不会离开这台机器」：

| 场景 | 结果 |
|---|---|
| local + 回环地址 + `allow_upload=false` | ✅ 放行（内容不出网） |
| local + 非回环地址 + `allow_upload=false` | ⛔ 降级为模板卡 |
| cloud + `allow_upload=false` | ⛔ 降级为模板卡 |
| cloud + `allow_upload=true` | ✅ 调用 |

验证脚本：`python scripts\privacy_gate_check.py`

---

## 1. 清库：从干净状态开始

冒烟数据会污染 CSE 与切换次数，正式试验前清掉。

```powershell
python -m anchor.cli privacy wipe
python -m anchor.cli status
```

预期：`事件总数 : 0`。

---

## 2. 切到 A0 基线臂

第 1–5 天是 A0（只测不打扰），**D1 就要切**，之后不用再切。

```powershell
python -m anchor.cli regime off
python -m anchor.cli mode show
```

预期：`实验臂: baseline` / `regime: off`。

---

## 3. 开工：前台跑守护进程

```powershell
cd E:\yzh_project\adhdswitch
.\anchor.ps1 local daemon --watch E:\yzh_project\adhdswitch
```

**必须用真正的 Windows 终端**（PowerShell / cmd），
不能是 IDE 内置终端 —— 内置终端是非交互会话，拿不到前台窗口标题。

启动后应看到：

```
[anchor] ActivityWatch 不可用，降级为 Win32 采集
[anchor] 前台窗口监听已启动
[anchor] 文件监听已启动（watchdog）: N 个目录
[anchor] Git 监听已启动: N 个仓库
[anchor] 守护进程启动。Ctrl+C 退出。
```

看到「守护进程启动」后**最小化窗口**，让它跑一整天。

### 正常工作的判据

| 现象 | 期望 |
| --- | --- |
| 切换窗口后事件数增长 | 每次切窗 +1 条 `focus_change` |
| 编辑文件后 | +1 条 `file_change` |
| git 仓库有改动 | +1 条 `git_diff` |
| **没看到任何 traceback** | 有 traceback 就是采集线程死了，见下面 |

> ⚠️ **必须确认没有 traceback**。
> 之前就出现过「Git 轮询线程因 `AttributeError` 静默死掉」——
> 守护进程照跑，但 commit/diff 事件永远不来，TRL 终点会失真。
> 冒烟当天每隔几小时瞄一眼终端输出。

---

## 4. 下班：收工 + 导出

```powershell
# 1. 在守护进程窗口按 Ctrl+C
# 2. 出报告
python -m anchor.cli report --write
# 3. 导出
python -m anchor.cli export --out data/smoke_export
```

---

## 5. 冒烟验收标准

打开 `data/smoke_export/summary.md`，逐条核对：

| 检查项 | 通过标准 | 不通过怎么办 |
| --- | --- | --- |
| 事件总数 | > 100 | 检查是否在非交互终端跑的 |
| 唯一 workspace 数 | ≥ 2（不算只有 `cursor` 一个） | 补登记项目：`python -m anchor.cli projects <路径> --name <名字>` |
| `episode` 数 | ≥ 5（当天有「离开超 180 秒」的切换） | 全 0 说明切窗太频繁或采集断了 |
| TRL 分布表 | 中位数**不是空的** | 同上 |
| `card` 数 | **0**（A0 臂不封存） | > 0 说明臂没切干净 |
| `llm_calls` 数 | 0（A0 臂不调 LLM） | > 0 同上 |
| `nudge_shown` | 0 | > 0 同上 |
| 重复事件组 | 0 | 见下方 |

### 重复事件组 = 0

```powershell
python scripts\smoke_test.py
```

> 注意：冒烟脚本的重复检查**只统计本次运行新增**的事件，
> 不会因为历史遗留数据误报。

### 额外验收：A1/A2 臂的卡片能不能正常生成（**重要**）

A0 臂不出卡，所以冒烟当天**测不到**卡片链路。
在进入正式试验前，必须单独验一次 —— 否则 D8 换到 A1 才发现卡片出不来，
前 7 天的数据就白等了。

```powershell
# 临时切到 A1（固定提示），跑 10 分钟左右，然后 Ctrl+C
python -m anchor.cli regime fixed
.\anchor.ps1 local daemon --watch E:\yzh_project\adhdswitch
```

切走后（去别的窗口待够 180 秒）再切回来，应该看到卡片提示。

收工后检查：

```powershell
python -m anchor.cli cards
```

期望看到卡片，且：

| 检查项 | 通过标准 |
| --- | --- |
| 卡片数 | ≥ 1 |
| `method` | `llm:json`（**不是** `template`） |
| `degraded` | 0 |
| 正文 | 三段齐全：卡点 / 已尝试 / 恢复第一步 |
| `llm_calls` 记录 | ≥ 1 条，`prompt_version` / `raw_output` / `latency_ms` 都有值 |

一键跑完整验证（用真实 Ollama 跑一遍主链路）：

```powershell
python scripts\real_flow_e2e.py
```

期望：`真实端点主链路全部通过 ✓`

验完记得切回 A0：

```powershell
python -m anchor.cli regime off
python -m anchor.cli privacy wipe
```

---

## 6. 填一行日志

`data/s1_daily_log.csv`：

```csv
date,arm,disturb_score,ignored_reason,n_ignored,manual_trl_minutes,notes
2026-12-07,A0,0,,0,,冒烟日，非正式数据
```

> 冒烟日**不计入** 18 天试验的效应量分析，
> 但要留着，用来对比「正式采集」和「试验期采集」的行为差异。

---

## 7. 通过后 → 进入 D1（A0 正式第 1 天）

冒烟通过就说明采集链路可信。第 1 天重新：

```powershell
python -m anchor.cli privacy wipe     # 清掉冒烟数据
python -m anchor.cli regime off       # A0
.\anchor.ps1 local daemon --watch E:\yzh_project\adhdswitch
```

---

## 常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 「当前非交互式会话」 | 在 IDE 内置终端跑的 | 换真正的 Windows 终端 |
| 事件数只有几十条 | 正常（切窗不频繁） | 一条都没有才是问题 |
| 有 traceback | 采集线程死了 | 把 traceback 贴给我 |
| Ollama 报错 | 没起 / 没模型 | `ollama serve` + `ollama pull qwen2.5:7b` |
| 卡片不出现 | **A0 臂本来就不出卡** | 正常，D8 换 A1 才有 |
| workspace 全是 `cursor` | 项目没登记 | `python -m anchor.cli projects <路径> --name <名字>` |
