"""N4 计量（Quantify）：非评判性的产出账本。

**红线（不可越过）**：绝不做评分、排名、效率对比、连续打卡天数、红黑警示色。
理由见 THEORY.md T8 与 r/ADHD 社区证据（2025）：工具一旦变成「失败的提醒物」，
用户会弃用工具，并产生比原问题更持久的自责。

只呈现**可数事实的绝对量**，让用户自己判断今天做了什么。
"""

from __future__ import print_function

import json
import os
import time

from ..config import VAULT_DIR
from ..metrics.trl import load_events
from ..pipeline.schema import (
    FILE_CHANGE, FOCUS_CHANGE, GIT_COMMIT, NUDGE_ACCEPTED,
    NUDGE_AUTO_HIDDEN, NUDGE_DISMISSED, NUDGE_SHOWN, SHELL_CMD,
    VOICE_NOTE, WEB_VISIT,
)

# 明确禁止出现在账本里的词（自检用）
FORBIDDEN_WORDS = ("效率", "评分", "得分", "排名", "连续打卡", "坚持天数", "专注分")


class LedgerBuilder(object):
    """生成每日产出账本。"""

    def __init__(self, db, cfg=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        self.db = db

    # ------------------------------------------------------------------
    def build(self, day_start, day_end):
        """构造账本数据（dict）。"""
        events = load_events(self.db, day_start, day_end)
        by_kind = {}
        for event in events:
            by_kind[event["kind"]] = by_kind.get(event["kind"], 0) + 1

        # 线程与切换
        attention = [e for e in events if e["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
        switches = 0
        previous = None
        for event in attention:
            app = event.get("app")
            if app and app != previous:
                if previous is not None:
                    switches += 1
                previous = app

        workspaces = sorted(set(
            e.get("workspace_key") for e in events if e.get("workspace_key")))
        episodes = self.db.episodes_ended_between(day_start, day_end)
        completed = len([e for e in episodes if e["exit_reason"] == "switch"])

        return {
            "day": time.strftime("%Y-%m-%d", time.localtime(day_start)),
            "threads": len(workspaces),
            "switches": switches,
            "episodes": len(episodes),
            "completed_episodes": completed,
            "commits": by_kind.get(GIT_COMMIT, 0),
            "saves": by_kind.get(FILE_CHANGE, 0),
            "commands": by_kind.get(SHELL_CMD, 0),
            "voice_notes": by_kind.get(VOICE_NOTE, 0),
            "edited_lines": self._edited_lines(day_start, day_end),
            "bug_hints": self._bug_hints(day_start, day_end),
            "longest_focus_sec": self._longest_focus(attention),
        }

    # ------------------------------------------------------------------
    def _edited_lines(self, day_start, day_end):
        """估算编辑量（字符级 diff 变化），无 diff 时退化为 0。"""
        rows = self.db.query(
            "SELECT payload FROM events WHERE kind = ? AND ts >= ? AND ts < ?",
            (FILE_CHANGE, day_start, day_end),
        )
        total = 0
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            change = payload.get("change")
            if change:
                added = sum(1 for line in change.splitlines() if line.startswith("+"))
                removed = sum(1 for line in change.splitlines() if line.startswith("-"))
                total += added + removed
        return total

    def _bug_hints(self, day_start, day_end):
        """粗略统计「修复类」产出：commit message 含 fix/bug/修复 等关键词。"""
        rows = self.db.query(
            "SELECT payload FROM events WHERE kind = ? AND ts >= ? AND ts < ?",
            (GIT_COMMIT, day_start, day_end),
        )
        keywords = ("fix", "bug", "patch", "hotfix", "修复", "修正", "解决")
        count = 0
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            subject = str(payload.get("subject") or "").lower()
            if any(k in subject for k in keywords):
                count += 1
        return count

    def _longest_focus(self, attention):
        """最长连续专注段（同一应用不间断）。"""
        longest = 0.0
        current_app = None
        current_start = None
        for event in attention:
            app = event.get("app")
            if app != current_app:
                if current_start is not None:
                    longest = max(longest, event["ts"] - current_start)
                current_app = app
                current_start = event["ts"]
        if current_start is not None and attention:
            longest = max(longest, attention[-1]["ts"] - current_start)
        return int(longest)

    # ------------------------------------------------------------------
    def render(self, data):
        """渲染为 Markdown。措辞保持中性、只陈述事实。"""
        lines = ["## %s" % data["day"], ""]
        lines.append("- **线程**：%d 个任务回合 · 跨任务切换 %d 次 · 最长专注段 %d 分钟"
                     % (data["threads"], data["switches"],
                        data["longest_focus_sec"] // 60))

        outputs = []
        if data["edited_lines"]:
            outputs.append("编辑 %d 行" % data["edited_lines"])
        if data["commits"]:
            outputs.append("提交 %d 次" % data["commits"])
        if data["saves"]:
            outputs.append("保存 %d 次" % data["saves"])
        if data["bug_hints"]:
            outputs.append("修复类提交 %d 次" % data["bug_hints"])
        if data["commands"]:
            outputs.append("执行命令 %d 次" % data["commands"])
        if data["voice_notes"]:
            outputs.append("语音备注 %d 条" % data["voice_notes"])
        lines.append("- **产出**：%s" % ("，".join(outputs) if outputs else "无记录"))

        lines.append("- **完成回合**：%d / %d"
                     % (data["completed_episodes"], data["episodes"]))
        lines.append("")

        text = "\n".join(lines)
        self._assert_no_judgment(text)
        return text

    def _assert_no_judgment(self, text):
        """自检：账本里不得出现评判性词汇。"""
        for word in FORBIDDEN_WORDS:
            if word in text:
                print("[anchor] 警告：账本出现评判性词汇「%s」，请检查" % word)

    # ------------------------------------------------------------------
    def write(self, data, vault_dir=None):
        """写入 vault 的 daily 目录。"""
        vault_dir = vault_dir or VAULT_DIR
        daily_dir = os.path.join(vault_dir, "daily")
        if not os.path.isdir(daily_dir):
            os.makedirs(daily_dir)
        path = os.path.join(daily_dir, "%s.md" % data["day"])
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.render(data))
        return path


def nudge_stats(db, day_start, day_end):
    """提示剂量统计（RQ3 的剂量-反应分析数据源）。"""
    rows = db.query(
        "SELECT kind, COUNT(*) AS n FROM events WHERE kind IN (?,?,?,?)"
        " AND ts >= ? AND ts < ? GROUP BY kind",
        (NUDGE_SHOWN, NUDGE_ACCEPTED, NUDGE_DISMISSED, NUDGE_AUTO_HIDDEN,
         day_start, day_end),
    )
    stats = {row["kind"]: row["n"] for row in rows}
    shown = stats.get(NUDGE_SHOWN, 0)
    accepted = stats.get(NUDGE_ACCEPTED, 0)
    dismissed = stats.get(NUDGE_DISMISSED, 0)
    auto_hidden = stats.get(NUDGE_AUTO_HIDDEN, 0)

    # 超时自动消失再拆一层：没看见 vs 看见了没理。
    # 前者说明时机/位置不对，后者说明内容或颗粒度不对 —— 调优方向完全不同。
    outcome_rows = db.query(
        "SELECT payload FROM events WHERE kind = ? AND ts >= ? AND ts < ?",
        (NUDGE_AUTO_HIDDEN, day_start, day_end))
    unseen = ignored = 0
    for row in outcome_rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except Exception:
            payload = {}
        outcome = payload.get("outcome")
        if outcome == "expired_unseen":
            unseen += 1
        elif outcome == "expired_ignored":
            ignored += 1
    return {
        "shown": shown,
        "accepted": accepted,
        "dismissed": dismissed,
        "auto_hidden": auto_hidden,
        "expired_unseen": unseen,
        "expired_ignored": ignored,
        "accept_rate": (float(accepted) / shown) if shown else 0.0,
        "dismiss_rate": (float(dismissed) / shown) if shown else 0.0,
        "unseen_rate": (float(unseen) / shown) if shown else 0.0,
    }
