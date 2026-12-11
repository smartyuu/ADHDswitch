"""全流程认知状态机（State Machine）与仲裁器（Arbiter）。

把「离开→返回」这一单点扩成电脑前 ADHD 的五类可观测状态，
但同一时刻**最多只激活一条**干预，避免变成弹窗轰炸机。

状态：
- resuming      ：离开超阈值后切回 → 断点卡 + 一键重建（现有主线）
- frustrated    ：高切换熵 + 零产出 → 合法暂停 + 降维（CSE 高、cse_per_output 高）
- drifting      ：切出主工作区、在浏览器里越走越远 → 灯塔意图条
- stalled       ：长停留 + 零输入 → 2 分钟微启动
- avalanche     ：短时间堆出大量窗口/标签 → 线程收纳
- overextended  ：深流超过 90–120 分钟 → 温和着陆

仲裁规则（硬约束）：
1. 同一 tick 只返回一个最高优先级的 StateSignal。
2. 同一状态有冷却窗口，冷却内只更新角标，不弹窗。
3. 所有状态共享调度器的每日预算。
"""

from __future__ import print_function

import time


class StateKind(object):
    RESUME = "resuming"
    FRUSTRATED = "frustrated"
    DRIFTING = "drifting"
    STALLED = "stalled"
    AVALANCHE = "avalanche"
    OVEREXTENDED = "overextended"


# 数字越小优先级越高：回归/内耗 > 偏航 > 僵持 > 雪崩 > 透支
PRIORITY = {
    StateKind.RESUME: 0,
    StateKind.FRUSTRATED: 1,
    StateKind.DRIFTING: 2,
    StateKind.STALLED: 3,
    StateKind.AVALANCHE: 4,
    StateKind.OVEREXTENDED: 5,
}


class StateSignal(object):
    """一次状态判定的结果。

    state   ：StateKind 之一
    text    ：给用户看的非评判文案（一行动作 + 最多两句依据）
    evidence：用于分析和论文的客观特征
    """

    def __init__(self, state, text="", evidence=None, card_id=None):
        self.state = state
        self.text = text
        self.evidence = evidence or {}
        self.card_id = card_id
        self.ts = time.time()

    def to_payload(self):
        payload = {"state_kind": self.state, "evidence": self.evidence}
        if self.card_id is not None:
            payload["card_id"] = self.card_id
        return payload

    def __repr__(self):
        return "<StateSignal %s %s>" % (self.state, self.text[:30])


class Arbiter(object):
    """统一仲裁：优先级 + 同状态冷却 + 共享每日预算。"""

    def __init__(self, cooldown_sec=900.0):
        self.cooldown_sec = float(cooldown_sec)
        self._last_emitted = {}   # state -> ts

    def cooldown_remaining(self, state, now=None):
        now = now or time.time()
        last = self._last_emitted.get(state, 0.0)
        return max(0.0, self.cooldown_sec - (now - last))

    def pick(self, signals, now=None, budget_remaining=None):
        """从候选信号里选一条。

        返回选中的 StateSignal，或 None（全部在冷却 / 无信号 / 无预算）。
        """
        now = now or time.time()
        if not signals:
            return None
        if budget_remaining is not None and budget_remaining <= 0:
            return None
        eligible = [s for s in signals
                    if self.cooldown_remaining(s.state, now) <= 0]
        if not eligible:
            return None
        chosen = min(eligible, key=lambda s: PRIORITY.get(s.state, 99))
        self._last_emitted[chosen.state] = now
        return chosen
