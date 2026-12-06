# MVP_SPEC.md：Anchor 工程规格（Windows 优先，预留 macOS 适配点）

> 目标：一条命令能跑起来的本地闭环 —— **采集 → 封存 → 卡片 → 一键重建 → 指标派生**。
> 阶段划分见 [ROADMAP.md](ROADMAP.md)，指标定义与实验条件见 [EXPERIMENTS.md](EXPERIMENTS.md)。
> 本文件不重复解释「为什么」，只回答「怎么建」。

---

## 0. 技术选型总表

| 层 | 选型 | 备选 | 理由 |
| --- | --- | --- | --- |
| 语言/运行时 | Python 3.11+（采集、压缩、指标） | Rust（若性能吃紧） | 与 Whisper/LSM SDK 生态契合；P0 阶段性能不是瓶颈 |
| 窗口/URL 采集 | **ActivityWatch**（本地 aw-server + aw-watcher-window + aw-watcher-webactivity） | 自建 `SetWinEventHook` | ActivityWatch 成熟、跨平台、已有导出 API；避免重复造轮子 |
| 应用切换钩子 | `pywin32` 的 `SetWinEventHook(EVENT_SYSTEM_FOREGROUND)` | Native C# hook | 事件级钩子开销低；用于拿「切换时刻」的精确时间戳 |
| 文件产出 | `watchdog`（文件系统事件） | Git hooks | 捕获编辑/保存/重命名，映射为「产出事件」 |
| Git 产出 | `git log`/`git status` 轮询 + `post-commit` hook | dulwich | commit / diff 摘要 |
| 编辑位置 | VS Code `extensions.telemetry`？→ 否。改用 **插件/状态栏读取**：VS Code 侧写一个极小扩展导出 `activeTextEditor.selection`；JetBrains 用 IDE REST 插件 | 编辑器无关的通用做法：解析「最近保存文件的最后修改行」 | 定位到上次编辑位置是 N3 的关键细节 |
| 语音备注 | 全局热键 + 录音（`sounddevice` / `pyaudio`） + **faster-whisper**（本地） | Windows 语音听写 API | 本地转写，隐私可控；3 秒短录音足够 |
| 语义压缩 | LLM API（Claude/Gemini）或本地模型（Qwen3 / Llama 3.x via Ollama） | — | 云端调用时只发**脱敏后的摘要片段**，且每次调用对用户可见 |
| 卡片存储 | 本地 Markdown vault（Obsidian 目录）+ SQLite 元数据 | 纯 SQLite | Markdown 让人能读、能手改、能被其他工具消费；Obsidian 生态适合 PKM |
| 卡片呈现 | 自建轻量托盘应用（PySide6/Qt 或 Tauri）+ 全局快捷键 | Raycast(仅 macOS) / PowerToys | 需要「置顶首行 + 一键重建」的自定义 UI，跨平台统一 |
| 一键重建 | 生成的 **PowerShell / `start` / `explorer` 脚本** + `ms-settings:`/`vscode://file` URI | AutoHotkey | URI 打开路径与行号（`vscode://file/path:line:col`）标准可用 |
| 指标计算 | SQLite + pandas 派生层 | — | 全部自动生成，零手工 |

**隐私默认值**：原始窗口标题、URL、文件内容片段 **只留在本地**；LLM 调用前跑一遍「语境完整性过滤」；云端模式下只上传结构化的「事件摘要」而非原文。

---

## 1. 目录结构

```
E:\yzh_project\adhdswitch\
  anchor\                    # 应用代码
    collectors\              # 采集器
      aw_client.py           # ActivityWatch 查询封装
      win_focus.py           # SetWinEventHook 前台窗口事件
      fs_events.py           # watchdog 文件事件
      git_events.py          # git 事件
      editor_state.py        # 编辑位置（VS Code 扩展 / JetBrains）
      voice_note.py          # 录音 + faster-whisper
    pipeline\
      schema.py              # 统一事件 Schema
      episode.py             # TaskEpisode 切分与归一化
      seal.py                # N1 封存：抽取窗口 → 构造上下文包
      compress.py            # LLM 压缩 → 断点卡（强约束 schema）
      verify.py              # 溯源校验（防幻觉）
      scheduler.py           # N2 择时 + 打断预算
      restore.py             # N3 重建
      ledger.py              # N4 产出账本
    metrics\
      trl.py                 # 重启延迟派生
      entropy.py             # 切换熵 CSE
      productivity.py        # 产出事件密度
      report.py              # 每日/每周报告
    ui\
      tray.py                # 托盘 + 卡片面板
      hotkey.py              # 全局热键
    storage\
      db.py                  # SQLite
      vault.py               # Markdown 卡片读写
      privacy.py             # 语境完整性过滤、留存策略
  extensions\
    vscode-anchor\           # 导出 activeTextEditor 位置
  config\
    config.yaml
    prompts\                 # 断点卡 prompt 模板与版本
  data\                      # 本地数据库（不进版本库）
  vault\                     # 卡片 Markdown 输出（Obsidian 可直接打开）
  scripts\                   # 重建脚本生成器
  tests\
```

---

## 2. 统一事件 Schema

所有采集器写入同一张表 `events`，保证后续指标计算与 LLM 上下文一致。

```python
# anchor/pipeline/schema.py
from typing import Literal, TypedDict, Optional
from datetime import datetime

EventKind = Literal[
    "focus_change",     # 前台窗口/应用切换
    "web_visit",        # 浏览器 URL 访问
    "file_change",      # 文件写入/保存/重命名
    "git_commit",       # 提交
    "git_diff",         # 未提交变更快照
    "shell_cmd",        # 终端命令（可选，默认关闭）
    "voice_note",       # 语音备注转写
    "editor_state",     # 编辑器光标位置
    "nudge_shown",      # 系统展示了提示（用于计算暴露量）
    "nudge_accepted",   # 用户点击/采纳了卡片
    "nudge_dismissed",  # 用户忽略/关闭了提示
    "restore_executed", # 执行了工作区重建
]

class Event(TypedDict):
    id: int
    ts: float                 # unix 时间戳（float，保留毫秒）
    kind: EventKind
    app: str                  # 应用名，如 "Code", "chrome", "Word"
    window_title: str         # 窗口标题（可配置截断/哈希）
    url: Optional[str]
    path: Optional[str]       # 文件绝对路径
    repo: Optional[str]       # 所属 git 仓库
    payload: dict             # 其余结构化信息（如 diff 摘要、位置、转写文本）
    workspace_key: str        # 归属的工作区（见 §3）
    sensitivity: int          # 0=普通 1=敏感 2=禁止上传
```

### 2.1 SQLite 表结构

```sql
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  app TEXT,
  window_title TEXT,
  url TEXT,
  path TEXT,
  repo TEXT,
  payload TEXT,          -- JSON
  workspace_key TEXT,
  sensitivity INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS idx_events_ws ON events(workspace_key, ts);

CREATE TABLE IF NOT EXISTS episodes (           -- TaskEpisode：任务回合
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workspace_key TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL NOT NULL,
  anchor_app TEXT,            -- 判定为"主工作区"的应用
  task_label TEXT,            -- 可选：LLM 从窗口标题聚类出的任务标签
  exit_reason TEXT,           # switch | idle | explicit
  sealed_card_id INTEGER      -- 关联断点卡
);

CREATE TABLE IF NOT EXISTS cards (              -- 断点卡
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL NOT NULL,
  episode_id INTEGER,
  workspace_key TEXT,
  granularity TEXT,          -- micro | text | text+restore | visual
  body_md TEXT,             -- ≤3 行断点正文
  next_action TEXT,         -- 置顶的"恢复第一步"
  restore_manifest TEXT,    -- JSON：文件/URL/位置，用于 N3
  evidence TEXT,            -- JSON：溯源到的 event ids
  fidelity REAL,            -- LLM 摘要与证据的一致性评分（自评/启发式）
  confidence REAL,
  shown_at REAL,
  accepted_at REAL,
  dismissed_at REAL
);

CREATE TABLE IF NOT EXISTS restores (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER NOT NULL,
  executed_at REAL NOT NULL,
  items_opened INTEGER,     -- 实际打开的资产数
  items_expected INTEGER,
  matched REAL              -- 匹配度
);

CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
```

---

## 3. 工作区切分（TaskEpisode）

「任务」不是用户标注的，而是从行为里**推断**出来的。规则：

1. **归属规则**：前台应用属于「主工作区集合」（用户可在设置里配置：VS Code、JetBrains、Word、Obsidian、Chrome 中特定工作区……）的事件，归入当前 `workspace_key`；社交/娱乐类应用（微博、B站、Steam）被标记为 `distractor`，**不打断**工作区，但计入 CSE。
2. **切分规则**：
   - 主工作区 A → 非主工作区，且停留 > τ（默认 8 分钟）→ 关闭 episode A，`exit_reason=switch`
   - 主工作区 A → 主工作区 B（不同 workspace_key）→ 关闭 A，开启 B
   - 同一 app 但不同 workspace_key（如不同仓库/不同 Chrome profile）→ 视为切换
   - 空闲（无事件）> 30 分钟 → 关闭 episode，`exit_reason=idle`
3. **任务标签**（可选、低优先）：用窗口标题聚类（TF-IDF + 层次聚类）给 episode 打 `task_label`，让用户在卡片列表里能「按任务」而不是「按应用」浏览。**注意**：这是自动推断，不要求用户手动命名。

---

## 4. N1 封存（Seal）

### 4.1 触发

- 事件驱动：episode 关闭时（switch/idle）立即触发。
- 兜底：每 15 分钟扫描一次「超过 τ 仍停留在主工作区但已无产出事件」的僵持区间（此时预生成卡片，防止用户直接关机丢失上下文）。

### 4.2 上下文包构造

对 episode E，取 E 最后 W 分钟（默认 15，可配置 5/15/30）：

```python
context_pack = {
    "episode": {
        "workspace_key": ...,
        "app_sequence": [...],           # 应用切换序列（带时长）
        "duration_sec": ...,
        "exit_reason": ...,
    },
    "files": [                            # 按最后修改时间倒序，取前 10
        {"path":..., "last_edited_line":..., "change_count":..., "diff_summary":...}
    ],
    "git": {"repo":..., "commits":[...], "uncommitted_files":[...], "last_diff_head":...},
    "web": [{"url":..., "title":..., "duration_sec":...}],   # 取前 8
    "voice_notes": [{"text":..., "ts":...}],                  # 最后 2 条
    "editor": {"last_file":..., "line":..., "col":...},
}
```

**脱敏与过滤**（在 LLM 调用前）：
- 过滤 `sensitivity=2` 的事件（如密码管理器、网银、验证码窗口）。
- 过滤标题/URL 中的 token（正则识别 `key=`, `token=`, 长 hex/base64 串）→ 替换为 `<REDACTED>`。
- 若命中「语境完整性黑名单」（用户可编辑，如 `*.bank.com`、`password*`、`Slack - #private`）→ 整段剔除并记录一次审计事件。

### 4.3 压缩 Prompt（强约束）

```text
你是任务断点记录器。根据下面的工作轨迹摘要，生成一张"断点卡"。
严格输出 Markdown，且必须恰好包含三个字段，每个字段一行，不超过 3 行总长度：
- 卡点：正在解决的具体问题
- 已尝试：已经做过的尝试（最多 2 项）
- 恢复第一步：一个具体、可立即执行的动作（含文件名/行号/命令/URL）

硬性规则：
1. 每一条断言必须能对应到给定摘要中的具体条目；无法对应的内容一律不写。
2. 不要写鼓励性、心理性或评价性文字。
3. 不要写"你今天很努力"之类内容。
4. 若摘要信息不足，只输出卡点与恢复第一步，并让恢复第一步是一个"打开某文件并查看"的动作。

工作轨迹摘要：
{context_pack}
```

**输出解析**：严格解析三段式；解析失败 → 降级为「模板卡」（由最高频文件 + 最后编辑行生成），并在卡片上标记 `low_fidelity`，不弹窗，仅进列表。

**溯源校验（防幻觉）**：把生成文本中的文件路径、函数名、数字与 `context_pack` 做匹配；未匹配的关键断言 → 触发一次「重生成（更严格）」；再失败则回落到模板卡。

---

## 5. N2 择时与打断预算（Scheduler）

### 5.1 决策输入

| 特征 | 计算方式 |
| --- | --- |
| 中断时长 `d` | `now − episode.ended_at` |
| 任务复杂度 `c` | 该 episode 内的 distinct 文件数、distinct 符号数、diff 行数、浏览深度，加权归一 |
| 切换熵 `CSE` | 过去 60 分钟窗口内应用身份分布的香农熵（归一化） |
| 无产出长度 `nopro` | 当前 episode 内自上次产出事件以来的时长 |
| 深流概率 `flow` | 近 20 分钟内产出事件密度高 + CSE 低 + 少切换 → flow≈1 |
| 卡片新鲜度 | 该卡片是否已展示过、是否被忽略过 |
| 预算余额 `budget` | 当日剩余提示额度 |

### 5.2 决策规则（自适应臂）

```
if 预算用尽 or flow_prob > 0.7:      → 不展示（记 nudge_shown 计数为 0，仅入库）
elif d < 2min:                       → 不展示（还没到需要帮助的量级）
elif d > 30min and nopro < 5min:      → 展示（用户已自行恢复，别打扰）
elif c 高 and d > 10min:             → 展示 full 颗粒度（S2：文本 + 重建）
elif c 低:                           → 展示 micro 颗粒度（一句话）
else:                                → 展示 text 颗粒度（S1）
```

固定臂（对照）规则：`d > 5min` 即展示 full 颗粒度，无预算、无深流判断。

### 5.3 打扰预算

- 默认：每日 ≤ 12 次自动浮窗；列表面板随时可查（列表不计预算）。
- 用户可随时设置「安静时段」「专注模式」「全局静音」。
- 每一次展示都写 `nudge_shown`，每一次忽略写 `nudge_dismissed`——这两个事件是 RQ3 剂量-反应分析的基础数据。

### 5.4 提示形态（尽量不打断）

- **不使用模态弹窗**。默认是托盘图标上的角标 + 列表项高亮。
- 可选浮窗：仅当「用户在 30 秒内即将回到该工作区」（由 app 切换预告推断）时，才以非模态小条形式出现在对应窗口边缘。
- 首行永远固定为「恢复第一步」，因为 T3 预测其贡献最大。

---

## 6. N3 重建（Rebuild）

### 6.1 重建清单（restore manifest）

封存时生成：
```json
{
  "files": [{"path": "...", "line": 42, "col": 7, "open_with": "code"}],
  "urls":  ["https://...", "..."],
  "dirs":  ["E:\\proj\\repo"],
  "focus": {"path": "...", "line": 42}
}
```

### 6.2 执行

- 文件：`code --goto file:line:col`（VS Code）、`start "" "path"`（默认程序）、`explorer /select,"path"`（资源管理器）。
- URL：Chrome `start chrome "<url1>" "<url2>"`（可恢复标签组）。
- 目录：`explorer "dir"`。
- 全部写入一个 `.ps1` / `.cmd` 脚本并执行，便于用户审查与禁用。

### 6.3 重建后的计量

- `restores` 表写入：预期资产数、实际打开数、匹配度。
- **关键**：重建只算「环境就位」，**不算恢复完成**。TRL 的终点是首个产出事件（见 §8）。

---

## 7. N4 产出账本（Ledger）

每日生成一份，中性措辞：

```markdown
## 2026-12-06
- 线程：4 个任务回合 · 跨任务切换 19 次 · 最长专注段 47 分钟
- 产出：草稿 +1,200 字 · 提交 3 次 · 文件保存 27 次 · 语音备注 4 条
- 完成回合：5 / 8
```

**明确禁止**：效率评分、排名、「你今天效率为 78 分」、连续使用天数、与其他用户比较、红色警示色块。
**允许**：绝对量、与自己昨日的对比（默认关闭，由用户开启）。

---

## 8. 指标派生层

### 8.1 TRL（任务重启延迟）—— 主指标

```
对每个 episode E（exit_reason='switch'）：
    t_depart = E.ended_at
    t_first_output = 首次出现"属于 E.workspace_key 的产出事件"的 ts
    TRL = t_first_output - t_depart        # 秒
```
产出事件定义（写入配置，可开关）：
- `file_change`：在 E.workspace_key 对应的路径集合内的写入/保存
- `git_commit`：`repo` 属于 E.workspace_key
- `shell_cmd`：非只读命令（默认关闭，因隐私与噪声）

**双口径并列**：
- `TRL_prod`：以产出事件为终点（主指标）
- `TRL_return`：以「前台应用重新回到 E 的 anchor_app 且持续 > 30s」为终点（次指标，用于与既有文献对齐）

### 8.2 其他派生指标

| 指标 | 定义 |
| --- | --- |
| 启动延迟 `Startup Lag` | 从「决定做某事」到首个产出事件的时长（用 voice_note 作为「决定」标记，或用 episode 开始为代理） |
| 切换熵 `CSE` | 滑动窗口 W=60min 内应用分布熵（归一化到 0–1） |
| 无产出回合占比 | `nopro > 5min` 的回合数 / 总回合数 |
| 产出事件密度 | 每小时产出事件数 |
| 提示有效率 | `accepted / shown`；**复用率** = 点击卡片且 30 分钟内产生产出 / 卡片总数 |
| 打扰剂量 | 每人每日 `nudge_shown` 次数、忽略率 |
| 恢复匹配度 | 重建清单中被实际打开的资产比例 |

### 8.3 与理论假设的对应

| 假设 | 指标 |
| --- | --- |
| P1.1 / P2.1 / P3.1 | TRL_prod 按 BSQ 分层比较 |
| P4.1 倒 U | TRL_prod 对卡片字数/信息量做二次项回归 |
| P5.1 / P5.2 | 卡片点击率、采纳时延 |
| P6.1 / P6.2 | 组间 TRL 与分解项比较（实验室阶段） |
| P7.2 | TRL 与提示暴露数（自适应 vs 固定） |
| P8.1 / P8.4 | 每日 1 题自评 + 复用率曲线 |

---

## 9. 隐私与数据治理实现

1. **本地优先**：SQLite 与 vault 都在本地；默认无任何出网行为（可用防火墙规则验证）。
2. **可见性**：托盘菜单常驻显示「今日已上传 X 次，均为脱敏摘要」，可一键查看每次上传的原文 payload。
3. **黑名单**：正则 + 域名列表，命中即整段剔除；审计日志记录「剔除了什么类型」而非内容。
4. **留存策略**：原始 `window_title` / `url` 默认保留 30 天后自动降级为哈希；`payload` 中的 diff 摘要保留 7 天。
5. **一键清除**：删除全部 / 删除某时间段 / 只保留聚合指标。
6. **实验模式**：当用户开启「研究模式」时，额外生成一份**去标识化**的派生指标导出（用于 N-of-1 分析），明确列出导出的字段清单。

---

## 10. 降级与容错

| 故障 | 降级行为 |
| --- | --- |
| ActivityWatch 服务未启动 | 仅用 WinEventHook + watchdog，功能降级但不断 |
| LLM 不可用 | 用模板卡（最高频文件 + 最后编辑行 + 最后一条语音） |
| 语音转写失败 | 忽略语音，仅用其他事件 |
| 卡片解析失败 | 模板卡 + `low_fidelity` 标记 |
| 用户关闭所有权限 | 仅保留手动热键触发的「手动封存」模式 |

---

## 11. 里程碑化的可交付件（MVP 验收清单）

- [ ] 能稳定记录窗口切换、文件保存、Git commit，且 CPU 占用 < 2%、内存 < 200MB
- [ ] 离开工作区 8 分钟后自动生成一张 ≤3 行卡片，卡片每条断言可溯源到具体 event
- [ ] 卡片首行是「恢复第一步」，点击后能打开对应文件并定位到行、打开对应 URL
- [ ] 每日自动生成 TRL_prod、CSE、无产出回合占比的派生报告
- [ ] 全程无出网请求（可用 Wireshark/断网验证）
- [ ] 自用 14 天：手动复核至少 20 张卡片的准确率与有用率，记录噪音类型清单

---

## 12. 与「顶刊」的接口：可被审稿人攻击的点与预设回答

| 攻击点 | 预设回答 |
| --- | --- |
| 「ActivityWatch 已经有了」 | ActivityWatch 只做测量；本工作做的是**自动封存 + 情境重建 + 以 TRL 为主指标的闭环评估**。可在 MVP 中把 ActivityWatch 当纯采集器，贡献不在采集 |
| 「这不就是 Todoist/Notion AI 的 reminder 吗」 | 差异在于触发源（被动行为事件 vs 人工计划）、恢复对象（**环境重建**而非任务条目）、主指标（TRL 客观派生 vs 任务完成率） |
| 「LLM 摘要不可靠」 | 溯源约束 + 幻觉率评测 + 模板降级；并把「摘要保真度」作为受控变量单独评测 |
| 「监控感」 | 全本地 + 可见审计 + 无评分 + 反对效率监控叙事；且用 r/ADHD 定性证据支撑这一设计取舍 |
| 「效应量可能很小」 | N-of-1 先做效应量估计再定实验室样本量；TRL 的基线在文献中为 10–16 分钟量级，即使相对降低 20% 也有明确实践意义 |
