"""语义状态判别器（N2 的 LLM 机制变量）。

研究定位（THEORY.md §C2 / T5 / T7）：

当前的调度规则用的是**表层特征**（app 名单、窗口标题关键词、切换熵阈值）。
但提案里「方案二：状态判别」要作为**机制变量**，就必须有一个能识别
「这到底是在工作还是在摸鱼」「这是新任务还是旧任务续作」的判别器。

这正是大模型擅长而规则不擅长的：
- 规则问「窗口标题里有没有 'github'」→ 假阳性极高（看 GitHub 文档也是工作）
- LLM 问「这个窗口里的活动，是在推进一个技术任务吗？」→ 能读懂语义

**两个判别任务：**

A. `work_vs_distraction` —— 这段活动是工作还是干扰？
   - 输入：一段窗口/浏览活动摘要
   - 输出：work / distraction / ambiguous + 理由
   - 用途：替代 app 黑名单（规则）作为主工作区判据

B. `task_boundary` —— 这是新任务还是上一个任务的延续？
   - 输入：前后两个窗口/文件上下文
   - 输出：continuation / new_task / ambiguous + 理由
   - 用途：修正 episode 切分边界（当前用 app 切换 + 超时启发式）

**关键设计：判别结果必须可解释、可审查、可被人类覆盖。**
每个判别都返回 reason 字段，并写入 events 表的 payload，
使得「模型判错了」这件事在数据里是可见、可回溯的 ——
这对论文的 RQ3 机制分析是必需的，否则无法回答「为什么这条提示时机对/错」。

**降级策略**：LLM 不可用时回落到规则判别器（app 黑名单 + 标题关键词），
并把 `source: rule` 记入 payload，确保数据里能区分两种判别来源。
"""

from __future__ import print_function

import json

from ..pipeline.schema import FOCUS_CHANGE, WEB_VISIT

# 判别来源标记
SOURCE_LLM = "llm"
SOURCE_RULE = "rule"

WORK = "work"
DISTRACTION = "distraction"
AMBIGUOUS = "ambiguous"
CONTINUATION = "continuation"
NEW_TASK = "new_task"

WORK_PROMPT = """判断下面这段电脑使用活动是在推进工作，还是在分散注意力。

判别标准（严格按语义，不要按关键词）：
- work：正在推进一个具体的任务（写代码、读技术文档、查资料、写文档、做设计、沟通协作等）
- distraction：与任何在手任务无关的消耗（娱乐、无目的浏览、社交刷屏、购物、游戏）
- ambiguous：无法判断（例如应用太泛、只有标题看不出在做什么）

重要：
1. 「在浏览器里看 Stack Overflow / arXiv / 文档站」通常是 work，不要因为是浏览器就判 distraction。
2. 「在浏览器里看视频/购物/社交」通常是 distraction。
3. 只有应用名和窗口标题，没有实际操作内容时，若无法判断请给 ambiguous，不要猜。

活动摘要（时间顺序）：
{activity}

只输出 JSON：{{"verdict": "work"|"distraction"|"ambiguous", "reason": "一句话理由"}}
"""

BOUNDARY_PROMPT = """判断前后两段活动是不是同一个任务。

判别标准：
- continuation：两段在推进同一件事（即使换了工具/窗口）
- new_task：后一段是另一件事
- ambiguous：证据不足

只有当两段明显指向同一个目标时才算 continuation。仅仅「在同一个应用里」不算。

前一段：
{before}

后一段：
{after}

只输出 JSON：{{"verdict": "continuation"|"new_task"|"ambiguous", "reason": "一句话理由"}}
"""


class SemanticClassifier(object):
    """语义判别器。LLM 优先，规则兜底。"""

    def __init__(self, cfg=None, client=None, privacy=None):
        from ..config import as_config
        from ..storage.privacy import PrivacyFilter

        self.cfg = as_config(cfg)
        self.privacy = privacy or PrivacyFilter(self.cfg)
        self.mode = self.cfg.get_path("judge.llm_mode", "none")
        self._client = client
        self.last_error = None

    @property
    def client(self):
        if self._client is None:
            from .llm_client import LLMClient

            self._client = LLMClient(self.cfg)
        return self._client

    # ------------------------------------------------------------------
    def judge_activity(self, events):
        """判别一段活动是工作还是干扰。

        events: list of {ts, app, title, url}
        返回 dict: {verdict, reason, source, confidence}
        """
        if not events:
            return {"verdict": AMBIGUOUS, "reason": "无活动", "source": SOURCE_RULE,
                    "confidence": 0.0}

        if self.mode in ("cloud", "local"):
            try:
                activity = self._render_activity(events)
                prompt = WORK_PROMPT.format(activity=activity)
                payload = self.privacy.prepare_for_llm(activity)
                del payload  # 闸门已放行；正文已在 prompt 中
                from .llm_client import LLMError

                text = self.client.complete(prompt, max_tokens=200, temperature=0.0)
                parsed = _parse_json(text)
                if parsed and parsed.get("verdict") in (WORK, DISTRACTION, AMBIGUOUS):
                    return {
                        "verdict": parsed["verdict"],
                        "reason": str(parsed.get("reason", ""))[:200],
                        "source": SOURCE_LLM,
                        "confidence": 0.8,
                    }
            except PermissionError:
                raise
            except Exception as exc:
                self.last_error = exc
                print("[anchor] 语义判别失败，回落规则判别: %s" % exc)

        return self._rule_judge_activity(events)

    def judge_boundary(self, before_events, after_events):
        """判别前后两段是否同一任务。"""
        if not before_events or not after_events:
            return {"verdict": AMBIGUOUS, "reason": "证据不足", "source": SOURCE_RULE,
                    "confidence": 0.0}

        if self.mode in ("cloud", "local"):
            try:
                before = self._render_activity(before_events)
                after = self._render_activity(after_events)
                prompt = BOUNDARY_PROMPT.format(before=before, after=after)
                from .llm_client import LLMError

                text = self.client.complete(prompt, max_tokens=200, temperature=0.0)
                parsed = _parse_json(text)
                if parsed and parsed.get("verdict") in (CONTINUATION, NEW_TASK, AMBIGUOUS):
                    return {
                        "verdict": parsed["verdict"],
                        "reason": str(parsed.get("reason", ""))[:200],
                        "source": SOURCE_LLM,
                        "confidence": 0.8,
                    }
            except PermissionError:
                raise
            except Exception as exc:
                self.last_error = exc
                print("[anchor] 边界判别失败，回落规则判别: %s" % exc)

        return self._rule_judge_boundary(before_events, after_events)

    # ------------------------------------------------------------------
    def _render_activity(self, events):
        """把事件渲染成紧凑的语义摘要（给 LLM 看）。"""
        lines = []
        for event in events[:25]:
            app = event.get("app") or "?"
            title = (event.get("window_title") or "")[:90]
            url = event.get("url") or ""
            piece = "- [%s] %s" % (app, title)
            if url:
                piece += " <%s>" % url[:70]
            lines.append(piece)
        return "\n".join(lines)

    def _rule_judge_activity(self, events):
        """规则兜底：app 名单 + 标题/URL 关键词。

        设计要点：**浏览器不等于摸鱼**。
        在浏览器里看技术文档 / 查 API / 读论文是典型的工作行为，
        只有娱乐/社交/购物类的浏览器活动才算干扰。
        """
        from .episode import WorkspaceClassifier

        classifier = WorkspaceClassifier(self.cfg)
        counts = {WORK: 0, DISTRACTION: 0, AMBIGUOUS: 0}
        for event in events:
            role = classifier.classify(event.get("app"))
            if role == "work":
                counts[WORK] += 1
            elif role == "distractor":
                counts[DISTRACTION] += 1
            else:
                counts[AMBIGUOUS] += 1

        # 标题/URL 关键词覆盖（对 app 名单的补充）
        work_words = ("github", "stackoverflow", "arxiv", "docs", "documentation",
                      "jira", "notion", "figma", "scholar", "mdn", "readthedocs",
                      "developer.mozilla", "pypi", "npmjs", "devdocs", "w3.org",
                      "python.org", "api reference", "reference", "tutorial",
                      "zhihu", "csdn", "juejin", "掘金", "博客", "文档")
        fun_words = ("bilibili", "哔哩哔哩", "youtube", "netflix", "douyin",
                     "抖音", "taobao", "淘宝", "jd.com", "amazon", "instagram",
                     "tiktok", "weibo", "微博", "zhihu.com/hot", "steam",
                     "music", "163.com", "netease")
        for event in events:
            haystack = " ".join([
                str(event.get("app") or ""),
                str(event.get("window_title") or ""),
                str(event.get("url") or ""),
            ]).lower()
            if any(word in haystack for word in fun_words):
                counts[DISTRACTION] += 1
            elif any(word in haystack for word in work_words):
                counts[WORK] += 1

        total = sum(counts.values()) or 1
        if counts[WORK] / float(total) >= 0.5:
            verdict = WORK
        elif counts[DISTRACTION] / float(total) >= 0.5:
            verdict = DISTRACTION
        else:
            verdict = AMBIGUOUS
        return {
            "verdict": verdict,
            "reason": "规则判别（app 名单 + 标题/URL 关键词）",
            "source": SOURCE_RULE,
            "confidence": 0.4,
        }

    def _rule_judge_boundary(self, before_events, after_events):
        """规则兜底：同一 app 视为延续。"""
        before_apps = set(e.get("app") for e in before_events if e.get("app"))
        after_apps = set(e.get("app") for e in after_events if e.get("app"))
        shared = before_apps & after_apps
        if shared:
            return {
                "verdict": CONTINUATION,
                "reason": "规则判别：共享应用 %s" % ", ".join(sorted(shared)[:3]),
                "source": SOURCE_RULE,
                "confidence": 0.4,
            }
        return {
            "verdict": NEW_TASK,
            "reason": "规则判别：无共享应用",
            "source": SOURCE_RULE,
            "confidence": 0.3,
        }


def _parse_json(text):
    """从 LLM 输出里抽出 JSON 对象（容忍 ```json 包裹与前后废话）。"""
    if not text:
        return None
    raw = str(text).strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3]
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(raw[start:end + 1])
    except Exception:
        return None
