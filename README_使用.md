# Anchor 使用手册

面向实现本身的操作文档。理论论证见 `PROPOSAL.md` / `THEORY.md`，实验设计见 `EXPERIMENTS.md`。

---

## 1. 环境

- Python 3.8+（开发环境：3.8.6 / Windows 10）
- 核心功能**零第三方依赖**（仅标准库）
- 推荐安装：`pip install -r requirements.txt`

```powershell
cd E:\yzh_project\adhdswitch
python -m pip install -r requirements.txt
```

---

## 2. 快速开始

```powershell
# 1) 看状态
python -m anchor.cli status

# 2) 开始采集（前台，Ctrl+C 退出）
python -m anchor.cli daemon --watch E:\yzh_project\adhdswitch

# 3) 出一份报告
python -m anchor.cli report

# 4) 看生成的断点卡
python -m anchor.cli cards
```

采集到的东西落在三个地方：

| 位置 | 内容 |
|---|---|
| `data/anchor.db` | SQLite：原始事件、episode、卡片索引 |
| `vault/cards/` | Markdown 断点卡（真相来源，可手改） |
| `vault/restore_scripts/` | N3 重建脚本（`.cmd` / `.ps1`） |

### 2.1 开机自启（推荐：常驻采集）

自采自启脚本会装一个 **Windows 计划任务**，登录时自动拉起 daemon：

```powershell
# 安装（并立即启动一次）
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1

# 查看状态
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Status

# 卸载
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall
```

**为什么是「仅在用户登录时运行」而不是 SYSTEM 账户**：
计划任务若以 SYSTEM 或 Session 0 运行，就没有交互式桌面，
`GetForegroundWindow()` 恒返回 0，窗口标题采集会退化到 Z 序启发式 ——
而**窗口切换正是 TRL 的起点**，起点精度受损等于实验数据作废。
所以任务主体设为当前用户的交互式会话。

任务配置要点：

| 项 | 值 | 理由 |
|---|---|---|
| 触发器 | 用户登录时 | 保证有交互式桌面 |
| 主体 | 当前用户（Interactive） | 同上 |
| 重启 | 异常退出后 1 分钟重启，最多 3 次 | 崩溃自愈 |
| 并发 | `IgnoreNew` | 不启动第二个实例 |

### 2.2 常驻运行的三个保障

**① 单实例锁** —— 开机自启 + 手动启动可能撞车。两个 daemon 同时跑会
**重复计数切换次数与 episode**，这会直接污染 TRL 数据；
还会重复弹提示（用户会直接弃用）。

```powershell
# 手动启动第二个实例会被拦下
python -m anchor.cli daemon
# → [anchor] 已有另一个守护进程在运行（锁：logs\anchor.lock），本次退出。
```

锁文件在 `logs/anchor.lock`。调试时确实需要并发可加 `--no-lock`（不推荐）。

**② 日志轮转** —— daemon 是长驻进程，日志按**天**切分（对齐研究数据的日期粒度），
超过 `collect.log_keep_days`（默认 14 天）自动删除。

```powershell
# 看今天的日志
Get-Content logs\anchor_2026-12-08.log -Tail 50
```

**③ 跨天自动结算账本** —— 00:00 时自动把前一天的产出账本写进 `vault/daily/`。
作为常驻进程，用户不会记得手动跑 `report --write`；
没有这一步，RQ4 的 H4b（降低「无产出感」）就拿不到数据源。

> `--watch` 是**追加**而非替换：最终监听范围 = 默认路径（Documents/Desktop 等）
> ∪ `scope.projects` 登记的项目 ∪ 命令行指定的目录。
> 这点很重要 —— **跨项目切换**是本研究最关心的场景，
> 而 `scope.projects` 里恰恰是用户真正在做的多个项目。

---

## 3. 命令参考

| 命令 | 作用 |
|---|---|
| `daemon [--watch DIR ...] [--regime off\|fixed\|adaptive]` | 运行采集守护进程 |
| `daemon --no-lock` | 跳过单实例锁（调试用；并发会污染指标） |
| `daemon --no-log` | 不重定向到日志文件（前台调试用） |
| `report [--day YYYY-MM-DD] [--write]` | 输出 TRL / 切换熵 / 提示剂量 / 产出账本 |
| `cards [--limit N]` | 列出最近断点卡 |
| `seal` | 手动封存当前工作区（生成一张卡） |
| `accept <card_id> [--run]` | 采纳卡片 → 生成重建脚本（`--run` 直接执行） |
| `status` | 数据库 / 配置 / 计数概览 |
| `regime off\|fixed\|adaptive` | 切换实验臂（写进 settings，下次启动生效） |
| `mode baseline\|static_card\|adaptive_card` | 切换实验臂（决定「有没有卡片」） |
| `privacy wipe [--before N]` | 清空全部 / 仅保留最近 N 天 |
| `privacy retention` | 立即执行留存降级策略 |
| `privacy audit` | 查看隐私审计摘要（只记类型，不记内容） |

---

## 4. 四个干预节点怎么跑

### N1 封存（Seal）— 自动
episode 关闭（切换到别的任务 或 空闲 30 分钟）时自动触发。
要求该 episode 内有产出事件（否则跳过，避免噪音卡）。

流程：`上下文包构造 → 脱敏 → 压缩 → 溯源校验 → 写 Markdown`

压缩有两条路径：
- `seal.llm_mode: none`（默认）→ 模板卡，**零出网**
- `seal.llm_mode: local` → 本地 Ollama（`http://localhost:11434/v1`）
- `seal.llm_mode: cloud` → 云端 API

> 云端模式额外要求 `privacy.allow_upload: true` 且设置了 API key。
> 否则会抛 `PermissionError` 并拒绝发送 —— 这是硬闸，不是提示。

### N2 择时（Schedule）— 自动
封存后的卡片进入待提示队列，由调度器决策：

| regime | 行为 | 用途 |
|---|---|---|
| `off` | 从不提示 | 基线臂 A0 |
| `fixed` | 离开满 5 分钟就弹 `text+restore` | 对照臂 A1 |
| `adaptive` | 预算 + 深流保护 + 自适应颗粒度 | 实验臂 A2 |

`adaptive` 的决策链（每一步都有可记录的理由）：
1. 预算耗尽 → 跳过
2. 中断 < 120s → 跳过（太碎，不值得打断）
3. 深流概率 > 0.7 → 跳过（用户正在产出，别打扰）
4. 用户已自行恢复 → 跳过
5. 长中断但刚恢复 → 延后
6. 展示，颗粒度按任务复杂度选 `micro` / `text` / `text+restore`

### N3 重建（Restore）— 手动
`python -m anchor.cli accept <card_id>` 生成重建脚本。
脚本**只是打开文件/目录/网址**，不改内容、不上传任何东西。
生成后你可以先打开读一遍，确认无误再执行。

### N4 计量（Quantify）— 手动
`python -m anchor.cli report --write` 把当日账本写进 `vault/daily/YYYY-MM-DD.md`。

**账本里没有分数、没有排名、没有连续天数、没有红黑警示。**
这是刻意的：工具一旦变成「失败的提醒物」，用户会弃用它，并产生比原问题更持久的自责。
（依据见 `THEORY.md` T8 与 `REFERENCES.md` 中的 r/ADHD 定性研究。）

---

## 5. 指标口径（写代码前务必对齐）

### TRL_prod（主指标）
```
TRL_prod = t(该工作区的首个产出事件) − t(离开该工作区)
```
- 「产出事件」= 文件写入 / Git commit / 非只读 shell 命令
- 用户**不需要点任何按钮**，TRL 完全由日志派生
- 超过 `metrics.trl_cap_sec`（默认 2 小时）视为「当日未返回」，单独统计，不并入均值

### TRL_return（次指标）
终点换成「前台回到原应用且持续 > 30 秒」。用于与既有文献对齐。
**不能用它做主指标** —— 只切回窗口就能刷高它。

### CSE（切换熵）
归一化香农熵 `H(p) / log2(k)`，按窗口时长加权。
跨窗口比较时用固定参考词表（`entropy_against_vocab`），否则不可比。

> 熵本身不是好坏指标，它只是状态变量。真正要预测的是「高熵 + 无产出」的组合。

---

## 6. 隐私设计

| 机制 | 实现 | 默认 |
|---|---|---|
| local-first | 原始轨迹只进本地 SQLite | 开启 |
| 语境完整性 | 黑名单命中 → 整段剔除，事件标 `sensitivity=2` | 开启 |
| Token 脱敏 | 正则替换 API key / token / 长随机串 | 开启 |
| URL 净化 | 剥离 query 与 fragment | 开启 |
| 出网闸门 | `prepare_for_llm()` 在 `allow_upload=false` 时抛异常 | 关闭出网 |
| 留存降级 | 30 天后标题/URL 降级，7 天后 diff 清空 | 开启 |
| 一键清空 | `privacy wipe` | — |

黑名单可在 `config/config.yaml` 的 `privacy.blacklist` 扩充。

---

## 7. 配置

优先级：内置默认 < `config/config.yaml` < `~/.anchor/config.yaml` < 环境变量。

常用环境变量：
- `ANCHOR_LLM_MODE` = `none` | `local` | `cloud`
- `ANCHOR_LLM_API_KEY`
- `ANCHOR_ALLOW_UPLOAD` = `1`
- `ANCHOR_DAILY_BUDGET`

用户级配置放 `~/.anchor/config.yaml`，内容与 `config/config.yaml` 同结构，
只写想改的键即可（深度合并，不会覆盖未提及的默认值）。

---

## 8. 接入大模型

系统有三个位置用到大模型：

| 位置 | 任务 | 开关 |
| --- | --- | --- |
| N1 压缩 | 上下文包 → 3 行断点卡 | `seal.llm_mode` |
| N2 语义判别 | 工作 vs 干扰 / 新任务 vs 延续 | `judge.llm_mode` + `episode.semantic_judge` |
| 推理后端 | 统一调用封装 | `anchor/pipeline/llm_client.py` |

### 8.1 配置

推荐用环境变量（这样不把 key 写进文件）：

```powershell
$env:ANTHROPIC_BASE_URL="https://your-endpoint"
$env:ANTHROPIC_AUTH_TOKEN="sk-..."
```

也支持 `ANCHOR_LLM_BASE_URL` / `ANCHOR_LLM_API_KEY`，
或写进 `config/config.yaml`：

```yaml
seal:
  llm_mode: cloud
  llm_model: claude-sonnet-5-5
  llm_base_url: https://your-endpoint
```

**还要开 `privacy.allow_upload: true`** —— 这是硬闸门，默认关闭，
未授权时任何出网调用都会抛 `PermissionError`。

#### key 放哪里（重要）

**不要把 key 写进 `config/config.yaml`** —— 那个文件是 git 跟踪的，
提交即等于公开泄露。两种安全做法：

| 方式 | 位置 | 说明 |
| --- | --- | --- |
| 环境变量 | `$env:ANCHOR_LLM_API_KEY` | 临时生效，不持久 |
| 密钥文件 | `~/.anchor/llm_key` | 持久，只你可见，**不入库** |

```powershell
# 写密钥文件（注意用 UTF8 无 BOM，否则客户端读出来会带 BOM 报错）
[IO.File]::WriteAllText("$env:USERPROFILE\.anchor\llm_key", "sk-...", (New-Object Text.UTF8Encoding $false))
```

个人端点配置放 `~/.anchor/config.yaml`（用户级，深度合并覆盖项目配置），
项目 `config/config.yaml` 只留通用默认值。

### 8.1.1 端点形态与 reasoning 开关

| 配置 | 取值 | 说明 |
| --- | --- | --- |
| `seal.llm_shape` | `auto` / `openai` / `anthropic` | `auto` = 先试 OpenAI 形态，失败回退 Anthropic |
| `seal.llm_disable_thinking` | `true` / `false` | 对 deepseek/glm/qwen 下发 `thinking: {type: disabled}` |

**为什么需要 `llm_disable_thinking`**：带推理能力的模型（deepseek / glm / qwen）
默认会烧大量 reasoning token。断点卡是**抽取式**任务（把轨迹压成三行），
不需要思考，而这些 token 既拖延迟又推高成本。关掉后实测延迟从 ~2s 降到 ~0.8s。

注意这个字段**只对已知会思考的模型族下发** —— 对 `gpt-4o-mini` 这类模型
传 `thinking` 会直接 400。

`auto` 形态把 OpenAI 放在前面，也是因为只有 OpenAI 形态能下发 `thinking`。

### 8.1.2 模型选型（实测）

澳门科大 openhub 网关实测（Windows / 断点卡压缩任务）：

| 模型 | 延迟 | reasoning token | 保真度 | 备注 |
| --- | --- | --- | --- | --- |
| `deepseek-v4-flash` | **~1.0s** | 无 | 1.00 | **推荐**：最快、最省、输出质量好 |
| `deepseek-v4-flash-0731` | ~2.2s | 无 | 1.00 | 同系列固定版本 |
| `deepseek-v3.2` | ~1.1s | 0 | 0.50 | 输出退化成了套话，别用 |
| `glm-4.7` | ~2.0s | 0 | 1.00 | 质量可以但更慢 |
| `glm-4.7-flash` | ~48s | — | — | **极慢，排除** |
| `gpt-4o-mini` | ~1.6s | 0 | 1.00 | 可用；注意不支持 `thinking` |

复现：

```powershell
python scripts/llm_cost_bench.py
```

### 8.2 诊断

```powershell
python -m anchor.cli llm-check
```

输出会告诉你：端点可达性、可用模型列表、推理是否成功、
失败的话是**哪一类**问题（认证 / 模型名 / 上游 / 限流）以及怎么修。

配套脚本：

```powershell
python scripts/llm_probe.py    --base-url <url>   # 单端点形态探测
python scripts/llm_matrix.py   --base-url <url>   # 模型 × 形态 矩阵
python scripts/llm_variants.py --base-url <url> --model <m>   # 请求变体穷举
python scripts/llm_e2e.py                            # 假端点跑完整 LLM 链路
```

### 8.3 客户端自动处理的坑

实测中转站常见的三个问题，客户端都自动绕过了：

| 问题 | 表现 | 处理 |
| --- | --- | --- |
| 模型 id 带版本后缀 | 配 `claude-sonnet-5` 但实际是 `claude-sonnet-5-5` | 拉模型列表自动对齐 |
| 新模型拒绝非默认 temperature | 400 `does not support non-default temperature` | 对 `-5` 系模型自动省略该参数 |
| 端点形态不统一 | 有的站只支持 Anthropic，有的只支持 OpenAI | 两种都试，成功后记住 |

### 8.4 降级行为

**任何 LLM 失败都不会中断系统**：

| 失败点 | 降级到 |
| --- | --- |
| 压缩失败 | 模板卡（最高频文件 + 最后编辑行 + 最后一条语音） |
| 语义判别失败 | 规则判别（app 名单 + 标题/URL 关键词） |
| 溯源校验不通过 | 模板卡，并在 payload 里记 `fidelity` |

降级时判别来源标为 `source: rule`、压缩方法标为 `method: template`，
数据里能区分二者 —— 这对 RQ3 的 ablation 分析是必需的。

### 8.5 语义判别（机制变量）

开启后，LLM 取代 app 黑名单来判断「这段活动算不算工作」：

```yaml
episode:
  semantic_judge: true
  semantic_override: true    # 以 LLM 判定为准
  semantic_min_events: 3      # 活动片段太短不调 LLM
  semantic_cooldown_sec: 300  # 同一工作区的判别冷却
judge:
  llm_mode: cloud
```

每次判别都会把 `verdict` / `reason` / `source` 写进事件 payload，
所以「模型判错了」在数据里是**可见、可回溯**的 ——
没有这一点就无法回答「为什么这条提示时机对/错」。

---

## 9. 常见问题

**Q: 报告里 TRL 全是「未在当日返回」？**
A: 采集时间太短。TRL 需要「离开 → 回来并产出」完整闭环，至少要几小时真实数据。
先跑 `python scripts/simulate.py` 看管线是否正常，再用真实数据。

**Q: 一直提示「非交互式会话」？**
A: 你在服务 / 计划任务 / 无 RDP 会话下运行。此时 `GetForegroundWindow()` 返回 0，
窗口标题采集会退化到 Z 序启发式。请在**交互式终端**里跑 `daemon`，
或装 ActivityWatch 把它设为主采集源。

**Q: 没有生成任何卡片？**
A: 三个常见原因，按顺序查：

1. **实验臂是 baseline**（最常见）。`baseline` 是纯观测臂，**不封存不出卡**。
   查当前臂：`python -m anchor.cli mode show`；
   切到能出卡的臂：`python -m anchor.cli mode adaptive_card`。
   臂名持久化在数据库 `settings` 表里，**优先级高于 config.yaml** —— 
   所以改了配置文件却没生效时，先查这里。
2. `episode.require_productive_event` —— 默认只给「有产出」的 episode 生成卡。
   用 `python -m anchor.cli seal` 手动封存一次看是否报错。
3. 离开时长不够 —— `flow.leave_threshold_sec` 默认 180 秒，
   切一下就切回来不会触发封存。

**Q: 卡片一直是模板兜底（method=template）？**
A: LLM 路径失败了。三个可能：

- `privacy.allow_upload: false` → 云端被硬闸门拦下（会打印「未授权出网」）
- 端点不可达 / key 失效 → 跑 `python -m anchor.cli llm-check` 诊断
- 模型输出无法解析成 JSON → 看 `llm_calls.degrade_reason` 与 `issues`

**Q: 想彻底关掉提示？**
A: `python -m anchor.cli regime off`。
注意 `regime` 只管「什么时候弹」，`mode` 管「有没有卡片」——
想彻底静默要 `mode baseline`。

---

## 10. 开发

```powershell
# 单元测试（154 个）
python -m unittest discover -s tests

# 端到端验证（合成数据跑通全链路）
python scripts/e2e_check.py             # 全链路
python scripts/llm_e2e.py               # LLM 链路

# 真实端点全链路（用真实网关跑一遍封存 → 出卡 → 落库）
python scripts/verify_cloud_seal.py

# 模型选型对比（延迟 / token / 保真度）
python scripts/llm_cost_bench.py

# 开机自启（安装 / 状态 / 卸载）
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Status
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall

# 生成模拟数据
python scripts/simulate.py --hours 8
```

`scripts/simulate.py` 生成的数据存在 `data/sim.db`，与真实数据 `data/anchor.db` 物理隔离，
不会污染个人轨迹。

---

## 11. 目录结构

```
adhdswitch/
├── anchor/
│   ├── config.py              配置加载与合并
│   ├── cli.py                 命令行入口
│   ├── daemon.py              采集守护主循环
│   ├── collectors/
│   │   ├── win_focus.py       Win32 前台窗口钩子
│   │   ├── aw_client.py       ActivityWatch REST 客户端
│   │   ├── fs_events.py       文件事件（watchdog / 快照降级）
│   │   ├── git_events.py      Git commit / diff
│   │   ├── editor_state.py    编辑器状态（文件+行号）
│   │   └── voice_note.py      本地语音备注（可选）
│   ├── pipeline/
│   │   ├── schema.py          统一事件 Schema
│   │   ├── episode.py         工作区归属 + episode 切分
│   │   ├── seal.py            N1 上下文包构造
│   │   ├── compress.py        N1 LLM 压缩 + 溯源校验 + 模板降级
│   │   ├── llm_client.py      统一推理后端（形态识别 / 模型对齐 / 错误分类）
│   │   ├── judge.py           N2 语义判别器（工作 vs 干扰 / 新任务 vs 延续）
│   │   ├── scheduler.py       N2 择时 / 预算 / 颗粒度
│   │   └── ledger.py          N4 产出账本
│   ├── metrics/
│   │   ├── trl.py             TRL_prod / TRL_return
│   │   └── entropy.py         CSE
│   ├── storage/
│   │   ├── db.py              SQLite 存储层
│   │   ├── privacy.py         脱敏 / 语境完整性 / 出网闸门
│   │   └── vault.py           Markdown 卡片 + 重建脚本
│   ├── logging_setup.py       日志轮转 + 单实例锁（常驻运行保障）
│   └── ui/                    托盘 UI（待实现）
├── config/config.yaml
├── scripts/
│   ├── simulate.py            合成数据生成
│   ├── e2e_check.py           端到端验证
│   ├── analyze.py             RQ1–RQ4 统计导出
│   ├── llm_e2e.py             LLM 链路验证（假端点）
│   ├── llm_check.py           LLM 端点诊断
│   ├── llm_probe.py           单端点形态探测
│   ├── llm_matrix.py          模型 × 形态 矩阵
│   ├── llm_variants.py        请求变体穷举
│   ├── llm_cost_bench.py      模型选型对比（延迟/token/保真度）
│   ├── verify_cloud_seal.py   真实端点封存链路验证
│   └── install_autostart.ps1  开机自启（Windows 计划任务）
├── tests/
│   ├── test_anchor.py         指标与主链路测试
│   └── test_persistence.py    日志轮转 / 单实例锁 / 监听路径合并
├── data/                      SQLite（gitignore）
├── vault/                     卡片与账本（gitignore）
└── logs/                      运行日志 + 锁文件（gitignore）
```
