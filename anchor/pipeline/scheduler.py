"""N2 择时与打断预算（Scheduler）—— 本工作唯一矛头的实现。

这是 RQ3 的被操纵变量：**自适应择时（adaptive）** vs **固定择时（fixed）**。

设计原则（THEORY.md T5/T7）：
- 提示本身是一次打断 → 必须有预算、必须让位于深流段。
- 前瞻记忆要求「时间 + 情境 + 可得性」三锚绑定 → 卡片带时间锚，且只在用户
  真正回到该工作区的时机才最有效。
- 颗粒度随任务复杂度自适应（THEORY.md P4.2）。

三种 regime：
- off      ：不提示（基线臂 A0）
- fixed    ：离开 5 分钟后固定弹 full 颗粒度（对照臂 A1）
- adaptive ：本模块的决策逻辑（实验臂 A2）
"""

from __future__ import print_function

import json
import time

from ..metrics.entropy import entropy_by_duration
from ..metrics.trl import load_events
from ..pipeline.schema import (
    EDITOR_STATE, FILE_CHANGE, GIT_COMMIT, NUDGE_ACCEPTED,
    NUDGE_DISMISSED, NUDGE_SHOWN, PRODUCING_KINDS, VOICE_NOTE,
)

GRANULARITY_MICRO = "micro"
GRANULARITY_TEXT = "text"
GRANULARITY_RESTORE = "text+restore"
GRANULARITY_VISUAL = "visual"


class Decision(object):
    """一次调度决策的结果（完整记录，供可解释性分析）。"""

    def __init__(self, action, granularity=None, reason="", features=None):
        self.action = action          # show | defer | skip
        self.granularity = granularity
        self.reason = reason
        self.features = features or {}

    def to_dict(self):
        return {
            "action": self.action,
            "granularity": self.granularity,
            "reason": self.reason,
            "features": self.features,
        }

    def __repr__(self):
        return "<Decision %s/%s %s>" % (self.action, self.granularity, self.reason)


class Scheduler(object):
    """按 regime 决定「弹 / 延后 / 不弹」以及颗粒度。"""

    def __init__(self, db, cfg=None, regime="adaptive"):
        from ..config import as_config

        self.cfg = as_config(cfg)
        self.db = db
        self.regime = regime
        sched_cfg = self.cfg.get_path("scheduler", {}) or {}
        self.daily_budget = int(sched_cfg.get("daily_budget", 12))
        self.min_interrupt = float(sched_cfg.get("min_interrupt_sec", 120))
        self.flow_window = float(sched_cfg.get("flow_window_sec", 1200))
        self.flow_min_events = int(sched_cfg.get("flow_min_events", 4))
        self.high_entropy_threshold = float(sched_cfg.get("high_entropy_threshold", 0.75))
        self.nopro_threshold = float(sched_cfg.get("nopro_threshold_sec", 300))

    # ------------------------------------------------------------------
    def set_regime(self, regime):
        """切换实验臂：off / fixed / adaptive。"""
        if regime not in ("off", "fixed", "adaptive"):
            raise ValueError("未知 regime: %s" % regime)
        self.regime = regime

    # ------------------------------------------------------------------
    def budget_remaining(self, day_start):
        """当日剩余提示预算。"""
        rows = self.db.query(
            "SELECT COUNT(*) AS n FROM events WHERE kind = ? AND ts >= ?",
            (NUDGE_SHOWN, day_start),
        )
        used = rows[0]["n"] if rows else 0
        return max(0, self.daily_budget - used)

    # ------------------------------------------------------------------
    def features_for(self, card, now=None):
        """计算决策所需的特征向量。"""
        now = now or time.time()
        departed = card.get("departed_at") or card.get("created_at") or now
        key = card.get("workspace_key") or ""

        window = self.cfg.get_path("metrics.entropy_window_sec", 3600)
        events = load_events(self.db, now - window, now)
        attention = [e for e in events if e["kind"] in ("focus_change", "web_visit")]
        cse = entropy_by_duration(attention) if attention else 0.0

        # 近 flow_window 内的产出事件数（深流判定）
        flow_events = [
            e for e in events
            if e["kind"] in PRODUCING_KINDS and e["ts"] >= now - self.flow_window
        ]

        # 该工作区自离开以来的无产出时长
        produced = [
            e for e in events
            if e["kind"] in PRODUCING_KINDS and e.get("workspace_key") == key
            and e["ts"] >= departed
        ]
        nopro = (now - departed) if not produced else 0.0

        complexity = self._complexity(card)

        return {
            "interrupt_sec": now - departed,
            "cse": cse,
            "nopro_sec": nopro,
            "flow_events": len(flow_events),
            "complexity": complexity,
            "budget_remaining": self.budget_remaining(_day_start(now)),
        }

    def _complexity(self, card):
        """任务复杂度估计：0（极简）– 1（复杂）。"""
        manifest = card.get("restore_manifest") or {}
        files = manifest.get("files") or []
        urls = manifest.get("urls") or []
        n = len(files) + 0.3 * len(urls)
        # 归一：0 → 0，8 个资产 → 1
        return max(0.0, min(1.0, n / 8.0))

    # ------------------------------------------------------------------
    def decide(self, card, now=None):
        """核心决策。"""
        now = now or time.time()
        if self.regime == "off":
            return Decision("skip", reason="regime=off", features={})

        features = self.features_for(card, now)
        interrupt = features["interrupt_sec"]

        if self.regime == "fixed":
            if interrupt < 300:
                return Decision("skip", reason="fixed:未到 5 分钟", features=features)
            return Decision("show", GRANULARITY_RESTORE,
                            reason="fixed:离开超过 5 分钟", features=features)

        # ---------------- adaptive ----------------
        if features["budget_remaining"] <= 0:
            return Decision("skip", reason="budget:今日预算耗尽", features=features)

        if interrupt < self.min_interrupt:
            return Decision("skip", reason="interrupt:过短", features=features)

        # 深流保护：用户正在高产出且低熵 → 不打扰
        flow_prob = self._flow_probability(features)
        if flow_prob > 0.7:
            return Decision("skip", reason="flow:深流保护", features=features)

        # 用户已自行恢复（该工作区已有产出）→ 不必提示
        if features["nopro_sec"] == 0.0:
            return Decision("skip", reason="already:用户已自行恢复", features=features)

        # 长中断 + 用户已在低产出状态 → 值得提示
        if interrupt > 1800 and features["nopro_sec"] < self.nopro_threshold:
            return Decision("defer", reason="long:长中断但刚恢复", features=features)

        # 颗粒度选择（随复杂度自适应）
        granularity = self._pick_granularity(features)
        return Decision("show", granularity, reason="adaptive:常规触发", features=features)

    def _flow_probability(self, features):
        """深流概率的启发式估计（0–1）。

        产出事件多 + 熵低 → 处于深流；反之则不是。
        """
        event_score = min(1.0, features["flow_events"] / float(max(1, self.flow_min_events)))
        entropy_score = 1.0 - min(1.0, features["cse"] / max(1e-6, self.high_entropy_threshold))
        return max(0.0, min(1.0, 0.6 * event_score + 0.4 * entropy_score))

    def _pick_granularity(self, features):
        """颗粒度选择。

        THEORY.md P4.2：最优颗粒度随任务复杂度右移。
        """
        complexity = features["complexity"]
        if complexity < 0.25:
            return GRANULARITY_MICRO
        if complexity < 0.6:
            return GRANULARITY_TEXT
        return GRANULARITY_RESTORE

    # ------------------------------------------------------------------
    def render_card(self, card, granularity=None):
        """按颗粒度渲染卡片文本。

        - micro：只有「恢复第一步」一句话
        - text：三行断点卡
        - text+restore：三行断点卡 + 重建清单
        """
        granularity = granularity or card.get("granularity") or GRANULARITY_TEXT
        body = card.get("body_md") or ""
        next_action = card.get("next_action") or ""

        if granularity == GRANULARITY_MICRO:
            return next_action or body

        if granularity == GRANULARITY_RESTORE:
            manifest = card.get("restore_manifest") or {}
            files = manifest.get("files") or []
            if files and next_action:
                first = files[0]
                location = first.get("path", "")
                if first.get("line"):
                    location += ":%s" % first["line"]
                return "%s\n（重建：%s）" % (body, location)
        return body


def _day_start(ts):
    return time.mktime(time.localtime(ts)[:3] + (0, 0, 0, 0, 0, -1))
