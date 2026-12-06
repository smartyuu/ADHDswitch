# Anchor：面向 ADHD 知识工作者的自适应断点锚定系统

**Reducing Task Resumption Lag for ADHD Knowledge Workers via Adaptive Context Anchoring**

> Proposal v0.9 ｜ 工作名：Anchor（回锚）｜ 定位：CHI / UIST 路线（自适应触发与呈现），兼顾 IMWUT 的状态建模与 CSCW/ASSETS 的长期依从性。

---

## Abstract（英文，供投稿直接取用）

Knowledge workers with ADHD lose disproportionate time not because they cannot plan or prioritize, but because of what happens in the seconds-to-minutes after attention leaves a task. Interruptions and mind-wandering impose a *task resumption lag*: the time needed to reconstruct the goal, re-enter the working context, and re-engage productive action after returning to a suspended task. Existing productivity tools for ADHD concentrate on planning, task decomposition, and self-monitoring — that is, they require exactly the executive functions that are impaired, and their manual logging burden is a well-documented cause of abandonment. We present **Anchor**, a local-first desktop system that passively captures cross-application work traces, compresses them with an LLM into a three-line *breakpoint card* when the user leaves a task, and restores both the digital workspace and the first action when the user returns. The central research contribution is not the pipeline itself but a mechanistic account of *when* and *at what granularity* context cues should be delivered: grounding adaptive cue timing in activation theory, context-dependent memory, attention residue, prospective memory, and cognitive offloading, and treating cue delivery as a bounded, budgeted intervention rather than a constant stream of reminders. We ground the design in an interruption-and-recovery tradition that has quantified resumption costs of roughly 10–16 minutes, and we derive a set of falsifiable predictions linking cue timing, granularity, and workspace restoration to objectively derived resumption lag. Evaluation combines an N-of-1 alternating A/B deployment, a controlled laboratory interruption study, and a longitudinal in-the-wild deployment measuring retention, card reuse, and self-efficacy. All primary measures are derived automatically from local activity logs; self-report is strictly secondary. We contribute (1) an operationalized, automatically measurable definition of task resumption lag for neurodivergent knowledge work, (2) a theory-grounded account of *adaptive context anchoring* specifying when, how, and at what granularity recovery cues help, (3) an open local-first implementation with a privacy posture designed for neurodivergent users, and (4) initial evidence on the trade-off between recovery benefit and interruption cost — the failure mode that kills most productivity tools for this population.

**关键词**：ADHD · neurodiversity · task resumption lag · context switching · cognitive offloading · prospective memory · HCI · local-first

---

## 1. 问题陈述（Problem Statement）

### 1.1 被误解的痛点

面向 ADHD 的效率工具，绝大多数落在一个隐含假设上：*用户的困难在于「不知道该做什么」*。于是产品形态是待办清单、任务拆解器、AI 优先级排序器。这个假设有两处问题：

1. **因果错位。** 对很多 ADHD 知识工作者而言，难点不是决策与拆解，而是**执行层面的状态重建**：当注意力从一个任务漂移到另一个（或者被外部打断），回来时需要重新回忆「我刚才在干什么、卡在哪、下一步是什么」。这是一个**记忆再激活与情境重建**问题，不是规划问题。
2. **成本错位。** 这类工具把追踪责任交还给用户——手动打标签、手动写进度、手动打卡。对一个执行功能受损的群体，**任何要求用户持续供给元数据的机制，其依从性都会随时间衰减到零**。已有定性证据指出，工具失效带来的自责与罪疚感，往往比原困难本身更持久、更令人痛苦。

### 1.2 已有工作的位置（详见 [REFERENCES.md](REFERENCES.md)）

| 类别 | 代表工作 | 做了什么 | 留下的空白 |
| --- | --- | --- | --- |
| 中断与恢复 | Iqbal & Horvitz (CHI'07)；Altmann & Trafton (Cognitive Science '02)；Cegielski et al. (ISJ'12) | 量化中断成本与恢复延迟（真实计算任务中恢复阶段平均 10–16 分钟量级）；证明「线索可得性」缩短恢复延迟 | 几乎全部基于**非神经多样性**被试；恢复手段是静态界面线索，不是系统级自动化 |
| 自我追踪 / 时间管理 | ActivityWatch、PersonalAnalytics、AL0 | 本地记录窗口、URL、应用与产出事件 | 只做「测量与可视化」，**不主动干预恢复**，也不针对重启延迟建模 |
| ADHD 数字支持 | Brain in Hand；ADHD & Knowledge Work (2024)；Tether (ASE'25) | 结构化日常支持、注意力感知 nudge、ADHD 资源 RAG | 多为「在场注意力推断」或「陪伴式对话」，**未解决跨任务断点的状态封装与再锚定** |
| 通用用户模型 | GUM (UIST'25) | 从计算机使用中构建可校准的用户命题模型 | 目标是「理解用户、主动做事」，不是「降低重启延迟」；**不以 resumption lag 为主指标** |
| 社区定性 | r/ADHD (2025) 5,379 帖主题分析 | 刻画「工具要求的自我监管」「丢失时间」「工具崩坏 → 自责」 | 给出设计原则，未给出可运行的机制 |

### 1.3 核心构念（Constructs）

> 本节是全文最需要精确的部分。构念定义不清，审稿人第一条意见就是「你测的到底是什么」。

**C1 任务重启延迟（Task Resumption Lag, TRL）**
用户从任务 A 切换到任务 B（或受到打断）之后，**返回任务 A 并产生第一个可观测产出事件**所耗费的时间。
- 定义式：`TRL = t(first_productive_event_on_A) − t(departure_from_A)`
- 「可观测产出事件」的定义必须**事先固定且与任务无关**，否则指标会被污染。可选代理：
  - 文件编辑事件（写入、保存、重命名）
  - Git commit / staged diff
  - 终端命令执行（限于非只读类）
  - 文档中连续输入超过 N 个字符的编辑会话
  - 语音备忘录（用户主动说出任务意图并附加到该任务）
- 关键点：**TRL 不需要用户点任何按钮**。它是日志派生量。这既降低负担，又避免自评量表「记不记得刚才卡了多久」的偏差。
- 与既有「resumption lag」的关系：Altmann 等用「回到应用状态」作为终点，我们用「回到**产出状态**」作为终点——后者更严格、更接近真实价值，也更难被「只是把窗口切回来」刷分。

**C2 断点封存质量（Breakpoint Sealing Quality, BSQ）**
系统为某任务生成的断点卡，是否**包含了足够且正确的行动线索**，使用户无需外部回忆即可继续。操作化为三档：
- `S0 无卡片`（对照）
- `S1 文本 3 行`（仅「卡点 / 已尝试 / 恢复第一步」）
- `S2 文本 + 情境重建`（S1 + 工作区一键重建 + 光标定位 + 截图）
- `S3 视觉/思维导图`（实验用扩展臂）

**C3 恢复提示时机（Cue Timing / Cue Regime）**
- `F` 固定：每次切换后固定 N 分钟弹
- `A` 自适应：由状态模型决定「现在弹 / 延后 / 不弹」，且颗粒度随任务复杂度与中断时长变化

**C4 切换熵（Context-Switch Entropy, CSE）**
在滑动窗口 W 内，对应用/窗口身份的分布熵。用于刻画「线程混乱度」。注意：**熵本身不是好坏指标**，它只是状态变量；真正要预测的是「高熵 + 无产出」的组合（见 [THEORY.md](THEORY.md) §4）。

**C5 恢复上下文（Restored Context, RC）**
用户点击卡片后，系统自动恢复的数字环境资产集合（文件路径、URL、标签组、光标位置）。以数量与匹配度客观计量。

---

## 2. 核心主张与研究问题

### 2.1 一句话主张

> **Anchor 把「重新回忆」替换为「环境再激活」：通过在离开任务时自动封存上下文、在返回时自适应地重建环境并置顶第一步操作，降低任务重启延迟，同时严格约束提示成本以避免制造新的打断。**

### 2.2 研究问题

**RQ1（有效性）** 相比基线（无提示 / 固定提示），Anchor 是否显著降低任务重启延迟 TRL？
- H1a：`A` 臂 TRL < `F` 臂 TRL < `S0` 臂。
- H1b：降低量随 BSQ 提升而单调增大（S0 < S1 < S2），即**情境重建相对纯文本摘要有额外收益**（核心机制主张，源自 Godden & Baddeley）。
  - ⚠️ **诚实标注**：Godden & Baddeley (1975) 的情境依赖记忆经典结果在 2021 年的复现研究中**未能**重现同情境优势（Royal Society Open Science）。因此 H1b **不作为既定前提**，而是一个**待检验的经验问题**：Anchor 把「工作区重建是否构成有效情境线索」转化为可操纵的实证条件（S2 的 C2 vs C3 对比），从而绕开复现争议 —— 若重建无额外收益，则该机制被证伪，同样是可发表的结果。

**RQ2（机制）** 哪些理论成分真正贡献了收益？
- H2a（注意残留）：封存质量高时，切换本身带来的注意残留更小 → TRL 下降幅度更大。
- H2b（认知卸载的正确用法）：断点卡作为**外部线索**而非**替代品**时收益最大；若卡片信息量过大反而增加再启动时的搜索成本 → **存在倒 U 型**，预测 `S1` 优于 `S2` 在「低复杂度任务」，`S2` 优于 `S1` 在「高复杂度任务」。这是本提案最具区分度、也最容易被实验证伪的假设。
- H2c（前瞻记忆）：带时间锚点与情境锚点的卡片，其「被实际点击率」显著高于纯内容卡片。

**RQ3（择时）** 自适应择时（`A`）相对于固定择时（`F`）能否在**同等恢复收益下**降低**打扰总成本**（被中断次数、被关闭提示次数、主观打断感）？
- H3a：`A` 臂的 TRL 不劣于 `F` 臂，但提示暴露次数与打断感显著更低。
- 这一 RQ 是本工作最重要的「顶刊护栏」：证明我们不是「加了一堆提醒所以有用」，而是**用更少的提醒取得了同等收益**。

**RQ4（长期与自我理解）** 在 3–4 周真实环境部署中，Anchor 是否能被持续使用并改善自我效能感、降低「什么都没干」的次生焦虑？
- H4a：卡片**复用率**（被点击后确实产生产出的比例）随第 1 周到第 4 周不显著下降。
- H4b：产出量化视图（客观、非评判性）显著降低「无产出感」自评。
- H4c：留存主因分析——若因「噪音/负担」弃用，则说明自适应择时失效（构成失败模式证据，也是有价值的负结果）。

### 2.3 与「方案二 / 方案三」的关系（避免铺平）

- **状态判别**（原方案二）在本提案中**降级为机制变量**：它是 RQ3 自适应臂的内部决策器（判断「高熵 + 无推进」），不是独立贡献点。这样避免两个矛头。
- **长期依从性**（原方案三）**降级为外部效度**：它是 RQ4，用来证明机制在真实生活中没被时间冲垮，而不是核心创新。
- 唯一矛头：**「何时、以何种颗粒度、以何种形式交付恢复上下文，能最优地降低任务重启延迟而不制造新打断」**。

---

## 3. 系统架构

### 3.1 三层管道

```mermaid
flowchart TB
    subgraph L1["L1 感知层：后台静默探针"]
        A1[窗口/焦点切换<br/>ActivityWatch + WinEventHook]
        A2[工作产出微事件<br/>Git / 文件保存 / IDE / 终端]
        A3[零摩擦语音流<br/>全局热键 + 本地 Whisper]
        A4[浏览与标签组快照]
    end
    subgraph L2["L2 处理层：语义切片与状态压缩"]
        B1[统一事件 Schema<br/>归一化为 TaskEpisode]
        B2[断点提取<br/>离开前 W 分钟窗口]
        B3[LLM 语义压缩<br/>≤3 行断点卡]
        B4[状态判别<br/>CSE / 无产出检测 / 消耗预算]
    end
    subgraph L3["L3 唤醒层：情境感知的一键还原"]
        C1[卡片呈现<br/>置顶「恢复第一步」]
        C2[工作区重建<br/>文件 + URL + 光标]
        C3[每日产出账本<br/>非评判性量化]
    end
    L1 --> L2 --> L3
    L3 -.消费即标注.-> L1
```

### 3.2 关键设计取舍

| 取舍 | 选择 | 理由 |
| --- | --- | --- |
| 采集 | 双层：ActivityWatch（稳定、低侵入） + 自建 Win32 hook（补 Git/文件/光标位） | ActivityWatch 覆盖窗口/URL 但缺产出事件与光标位置 |
| 摘要 | LLM 压缩而非规则模板 | 规则模板无法产生「恢复第一步」这类语义线索；但必须**强约束输出 schema**（≤3 行、固定三段式） |
| 触发 | 事件驱动为主（离开工作区、文件保存、Git commit、热键），定时为辅（收尾账本） | 「零摩擦」的前提是系统替用户判断，而不是让用户判断 |
| 存储 | 全本地 SQLite + 本地 vault（Obsidian / Markdown） | 行为轨迹是高度敏感数据；上传即失去可信度，且违反语境完整性 |
| 呈现 | 常驻轻量卡片列表（非弹窗轰炸）+ 可选单条浮窗 | 打断成本是本工作的核心自变量，不能自己制造噪声 |
| 指标 | 全部日志派生 | 降低执行负担 + 规避生产力监控伦理风险 |

### 3.3 四个干预节点

**N1 封存（Seal）** — 触发：用户离开某「主工作区」（IDE / 编辑器 / 文档 / 指定仓库）超过阈值 τ（默认 8 分钟，可调）。
动作：抽取离开前 15 分钟窗口内的文件变更、Git diff、浏览记录、最后一句语音 → LLM 压缩为 ≤3 行卡片（当前卡点 / 已尝试 / 恢复第一步）→ 写入本地卡片库，同时记录一份「重建清单」（文件路径、URL、编辑位置）。
理论：注意残留（Leroy 2009）与切换成本（Rubinstein, Meyer & Evans 2001）→ 离场时做高质量封存可降低再入场时的重建成本。认知卸载（Gilbert 2016）→ 外部化状态可释放工作记忆，但只有当外部线索**触发提取**而非**替代回忆**时才有效。
> 对应理论条目：**T1**（注意残留与切换成本）、**T4**（认知卸载）｜对应假设：**P1.1–P1.3、P4.1–P4.3**｜详见 [THEORY.md](THEORY.md)

**N2 择时（Time the Cue）** — 触发：系统内部调度器。
动作：根据（中断时长、上下文复杂度估计、切换熵、近期产出事件密度、用户当前是否处于深流段、每日打扰预算余额）决定：弹 / 延后 / 不弹，以及用哪种颗粒度（S1 文本 / S2 含重建 / 一句话微提醒）。
理论：前瞻记忆（Einstein & McDaniel 1990）+ ADHD 前瞻记忆缺陷（Fuermaier et al. 2013：损害集中在**任务规划与任务切换**，计划回忆正常；Klein et al. 2012：**时间型**前瞻记忆受损）→ 提示必须绑定「时间 + 情境 + 可见性」；认知负荷（Sweller）+ 打断成本 → 打扰预算。
> 对应理论条目：**T5**（前瞻记忆与提示时机）、**T6**（ADHD 状态调控缺陷）、**T7**（认知负荷与打断预算）｜对应假设：**P5.1–P5.3、P6.1–P6.3、P7.2**｜详见 [THEORY.md](THEORY.md)

**N3 重建（Rebuild）** — 触发：用户点击卡片。
动作：调用 OS 层脚本重新打开当时的文件（并定位到上次编辑行/列）、URL 集合、浏览器标签组；把「恢复第一步」置顶为卡片首行。
理论：情境依赖记忆（Godden & Baddeley 1975）→ 恢复**编码情境**比提供**抽象描述**更利于再激活；目标再激活（Altmann & Trafton 2002）→ 恢复需重建目标层表征，而不只是文件路径。
> 对应理论条目：**T2**（情境依赖记忆）、**T3**（目标再激活与中断恢复）｜对应假设：**P2.1–P2.3、P3.1–P3.3、P6.2**｜详见 [THEORY.md](THEORY.md)

**N4 计量（Quantify）** — 触发：收尾（可自动或热键）。
动作：汇总当日客观产出（提交数、编辑字数、解决缺陷数、完成的产出事件、完成的任务回合数），以中性语言呈现：「今天在 4 个线程间切换 19 次，累计推进 1200 字草稿、解决 2 个缺陷、完成 3 封邮件」。
理论：自我效能（Bandura）+ 失败框架（r/ADHD 2025 的自责主题）→ 用客观可数事实替代评判性自我评价，降低「我什么都没干」的次生焦虑。**红线：绝不做排名、评分、对比、连续打卡天数。**
> 对应理论条目：**T8**（自我效能、失败框架与次生焦虑）｜对应假设：**P8.1–P8.4**｜详见 [THEORY.md](THEORY.md)

---

## 4. 为什么是 ADHD（机制而非修辞）

审稿人一定会问：中断恢复不新鲜，为什么 ADHD 值得单独研究？答案是三条**可测量的机制性差异**，而非「更严重」这种修辞：

1. **状态调控缺陷使「封存-重建」成为主要瓶颈。** Barkley (1997) 将 ADHD 核心症状重构为执行功能（尤其是反应抑制与工作记忆）缺陷；Miyake et al. (2000) 的 MFQ 证据显示 ADHD 个体在**状态—情境—目标转换**维度受损显著。任务切换恰恰要求高频的状态转换。
2. **ADHD 个体在「自身潜力与自我要求」上存在系统性落差。** Fuermaier et al. (2021) 在 1231 人社区样本 + 134 名临床样本中发现：ADHD 患者中 **55–69%** 报告「难以高效完成工作」「未能达到自身潜力」，但「绩效评估差」「被解雇」等**显性失败**比例明显更低——即困难集中在「未达潜力」的主观—能力落差上，而非已经发生的失败上。这一分布直接决定了干预的位置：应当降低「重新投入」的过程成本，而不是事后做绩效评价。
3. **时间盲（time blindness）与前瞻记忆缺陷。** Barkley 的「时间构造能力」模型指出 ADHD 存在时间知觉/时间估计困难；而 Fuermaier et al. (2013) 显示 ADHD 前瞻记忆的受损**集中在任务规划与任务切换**（d=1.60 / d=0.94），而计划回忆与自启动几乎无差异；Klein et al. (2012) 进一步表明受损主要在**时间型**前瞻记忆。这意味着「待会儿回来继续」的意图在没有外部时间锚的情况下极易失败，但也意味着**只要提供时间锚与明确的下一步动作，缺陷可以被外部线索补偿**。

**推论（可写进 contribution）**：上述差异共同预测——对 ADHD 知识工作者而言，**减少重启延迟的边际收益应显著高于神经典型被试**，且「情境重建」类干预相对「纯文本摘要」类干预的**相对优势应更大**。这是一个明确可检验的调节假设（moderation hypothesis），也是本工作区别于通用 interruption research 的理论立足点。

---

## 5. 评测设计（概要，详见 [EXPERIMENTS.md](EXPERIMENTS.md)）

### 5.1 三段式

| 阶段 | 设计 | 目的 | 主要指标 |
| --- | --- | --- | --- |
| **S1 N-of-1** | 个体内交替 A/B（基线 / 固定 / 自适应），每臂 ≥ 5 天，≥ 2 周 | 快速验证效应量与可行性 | TRL、启动延迟、提示暴露数、打扰感（每日 1 题，≤10 秒） |
| **S2 实验室** | 受控中断范式（30–40 名 ADHD + 匹配对照），随机分配 S1/S2/无提示 | 检验机制、获得因果证据与对照 | TRL、首个产出事件时间、NASA-TLX、状态判别标注一致性 |
| **S3 in-the-wild** | 3–4 周真实部署（10–15 人） | 外部效度、留存、自我效能 | 卡片复用率、留存、自效能量表、质性访谈 |

### 5.2 指标原则（写进论文会被夸的部分）

1. **客观优先**：主指标全部由本地日志自动计算，用户不填任何东西。
2. **零打卡**：每日唯一自填项为一条 ≤10 秒的 Likert「今天的打断感」，且可关闭。
3. **多源三角验证**：TRL 同时用「产出事件口径」与「窗口返回口径」计算，两者不一致的样本单独分析——避免「只是把窗口切回来」的伪改善。
4. **预注册**：主指标、排除规则、分析模型在数据收集前预注册到 OSF。
5. **负结果可发表**：若自适应臂不优于固定臂，说明「择时」不是杠杆点，仍是有价值的机制否证。

### 5.3 分析计划

- S1：个体内重复测量线性混合模型，`TRL ~ arm * (1|day) + (1|episode_type)`，含日效应与任务复杂度协变量；报告效应量与自助法置信区间。
- S2：混合效应模型，`TRL ~ condition * group * BSQ`，ADHD 作为调节变量（直接检验 §4 的 moderation hypothesis）。
- S3：生存分析（卡片被点击后是否产生产出）与混合方法并置（量化 + 访谈主题）。

---

## 6. 伦理与隐私（这一节决定录用与否）

ADHD 群体的行为轨迹数据（工作时长、切换频率、可能涉及工作内容）属于**高敏感 + 高污名化**数据。设计必须内建以下约束，且这些约束本身可作为贡献陈述：

1. **Local-first 硬约束**：原始轨迹永不上传；LLM 调用默认走本地模型，或对脱敏后的摘要片段做一次性云调用并明确提示用户。提供「完全离线模式」。
2. **语境完整性审计**：借鉴 GUM (UIST'25) 的 Audit 模块思想，系统在调用 LLM 前自动过滤「用户不会期望被处理」的片段（如网银凭据输入、私人聊天、密码管理器窗口）。可作为可写的一节。
3. **零评判性**：不产生评分、不排名、不显示「连续打卡天数」。产出账本仅呈现可数事实与总量，不做单位时间效率排名。
4. **可解释与可撤销**：每张卡片可展开查看其原始证据（哪几个文件、哪段 diff、哪句语音），用户可删除任意数据与整段历史。
5. **数据留存策略**：原始窗口标题/URL 可配置为仅保留 N 天；文件内容片段不进日志，只存路径与 diff 摘要。
6. **知情同意与退出**：任何形式的部署都需书面知情同意，随时一键停用并彻底删除；自用数据仅用于本人研究，不做他人数据收集，除非单独 IRB 审批。
7. **反对效率监控叙事**：明确声明本系统**不用于**雇主监控与个人绩效评估——这是招募神经多样性被试时最重要的信任建设点，也是 r/ADHD 定性研究所强调的「工具不应加重自责」的直接回应。

---

## 7. 风险、失败模式与应对

| 风险 | 表现 | 应对 |
| --- | --- | --- |
| 摘要有害（倒 U 型） | 卡片太长/太泛，反而增加搜索成本 | RQ2 的 H2b 显式检验倒 U；默认输出严格 ≤3 行；提供颗粒度切换 |
| 噪音淹没价值 | 高频切换时生成大量卡片 | 打断预算 + 去重 + 「仅在有产出的工作区封存」 |
| 隐私顾虑导致弃用 | 试用者不装 / 不开权限 | 事件级开关、可解释审计、离线模式 |
| 客观指标被「刷」 | 用户只要切回窗口即算恢复 | 双口径指标 + 首个**产出事件**作为硬终点 |
| LLM 幻觉 | 断点卡写出不存在的事实 | 卡片内每条断言必须可溯源到日志条目（引用式输出），不可溯源即不写 |
| 依从性三周衰减 | 新鲜感消失后停用 | N4 的产出账本提供持续价值；S3 专门测量复用率曲线 |
| 效应量太小 | N-of-1 看不出差异 | 先在 N-of-1 做效应量估计，再据此定 S2 样本量；预设最小可检测效应 |
| 「监控感」反噬 | 用户感到被观察 | 完全本地 + 可见的开关 + 不留存内容的默认策略 + 访谈中专项探查 |

---

## 8. 预期贡献

1. **构念贡献**：把「任务重启延迟」操作化为**日志自动派生**的、可在真实环境长期观测的量，并证明其与既有基于自评的恢复成本测量之间的差异与收敛效度。
2. **理论贡献**：提出 **Adaptive Context Anchoring** 框架——明确指定「何时（timing）、何物（granularity/content）、何形式（workspace restoration）」三类设计变量如何相互作用，以及它们与认知卸载、前瞻记忆、注意残留之间的关系，并给出可证伪预测（含倒 U 型假设）。
3. **系统贡献**：一个 local-first、事件驱动、LLM 语义压缩的上下文管道，实现从「多线程行为轨迹」到「可执行断点」再到「环境再激活」的闭环，且全部隐私约束内建。
4. **实证贡献**：在 ADHD 样本上首次系统比较固定 vs. 自适应恢复提示对重启延迟、打扰成本与自我效能的影响，并给出一套神经多样性友好型自动化的设计原则与失败模式清单。

---

## 8.5 预期局限（提前声明，避免审稿人当作「未想到」）

1. **情境依赖记忆的复现争议**：Godden & Baddeley (1975) 的经典结果在 2021 年复现研究中未能重现同情境优势。本工作因此**不把情境重建当作既定有效**，而是把它作为**可操纵的实证条件**（RQ1 的核心对比）来检验。
2. **注意残留文献的外推限制**：Attention Residue 的实验范式多基于短时程简单任务切换，而 Anchor 面对的是长时程复杂知识任务。跨范式外推需谨慎。
3. **「减少切换」这一前提本身可能被 ADHD 特性削弱**：若延迟厌恶/即时奖励敏感性导致 ADHD 个体**偏好**频繁切换（Sonuga-Barke），则「减少切换次数」应让位于「让切换后的返回更廉价」。这是一个需要在访谈与行为数据中检验的前提，已列入 [EXPERIMENTS.md](EXPERIMENTS.md) 的探针问题。
4. **自选择偏倚**：愿意安装行为追踪的 ADHD 用户本身就是高功能、高自我要求群体，结论不能外推到全体 ADHD 人群。
5. **指标诱发行为改变（Goodhart 风险）**：一旦产出事件可被观测，用户可能为指标而操作。S3 设有专项探针问题，并用更隐性的产出定义做交叉校验。
6. **自然实验的解释力受限**：P7.3（提示被忽略 → TRL 上升）存在自选择偏倚，只能作为弱证据。
7. **单点 LLM 摘要保真度**：无直接 HCI 理论基础可引，只能以「可溯源约束 + 幻觉率评测 + 模板降级」作经验性约束，并把它列为已知缺口。
8. **实验室外推的效度**：受控中断与真实 ADHD 情境（脑内走神而非外部通知）存在差异，需 S3 补足。

---

## 9. 文档关系

```mermaid
flowchart LR
    README[README.md<br/>速览与导航] --> PROPOSAL[PROPOSAL.md<br/>主提案]
    PROPOSAL --> THEORY[THEORY.md<br/>理论→节点映射]
    PROPOSAL --> MVP[MVP_SPEC.md<br/>工程规格]
    PROPOSAL --> EXP[EXPERIMENTS.md<br/>评测设计]
    PROPOSAL --> ROAD[ROADMAP.md<br/>阶段路线]
    THEORY --> EXP
    MVP --> ROAD
    EXP --> ROAD
    REFS[REFERENCES.md<br/>文献矩阵] --> PROPOSAL
```
