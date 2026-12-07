# S1 第 1 步：24 小时实机冒烟（Day 0）

> 目的：**在进入 18 天正式试验前，确认采集链路在真实桌面上完整跑通一整天**。
> 这一步不做统计分析，只排除「数据根本收不到」这类致命问题。
>
> 依据：ROADMAP.md P3 / EXPERIMENTS.md §1.5。

---

## 0. 前置：端点

| 档案 | 说明 | 内容是否出网 |
|---|---|---|
| `local` | 本地 Ollama（`http://localhost:11434/v1`） | **否** |
| `cloud` | 云端 API key | 是（已脱敏） |

本轮用 `local`（隐私优先，且不受额度限制）。

```powershell
cd E:\yzh_project\adhdswitch
.\anchor.ps1 local status        # 确认端点通
```

若报「端点不可达」：

```powershell
# Ollama 没起
ollama serve
# 模型没下
ollama pull qwen2.5:7b
```

> 卡片压缩走的是**后台线程 + 本地缓存**，所以即使 Ollama 临时挂了，
> 也会降级成纯规则模板卡，**不会中断采集**。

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
