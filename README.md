# Anchor（回锚）

**Reducing Task Resumption Lag for ADHD Knowledge Workers via Adaptive Context Anchoring**
面向 ADHD 知识工作者的自适应断点锚定系统 —— 一个「零摩擦、事件驱动、LLM 语义压缩」的自动化上下文管道。

> 工作名代号：**Anchor**　|　目录：`E:\yzh_project\adhdswitch`　|　状态：Proposal v0.9（待精修投刊）

---

## 一句话主张

ADHD 用户的核心损失不在「不会拆任务」或「不会决策」，而在**被打断/走神之后重新回到原任务所消耗的「任务重启延迟」（Task Resumption Lag）**。Anchor 在后台静默记录工作轨迹，在用户离开任务时用 LLM 把上下文压缩成一张 3 行「断点卡」，并在用户返回时**一键重建工作区 + 置顶「恢复第一步」**，从而把重启延迟从「重新回忆」变成「继续执行」。

---

## 三个「不做」

| 不做 | 为什么 |
| --- | --- |
| 不做任务拆解 / 决策辅助 | 那不是重启延迟的成因，属于既有产品（Todoist / Things / TiVo）覆盖区，缺乏新意 |
| 不做生产力监控面板 | r/ADHD 定性研究明确指出：工具要求的自我监管负担、丢失感与「自责」是比原问题更持久的伤害 |
| 不做「用户手动填表 / 手动打标签」 | 任何依赖手动元数据的机制在 ADHD 场景下依从性必然崩盘 |

---

## 四个干预节点（Anchor 的全部机制）

| 节点 | 触发 | 动作 | 理论锚点 |
| --- | --- | --- | --- |
| **N1 封存（Seal）** | 离开主要工作区 > 阈值 | 抽取最近 15 分钟的文件/浏览/语音 → 压缩成 ≤3 行断点卡写入本地 | 注意残留与切换成本（Leroy 2009）；认知卸载（Risko & Gilbert 2016） |
| **N2 择时（Time the Cue）** | 打断预算内自适应判定 | 决定「此刻弹 / 延后弹 / 不弹」，并选择颗粒度（一句话 / 3 行卡 / 截图卡） | 前瞻记忆（Einstein & McDaniel 1990）；ADHD 前瞻记忆缺陷 |
| **N3 重建（Rebuild）** | 用户点卡片 | 重新打开当时的网页标签组 / 工程文件 / 参考文档，光标定位到最后编辑位 | 情境依赖记忆（Godden & Baddeley 1975）；目标再激活（Altmann & Trafton 2002） |
| **N4 计量（Quantify）** | 每日收尾 | 客观产出量化（非打分），消除「今天好像什么都没干」的次生焦虑 | 自我效能（Bandura）；ADHD 失败框架的干预（r/ADHD 2025） |

---

## 文档导航

| 文件 | 内容 | 读者 |
| --- | --- | --- |
| [PROPOSAL.md](PROPOSAL.md) | 主提案：问题、构念、系统架构、RQ 与假设、评测、伦理、贡献 | 导师 / 审稿人 |
| [THEORY.md](THEORY.md) | **理论→干预映射**：每个节点的理论主张、设计命题、可证伪预测、引用 | 审稿人（最关键） |
| [MVP_SPEC.md](MVP_SPEC.md) | Windows 优先工程规格：采集层、事件 Schema、LLM 压缩、卡片渲染、一键重建、隐私开关 | 工程实现 |
| [EXPERIMENTS.md](EXPERIMENTS.md) | 三段式评测：N-of-1 交叉 AB → 实验室受控中断 → 3–4 周 in-the-wild | 方法 / 实验 |
| [ROADMAP.md](ROADMAP.md) | P0–P6 阶段、退出标准、风险与投稿节奏 | 项目推进 |
| [REFERENCES.md](REFERENCES.md) | 相关工作矩阵 + 完整文献表（标注「已核实 / 待核对卷期页码」） | 写作 |
| [README_使用.md](README_使用.md) | **实现使用手册**：命令、配置、指标口径、隐私机制、故障排查 | 实现者 / 你 |

---

## 实现状态（代码已落地）

| 层 | 位置 | 状态 |
| --- | --- | --- |
| 统一事件 Schema | `anchor/pipeline/schema.py` | ✅ |
| SQLite 存储层 | `anchor/storage/db.py` | ✅ WAL + 批量写入 + 留存降级 |
| 采集器 | `anchor/collectors/` | ✅ Win32 前台钩子 / ActivityWatch / 文件事件 / Git / 编辑器状态 / 语音（可选） |
| Episode 切分 | `anchor/pipeline/episode.py` | ✅ 工作区归属 + 干扰源不打断 + 事件流重建 |
| TRL 指标 | `anchor/metrics/trl.py` | ✅ TRL_prod（主）/ TRL_return（次）/ T_goal–T_state 分解 |
| 切换熵 CSE | `anchor/metrics/entropy.py` | ✅ 归一化熵 + 固定参考词表（跨窗可比） |
| N1 封存 + 压缩 | `anchor/pipeline/seal.py` `compress.py` | ✅ 上下文包 / 三段式 prompt / 溯源校验 / 模板降级 / 出网闸门 |
| N2 择时 | `anchor/pipeline/scheduler.py` | ✅ off / fixed / adaptive 三臂 + 预算 + 深流保护 + 自适应颗粒度 |
| N3 重建 | `anchor/storage/vault.py` | ✅ Markdown 卡片 + 可审查的 `.cmd`/`.ps1` 重建脚本 |
| N4 计量 | `anchor/pipeline/ledger.py` | ✅ 非评判性产出账本（无分数/排名/连续天数） |
| 隐私 | `anchor/storage/privacy.py` | ✅ 语境完整性 / 脱敏 / URL 净化 / 出网闸门 / 审计 |
| LLM 客户端 | `anchor/pipeline/llm_client.py` | ✅ Anthropic/OpenAI 形态自动识别、模型名自动对齐、错误分类诊断 |
| 语义判别器 | `anchor/pipeline/judge.py` | ✅ LLM 判别「工作 vs 干扰」「新任务 vs 延续」，规则兜底 |
| 分析导出 | `scripts/analyze.py` | ✅ RQ1–RQ4 统计 + CSV/JSON 导出 |
| 验证 | `tests/` `scripts/e2e_check.py` `scripts/llm_e2e.py` | ✅ 66 单测 + 端到端 + LLM 链路 |
| 托盘 UI | `anchor/ui/tray.py` | ✅ 双路径（PySide6 / 零依赖降级） |

快速验证：

```powershell
python -m unittest discover -s tests   # 66 个单元测试
python scripts/e2e_check.py             # 全链路端到端
python scripts/llm_e2e.py               # LLM 链路（假端点，复刻真实端点的坑）
python -m anchor.cli llm-check          # 真实端点诊断
python scripts/simulate.py --hours 8    # 合成数据
```

### 大模型在系统里的三个位置

| 位置 | 任务 | 研究意义 |
| --- | --- | --- |
| `compress.py` N1 | 上下文包 → 3 行断点卡 | 已有。附**溯源校验**拦幻觉 |
| `judge.py` N2 | 工作 vs 干扰 / 新任务 vs 延续 | **新增**。让「状态判别」从规则升级为机制变量 |
| `llm_client.py` | 统一推理后端 | 端点形态自动识别 + 失败可诊断 |

`judge.py` 是这次新增的关键：它把「用 app 黑名单猜状态」换成「用语义理解判状态」，
并把判别理由（reason）与来源（source: llm / rule）写进日志，
使得「LLM 判别 vs 规则判别」本身成为一个可做 ablation 的对照臂。

---

## 最小可行路径（只做 3 件也能出论文）

1. **P0 采集 spike**：ActivityWatch + Git/文件监听 → 统一事件 Schema → SQLite。判定能否在 Windows 上稳定、低开销地拿到「窗口-文件-产出」三元组。
2. **P1 MVP**：热键触发 → 截取最近 15 分钟轨迹 → LLM 生成 3 行断点卡 → Obsidian 卡片 → 点击卡片打开对应路径。自用 1–2 周，把噪音摘要和误判砍掉。
3. **P2/P3 机制验证**：做「固定弹 vs 自适应弹/自适应颗粒度」的 N-of-1 交叉 AB，主指标 = 客观重启延迟。若自适应臂在重启延迟上显著优于固定臂，论文主线成立。

---

## 目标会议与取舍

| 侧重 | 目标 | 需要的额外工作 |
| --- | --- | --- |
| 交互设计与呈现机制 | CHI / UIST | 实验室受控实验 + 参与式设计 + 打磨交互 |
| 状态感知与计算建模 | IMWUT / IEEE TAFFC | 行为特征与分类器、状态标注一致性 |
| 长期依从与自我理解 | CSCW / ASSETS / JMIR | 3–4 周 in-the-wild、留存与情绪量表、质性访谈 |
| 软件工程落地 | ASE / ICSE-SEIP | 真实仓库参与式评测、开发者样本 |

**当前锁定**：以「自适应断点锚定」为唯一矛头（CHI/UIST 路线），把状态判别作为**机制变量**（解释何时该弹），把长期依从性作为**外部效度**（证明不是只能活三天）。
